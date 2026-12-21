# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test case for module Cleaner
"""

import glob
import logging
import os
import shutil
import time
import unittest
from unittest import mock
from xml.dom.minidom import parseString

import bleachbit
import bleachbit.FileUtilities
import bleachbit.Options
from bleachbit import IS_WINDOWS, IS_POSIX, IS_LINUX, IS_MAC
from bleachbit.Action import ActionProvider, Command
from bleachbit.Cleaner import Cleaner, System, backends, create_simple_cleaner, simpler_cleaner_process_path, register_cleaners
from bleachbit.FileUtilities import extended_path, extended_path_undo
from bleachbit.PathUtils import path_startswith
from bleachbit.Process import ProcessInfo

from tests import common
from tests.common import pytest

if IS_WINDOWS:
    # pylint: disable-next=ungrouped-imports
    from bleachbit import Windows
    # pylint: disable-next=ungrouped-imports
    from tests.TestWindows import WindowsLinksMixIn
else:
    WindowsLinksMixIn = object

logger = logging.getLogger('bleachbit')


def action_to_cleaner(action_str):
    """Given an action XML fragment, return a cleaner"""
    return actions_to_cleaner([action_str])


def actions_to_cleaner(action_strs, one_option=False):
    """Given multiple action XML fragments, return one cleaner

    Each action gets its own option, or with one_option all go in option1.
    """

    cleaner = Cleaner()
    for count, action_str in enumerate(action_strs, start=1):
        dom = parseString(action_str)
        action_node = dom.childNodes[0]
        command = action_node.getAttribute('command')
        provider = None
        for actionplugin in ActionProvider.plugins:
            if actionplugin.action_key == command:
                provider = actionplugin(action_node)
        option_id = 'option1' if one_option else f'option{count}'
        cleaner.add_action(option_id, provider)
        if option_id not in cleaner.options:
            cleaner.add_option(
                option_id, f'name{count}', f'description{count}')
    return cleaner


def register_all_cleaners():
    """Register all cleaners for testing; leaves winapp2.ini in the shared personal_cleaners_dir"""
    if IS_WINDOWS:
        from tests.TestWinapp import get_winapp2

        os.makedirs(bleachbit.personal_cleaners_dir, exist_ok=True)
        print(f"personal_cleaners_dir: {bleachbit.personal_cleaners_dir}")
        shutil.copyfile(
            get_winapp2(),
            os.path.join(bleachbit.personal_cleaners_dir, 'winapp2.ini'),
        )
    # Previously, we guarded registration with `if not backends`, but
    # this was unreliable under pytest-xdist, like if a test created
    # a single test cleaner.
    list(register_cleaners())
    assert len(backends) > 1


class CleanerTestCase(common.BleachbitTestCase, WindowsLinksMixIn):

    @classmethod
    def setUpClass(cls):
        """Set up CleanerTestCase class"""
        super().setUpClass()
        # Register all cleaners once for the whole class so that tests can
        # rely on `backends` being populated even when run in isolation.
        # register_all_cleaners() is idempotent.
        register_all_cleaners()

    def test_add_action(self):
        """Unit test for Cleaner.add_action()"""
        self.actions = []
        if IS_WINDOWS:
            self.actions += [
                '<action command="delete" search="file" path="$WINDIR\\explorer.exe"/>',
                '<action command="delete" search="glob" path="$WINDIR\\system32\\*.dll"/>',
                '<action command="delete" search="walk.files" path="$WINDIR\\system32\\"/>',
                '<action command="delete" search="walk.all" path="$WINDIR\\system32\\"/>']
        elif IS_POSIX:
            print(__file__)
            self.actions += [
                f'<action command="delete" search="file" path="{__file__}"/>',
                '<action command="delete" search="glob" path="/bin/*sh"/>',
                '<action command="delete" search="walk.files" path="/bin/"/>',
                '<action command="delete" search="walk.all" path="/var/log/"/>']
        else:
            raise AssertionError('Unknown OS.')
        self.assertGreater(len(self.actions), 0)

        for action_str in self.actions:
            cleaner = action_to_cleaner(action_str)
            count = 0
            for cmd in cleaner.get_commands('option1'):
                for result in cmd.execute(False):
                    self.assertEqual(result['n_deleted'], 1)
                    pathname = result['path']
                    self.assertLExists(
                        pathname, f"Does not exist: '{pathname}'")
                    count += 1
                    common.validate_result(self, result)
            self.assertGreater(count, 0, f"No files found for {action_str}")
        # should yield nothing
        cleaner.add_option('option2', 'name2', 'description2')
        for cmd in cleaner.get_commands('option2'):
            print(cmd)
            raise AssertionError('option2 should yield nothing')
        # should fail
        self.assertRaises(
            RuntimeError, cleaner.get_commands('option3').__next__)

    def test_multiple_actions_per_option(self):
        """Multiple actions under one option run in registration order, and
        actions added after get_commands()/get_deep_scan() are reflected."""

        class _StubAction:
            """Minimal action provider yielding sentinel values."""

            def __init__(self, token):
                self.token = token

            def get_commands(self):
                yield self.token

            def get_deep_scan(self):
                yield ('deep', self.token)

        cleaner = Cleaner()
        cleaner.add_option('opt', 'name', 'description')
        cleaner.add_action('opt', _StubAction('a'))
        cleaner.add_action('opt', _StubAction('b'))

        # Both actions run, in registration order
        self.assertEqual(list(cleaner.get_commands('opt')), ['a', 'b'])
        self.assertEqual(list(cleaner.get_deep_scan('opt')),
                         [('deep', 'a'), ('deep', 'b')])

        # Adding an action after the index is built must be reflected
        cleaner.add_action('opt', _StubAction('c'))
        self.assertEqual(list(cleaner.get_commands('opt')), ['a', 'b', 'c'])
        self.assertEqual(list(cleaner.get_deep_scan('opt')),
                         [('deep', 'a'), ('deep', 'b'), ('deep', 'c')])

        # A registered option with no actions yields nothing without raising
        cleaner.add_option('empty', 'name2', 'description2')
        self.assertEqual(list(cleaner.get_commands('empty')), [])

    def test_deep_scan_after_action_without_deep_scan(self):
        """An action without a deep scan must not hide later deep scans"""

        class _DeepStubAction:
            """Minimal action provider yielding one deep scan entry."""

            def get_deep_scan(self):
                yield ('deep', 'entry')

        cleaner = Cleaner()
        cleaner.add_option('opt', 'name', 'description')
        # The base class stands in for any action without a deep scan,
        # such as winreg or process.
        cleaner.add_action('opt', ActionProvider(None))
        cleaner.add_action('opt', _DeepStubAction())

        self.assertEqual(list(cleaner.get_deep_scan('opt')),
                         [('deep', 'entry')])

        # should fail, like get_commands()
        self.assertRaises(
            RuntimeError, cleaner.get_deep_scan('unknown').__next__)

    def test_has_action_key(self):
        """Unit test for Cleaner.has_action_key()"""

        class _StubAction:
            """Minimal action provider carrying only an action_key."""

            def __init__(self, action_key):
                self.action_key = action_key

        cleaner = Cleaner()
        cleaner.add_option('opt', 'name', 'description')
        cleaner.add_action('opt', _StubAction('delete'))
        self.assertFalse(cleaner.has_action_key('opt', 'cookie'))
        # an option id that was never registered is not an error
        self.assertFalse(cleaner.has_action_key('missing', 'cookie'))

        # an action added after the index was built must be reflected
        cleaner.add_action('opt', _StubAction('cookie'))
        self.assertTrue(cleaner.has_action_key('opt', 'cookie'))

        # the action must belong to the option that is asked about
        cleaner.add_action('other', _StubAction('shred'))
        self.assertTrue(cleaner.has_action_key('other', 'shred'))
        self.assertFalse(cleaner.has_action_key('opt', 'shred'))

    @common.skipIfWindows
    def test_is_process_running_lock_symlink(self):
        """A dangling lock symlink counts only while the user owns its PID"""
        procs = (ProcessInfo(2, 'kthreadd', False),
                 ProcessInfo(os.getpid(), 'firefox-esr', True))
        lock = os.path.join(self.tempdir, 'lock')
        for target, expected in ((f'127.0.0.1:+{os.getpid()}', True),
                                 (f'127.0.0.1:+{os.getpid() + 1}', False),
                                 (f'myhost-{os.getpid()}', True),
                                 # stale Flatpak lock with a sandbox PID
                                 ('127.0.0.1:+2', False)):
            os.symlink(target, lock)
            cleaner = Cleaner()
            cleaner.add_running('pathname', lock)
            with mock.patch('bleachbit.Process.process_cache.get', return_value=procs):
                self.assertEqual(cleaner.is_process_running(),
                                 expected, target)
            os.remove(lock)

    def test_auto_hide(self):
        count = 0
        for key in sorted(backends):
            self.assertIsInstance(backends[key].auto_hide(), bool)
            count += 1
        self.assertGreater(count, 0)

    def test_create_simple_cleaner(self):
        """Unit test for method create_simple_cleaner"""
        dirname = self.mkdtemp(prefix='bleachbit-test-create-simple-cleaner')
        filename1 = os.path.join(dirname, '1')
        common.touch_file(filename1)
        # test Cyrillic for https://bugs.launchpad.net/bleachbit/+bug/1541808
        filename2 = os.path.join(dirname, 'чистый')
        common.touch_file(filename2)
        targets = [filename1, filename2, dirname]
        cleaner = create_simple_cleaner(targets)
        for cmd in cleaner.get_commands('files'):
            # preview
            for result in cmd.execute(False):
                common.validate_result(self, result)
            # delete
            list(cmd.execute(True))

        for target in targets:
            self.assertNotExists(target)

    def test_create_simple_cleaner_recursive(self):
        """Verify create_simple_cleaner deletes recursive directory trees"""
        # Build:  root/
        #           file.txt
        #           sub1/
        #             file.txt
        #             sub2/
        #               file.txt
        root = self.mkdir('csc-recursive')  # relative to self.tempdir
        sub1 = self.mkdir(os.path.join(root, 'sub1'))
        sub2 = self.mkdir(os.path.join(sub1, 'sub2'))
        dirnames = [root, sub1, sub2]
        for dirname in dirnames:
            common.touch_file(os.path.join(dirname, 'file.txt'))

        cleaner = create_simple_cleaner([root])
        for cmd in cleaner.get_commands('files'):
            list(cmd.execute(True))

        for dirname in dirnames:
            self.assertNotExists(dirname)

    @common.skipIfWindows
    def test_create_simple_cleaner_protected_root(self):
        """A protected folder such as /run/media is not walked"""
        root = self.mkdir('csc-protected')
        inner = self.write_file(os.path.join(root, 'file'))
        with mock.patch('bleachbit.FileUtilities._is_system_critical_posix',
                        side_effect=lambda path: path == root):
            cmds = list(create_simple_cleaner([root]).get_commands('files'))
            self.assertEqual([cmd.path for cmd in cmds], [root])
            for cmd in cmds:
                list(cmd.execute(True))
        self.assertExists(inner)
        self.assertExists(root)

    @common.skipIfWindows
    def test_create_simple_cleaner_inner_directory_link(self):
        """Shredding a folder keeps the target of a link inside it"""
        target = self.mkdir('csc-inner-target')
        target_file = os.path.join(target, 'file.txt')
        common.touch_file(target_file)
        root = self.mkdir('csc-inner')
        link = os.path.join(root, 'link')
        os.symlink(target, link)

        cleaner = create_simple_cleaner([root])
        for cmd in cleaner.get_commands('files'):
            list(cmd.execute(True))

        self.assertNotExists(root)
        self.assertExists(target_file)

    @common.skipIfWindows
    def test_create_simple_cleaner_directory_link(self):
        """Shredding a link to a directory removes only the link"""
        target = self.mkdir('csc-link-target')
        target_file = os.path.join(target, 'file.txt')
        common.touch_file(target_file)
        link = os.path.join(self.tempdir, 'csc-link')
        os.symlink(target, link)

        cleaner = create_simple_cleaner([link])
        cmds = list(cleaner.get_commands('files'))
        self.assertEqual([cmd.path for cmd in cmds], [link])
        for cmd in cmds:
            list(cmd.execute(True))

        self.assertNotLExists(link)
        self.assertExists(target_file)

    @common.skipUnlessWindows
    def test_create_simple_cleaner_junction(self):
        """Shredding a junction removes only the junction"""
        target = self.mkdir('csc-junction-target')
        target_file = os.path.join(target, 'file.txt')
        common.touch_file(target_file)
        junction = os.path.join(self.tempdir, 'csc-junction')
        self._create_win_junction(target, junction)

        cleaner = create_simple_cleaner([junction])
        cmds = list(cleaner.get_commands('files'))
        self.assertEqual([cmd.path for cmd in cmds], [junction])
        for cmd in cmds:
            list(cmd.execute(True))

        self.assertNotLExists(junction)
        self.assertExists(target_file)

    def test_create_simple_cleaner_refuses_cwd(self):
        """create_simple_cleaner must refuse to shred CWD or its parent."""
        cwd = os.getcwd()
        cwd_parent = os.path.dirname(cwd)
        # Every spelling of "the working directory" or its parent.
        bad_inputs = ('', ' ', '.', '..', './', './.', 'foo/..',
                      cwd, cwd_parent,
                      cwd + os.sep, os.path.join(cwd, '.'),
                      cwd_parent + os.sep, os.path.join(cwd_parent, '.'))
        for bad in bad_inputs:
            cleaner = create_simple_cleaner([bad])
            cmds = list(cleaner.get_commands('files'))
            self.assertEqual(cmds, [], f'expected no commands for {bad!r}')

    def test_simpler_cleaner_process_path(self):
        """Unit test for simpler_cleaner_process_path()."""
        cwd = os.getcwd()
        cwd_parent = os.path.dirname(cwd)

        # Refused inputs return None.
        for bad in ('', ' ', '.', '..', './', './.', 'foo/..', cwd, cwd_parent):
            self.assertIsNone(simpler_cleaner_process_path(bad),
                              f'expected None for {bad!r}')

        # Non-string raises.
        for bad in (123, None, [], {}, set()):
            with self.assertRaises(RuntimeError):
                simpler_cleaner_process_path(bad)

        # An absolute path is returned unchanged.
        # It does not need to exist.
        if IS_WINDOWS:
            missing_abs_path = r'c:\nonexistent\path'
        else:
            missing_abs_path = '/nonexistent/path'
        self.assertEqual(simpler_cleaner_process_path(
            missing_abs_path), missing_abs_path)

        # A relative path is returned as an absolute path.
        # It does not need to exist.
        # A genuinely relative path (a bare filename relative to CWD)
        # is normalized to an absolute one and must not collapse to CWD.
        # chdir into the tempdir so a bare filename resolves there; the
        # context manager restores CWD even on assertion failure.
        # macOS needs realpath because path uses symlink.
        rel_target = os.path.join(os.path.realpath(self.tempdir), 'rel-target')
        # After dropping support for Python 3.9, this can be simplified to:
        # `with contextlib.chdir(self.tempdir):`
        orig_cwd = os.getcwd()
        try:
            os.chdir(self.tempdir)
            processed = simpler_cleaner_process_path('rel-target')
        finally:
            os.chdir(orig_cwd)
        # On Windows, `processed` may be a 8.3 short name, so expand to
        # long path before comparison.
        self.assertEqual(os.path.realpath(processed), rel_target)
        self.assertNotEqual(processed, self.tempdir)

    def test_get_name(self):
        count = 0
        for key in sorted(backends):
            self.assertIsString(backends[key].get_name())
            count += 1
        self.assertGreater(count, 10)

    def test_get_description(self):
        count = 0
        for key in sorted(backends):
            self.assertIsString(key)
            self.assertIsInstance(backends[key], Cleaner)
            desc = backends[key].get_description()
            if desc is not None:
                self.assertIsString(
                    desc, msg="description for '%s' is '%s'" % (key, desc))
            count += 1
        self.assertGreater(count, 10)

    def test_get_options(self):
        count = 0
        for key in sorted(backends):
            for (test_id, name) in backends[key].get_options():
                self.assertIsString(
                    test_id, msg='%s.%s is not a string' % (key, test_id))
                self.assertIsString(name)
                count += 1
        self.assertGreater(count, 10)

    def test_get_commands(self):
        validate_count = 0
        # Directories shared across parallel pytest-xdist workers where
        # files may appear/vanish between discovery and validation
        # (TOCTOU).
        # The system temporary directory covers Winapp2.ini
        # `[Windows Temporary Files *]`, whose name and ID may change, so
        # we check for it here by directory name.
        volatile_dir = common.get_volatile_dir()

        def is_volatile(path):
            if not path:
                return False
            if IS_WINDOWS:
                path = extended_path_undo(path)
            return path_startswith(path, volatile_dir, case_sensitive=False)

        for key in sorted(backends):
            logger.debug("test_get_commands: key='%s'", key)
            for (option_id, __name) in backends[key].get_options():
                is_system_tmp = (key, option_id) == ('system', 'tmp')
                for cmd in backends[key].get_commands(option_id):
                    try:
                        for result in cmd.execute(really_delete=False):
                            allow_vanishing = is_system_tmp \
                                or is_volatile(result.get('path'))
                            common.validate_result(
                                self, result, allow_vanishing=allow_vanishing)
                            validate_count += 1
                    except FileNotFoundError as e:
                        if not (is_system_tmp or is_volatile(e.filename)):
                            raise
                        logger.debug('TOCTOU: file vanished: %s', e.filename)
        self.assertGreater(validate_count, 10,
                           "expected >10 file/results to validate")
        # make sure trash and tmp don't return the same results
        if IS_WINDOWS:
            return

        def get_files(option_id):
            ret = []
            for cmd in backends['system'].get_commands(option_id):
                try:
                    result = next(cmd.execute(False))
                except FileNotFoundError as e:
                    logger.debug('TOCTOU: file vanished: %s', e.filename)
                    continue
                ret.append(result['path'])
            return ret
        trash_paths = get_files('trash')
        tmp_paths = get_files('tmp')
        for tmp_path in tmp_paths:
            self.assertNotIn(tmp_path, trash_paths)

    def test_get_commands_merges_adjacent_json(self):
        """Adjacent JSON actions on one file give one command"""
        dirname = self.mkdtemp()
        merged = self.write_file(os.path.join(dirname, 'merged.json'))
        other = self.write_file(os.path.join(dirname, 'other.json'))
        deleted = self.write_file(os.path.join(dirname, 'deleted'))
        cleaner = actions_to_cleaner([
            f'<action command="json" search="file" path="{merged}" address="a"/>',
            f'<action command="json" search="file" path="{other}" address="a"/>',
            f'<action command="json" search="file" path="{merged}" address="b"/>',
            f'<action command="delete" search="file" path="{deleted}"/>',
            f'<action command="json" search="file" path="{merged}" address="c"/>'],
            one_option=True)
        cmds = [(type(cmd).__name__, os.path.basename(cmd.path),
                 getattr(cmd, 'addresses', None))
                for cmd in cleaner.get_commands('option1')]
        # the delete splits the run, so the last edit stays after it
        self.assertEqual(cmds, [('Json', 'merged.json', ['a', 'b']),
                                ('Json', 'other.json', ['a']),
                                ('Delete', 'deleted', None),
                                ('Json', 'merged.json', ['c'])])

    def test_get_commands_merges_adjacent_ini(self):
        """Adjacent INI actions on one file give one command"""
        dirname = self.mkdtemp()
        ini = self.write_file(os.path.join(dirname, 'vlc.ini'))
        other = self.write_file(os.path.join(dirname, 'other.json'))
        cleaner = actions_to_cleaner([
            f'<action command="ini" search="file" path="{ini}" section="General" parameter="x"/>',
            f'<action command="ini" search="file" path="{ini}" section="RecentsMRL"/>',
            f'<action command="json" search="file" path="{other}" address="a"/>',
            f'<action command="ini" search="file" path="{ini}" section="General" parameter="y"/>'],
            one_option=True)
        cmds = [(type(cmd).__name__, os.path.basename(cmd.path),
                 getattr(cmd, 'entries', None) or cmd.addresses)
                for cmd in cleaner.get_commands('option1')]
        # the JSON action splits the run, so the last edit stays after it
        self.assertEqual(cmds, [
            ('Ini', 'vlc.ini', [('General', 'x'), ('RecentsMRL', None)]),
            ('Json', 'other.json', ['a']),
            ('Ini', 'vlc.ini', [('General', 'y')])])

    def test_get_commands_keeps_json_apart(self):
        """JSON globs and edits below other tops are not merged"""
        filename = self.write_file(os.path.join(self.mkdtemp(), 'a.json'))
        pattern = os.path.join(os.path.dirname(filename), '*.json')
        cleaner = actions_to_cleaner([
            f'<action command="json" search="glob" path="{pattern}" address="a"/>',
            f'<action command="json" search="glob" path="{pattern}" address="b"/>'],
            one_option=True)
        self.assertEqual([cmd.addresses for cmd in cleaner.get_commands('option1')],
                         [['a'], ['b']])
        tops = [bleachbit.FileUtilities.WalkTop('/a') for _ in range(2)]
        tops[0].ident = (1, 2)
        tops[1].ident = (1, 3)
        cleaner = actions_to_cleaner([
            f'<action command="json" search="file" path="{filename}" address="{key}"/>'
            for key in 'ab'], one_option=True)
        with mock.patch.object(bleachbit.Action.Json, 'get_paths_with_top',
                               side_effect=[[(filename, top)] for top in tops]):
            cmds = list(cleaner.get_commands('option1'))
        self.assertEqual([(cmd.addresses, cmd.top) for cmd in cmds],
                         [(['a'], tops[0]), (['b'], tops[1])])

    def test_get_commands_yields_json_before_an_error(self):
        """A failing JSON action still lets the edits before it run"""
        filename = self.write_file(os.path.join(self.mkdtemp(), 'a.json'))
        cleaner = actions_to_cleaner([
            f'<action command="json" search="file" path="{filename}" address="{key}"/>'
            for key in 'ab'], one_option=True)
        failing = cleaner.actions[1][1]
        cmds = []
        with mock.patch.object(failing, 'get_commands',
                               side_effect=RuntimeError('broken')), \
                self.assertRaisesRegex(RuntimeError, 'broken'):
            for cmd in cleaner.get_commands('option1'):
                cmds.append(cmd)
        self.assertEqual([cmd.addresses for cmd in cmds], [['a']])

    def test_no_files_exist(self):
        """Verify only existing files are returned

        It monkeypatches file system functions to return no files.
        Then, it tries every cleaning option.
        """
        _exists = os.path.exists
        _iglob = glob.iglob
        _isdir = os.path.isdir
        _lexists = os.path.lexists
        _listdir = os.listdir
        _oswalk = os.walk
        _scandir = os.scandir

        class _EmptyScandir:
            """Mimic os.scandir returning no entries (and a no-op context)."""

            def __iter__(self):
                return iter(())

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        # The nesting is the scaffolding that patches the filesystem.
        # pylint: disable-next=too-many-nested-blocks
        try:
            glob.iglob = lambda path, *args, **kwargs: []
            os.path.exists = lambda path: False
            os.path.isdir = lambda path: False
            os.path.lexists = lambda path: False
            os.listdir = lambda path: []
            os.walk = lambda top, topdown=True, onerror=None, followlinks=False: []
            os.scandir = lambda path='.', *args, **kwargs: _EmptyScandir()
            for key in sorted(backends):
                for (option_id, __name) in backends[key].get_options():
                    for cmd in backends[key].get_commands(option_id):
                        # Some cleaners can still return a command, so next run
                        # a preview.
                        for result in cmd.execute(really_delete=False):
                            if not result:
                                break
                            msg = f"Expected no files to be deleted but got '{result}'"
                            self.assertNotIsInstance(cmd, Command.Delete, msg)
        finally:
            glob.iglob = _iglob
            os.path.exists = _exists
            os.path.isdir = _isdir
            os.path.lexists = _lexists
            os.listdir = _listdir
            os.walk = _oswalk
            os.scandir = _scandir

    def test_register_cleaners(self):
        """Unit test for register_cleaners"""
        # setUpClass already registered cleaners; clear to test cold start.
        backends.clear()
        register_all_cleaners()
        register_all_cleaners()
        backends.clear()
        register_all_cleaners()

    @unittest.skipUnless(IS_WINDOWS, 'prefetch is Windows only')
    def test_system_prefetch_keeps_recent(self):
        """Prefetch deletes old .pf files and keeps recent ones"""
        windir = self.mkdir('windir')
        prefetch = self.mkdir(os.path.join(windir, 'Prefetch'))
        self.write_file(os.path.join(prefetch, 'RECENT.EXE-11111111.pf'))
        old = self.write_file(os.path.join(prefetch, 'OLD.EXE-22222222.pf'))
        month_ago = time.time() - 30 * 24 * 60 * 60
        os.utime(old, (month_ago, month_ago))
        with mock.patch.dict(os.environ, {'windir': windir}):
            deleted = {os.path.normcase(cmd.path)
                       for cmd in System().get_commands('prefetch')
                       if isinstance(cmd, Command.Delete)}
        self.assertEqual(deleted, {os.path.normcase(old)})

    @common.skipIfWindows  # FIXME later: reevaluate
    @common.skipUnlessDestructive
    def test_system_recent_documents(self):
        """Clean recent documents in GTK"""
        from bleachbit.GtkShim import (
            Gtk, Gio, GLib, suppress_pygobject_asyncio_warnings)
        mgr = Gtk.RecentManager().get_default()
        fn = self.mkstemp(suffix='.txt')
        self.assertExists(fn)
        uri = Gio.File.new_for_path(fn).get_uri()
        self.assertTrue(mgr.add_item(uri))
        GLib.idle_add(Gtk.main_quit)
        # PyGObject 3.56.2 calls deprecated asyncio APIs in Gtk.main(),
        # which breaks tests run with warnings as errors.
        with suppress_pygobject_asyncio_warnings():
            Gtk.main()  # process the addition
        GLib.idle_add(Gtk.main_quit)
        self.assertGreater(len(mgr.get_items()), 0)
        self.assertTrue(mgr.has_item(uri))

        for cmd in backends['system'].get_commands('recent_documents'):
            for result in cmd.execute(really_delete=True):
                common.validate_result(self, result, True)

        self.assertEqual(len(mgr.get_items()), 0)

    @common.skipIfWindows
    def test_whitelist_home_with_regex_metacharacters(self):
        """A home directory with regex metacharacters must still be kept"""
        for home in ('/home/a*b', '/home/a+b', '/home/x)y(z'):
            cleaner = System()
            with mock.patch('os.path.expanduser',
                            lambda path, home=home: path.replace('~', home, 1)):
                cleaner.init_whitelist()
            self.assertTrue(cleaner.whitelisted(
                home + '/.cache/mozilla/x'), home)
            self.assertTrue(cleaner.whitelisted(home + '/.cache/kwin/y'), home)
            self.assertFalse(cleaner.whitelisted(
                home + '/.cache/other/z'), home)
            self.assertFalse(cleaner.whitelisted('/tmp/nope'), home)

    @common.skipIfWindows
    def test_whitelist(self):
        """Unit test for method Cleaner.whitelisted"""
        tests = [
            ('/tmp/.X0-lock', True),
            ('/tmp/.X1-lock', True),
            ('/tmp/.X99-lock', True),
            ('/tmp/.X-lock', False),
            ('/tmp/.truecrypt_aux_mnt1/control', True),
            ('/tmp/.truecrypt_aux_mnt1/volume', True),
            ('/tmp/.vbox-foo-ipc/lock', True),
            ('/tmp/.wine-500/server-806-102400f/lock', True),
            ('/tmp/gconfd-foo/lock/ior', True),
            ('/tmp/hsperfdata_foo/1234', True),
            ('/tmp/hsperfdata_foo', False),
            ('/tmp/ksocket-foo/Arts_SoundServerV2', True),
            ('/tmp/ksocket-foo/secret-cookie', True),
            ('/tmp/orbit-foo/bonobo-activation-register-a9cd6cc4973af098918b154c4957a93f.lock', True),
            ('/tmp/orbit-foo/bonobo-activation-register.lock', True),
            ('/tmp/orbit-foo/bonobo-activation-server-a9cd6cc4973af098918b154c4957a93f-ior', True),
            ('/tmp/orbit-foo/bonobo-activation-server-ior', True),
            ('/tmp/pulse-foo/pid', True),
            ('/tmp/tmpsDOBFd', False),
            ('~/.cache/obexd', True),
            ('~/.cache/obexd/', True),
            ('~/.cache/obexd/foo', True),
            ('~/.cache/obex', False),
            ('~/.cache/obexd-foo', False),
            ('~/.cache/kwin', True),
            ('~/.cache/kwi', False),
            ('~/.cache/kwi/foo.txt', False),
            ('~/.cache/kwin/test_file', True),
            ('~/.cache/mesa_shader_cache', True),
            ('~/.cache/mesa_shader_cache/test_file', True),
            ('~/.cache/plasmashell', True),
            ('~/.cache/plasmashell/test_file', True),
            ('~/.cache/icon-cache.kcache', True),
            ('~/.cache/plasma_theme_breeze-light_v5.103.0.kcache', True),
            ('~/.cache/drkonqi', True),
            ('~/.cache/drkonqi/test_file', True),
            ('~/.cache/mesa_shader_cache_db', True),
            ('~/.cache/mesa_shader_cache_db/test_file', True),
            ('~/.cache/qtshadercache-x86_64-little_endian-lp64', True),
            ('~/.cache/qtshadercache-x86_64-little_endian-lp64/test_file', True),
            ('~/.cache/plasma_theme_default.kcache', True)
        ]
        for pathname, expected in tests:
            path = os.path.expanduser(
                pathname) if pathname.startswith('~') else pathname
            self.assertEqual(
                backends['system'].whitelisted(path), expected, pathname)
        # Make sure directory ~/.cache/obexd is ignored
        # https://github.com/bleachbit/bleachbit/issues/572
        obexd_dir = os.path.expanduser('~/.cache/obexd')
        if not os.path.exists(obexd_dir):
            os.makedirs(obexd_dir)
        obexd_fn = os.path.join(obexd_dir, 'bleachbit-test')
        common.touch_file(obexd_fn)
        for cmd in backends['system'].get_commands('cache'):
            for _ in cmd.execute(really_delete=False):
                self.assertNotEqual(cmd.path, obexd_fn)
                self.assertNotIn('/.cache/obexd/', cmd.path)
        from bleachbit.FileUtilities import delete
        delete(obexd_fn, ignore_missing=True)

    @common.skipIfWindows
    def test_system_cache_mount_point(self):
        """System cache neither walks nor deletes a mount point below it"""
        home = self.mkdir('cache-mount-home')
        cache = self.mkdir(os.path.join(home, '.cache'))
        cache_file = self.write_file(os.path.join(cache, 'file'))
        mounted = self.mkdir(os.path.join(cache, 'mounted'))
        self.write_file(os.path.join(mounted, 'file'))

        with mock.patch('os.path.expanduser',
                        lambda path: path.replace('~', home, 1)), \
                mock.patch('bleachbit.FileUtilities._mount_points_below',
                           return_value={mounted}):
            paths = [cmd.path for cmd in System().get_commands('cache')]
        self.assertEqual(paths, [cache_file])

    @common.skipIfWindows
    def test_custom_as_root(self):
        """As root a custom path below a user's directory gets a root-owned top"""
        from bleachbit.Options import options
        userdir = self.mkdtemp(prefix='bleachbit-custom-root')
        self.mkdir(os.path.join(userdir, 'sub'))
        filename = self.write_file(os.path.join(userdir, 'sub', 'f'))
        folder = os.path.dirname(filename)
        # root_owned_anchor() stats through descriptors, so the ownership
        # it would see cannot be faked by name; give it the anchor
        anchor = bleachbit.FileUtilities.pin_top(os.path.dirname(userdir))
        original = options.get_custom_paths()
        try:
            options.set_custom_paths([('file', filename), ('folder', folder)])
            with mock.patch('os.geteuid', return_value=0), \
                    mock.patch('bleachbit.FileUtilities.root_owned_anchor',
                               return_value=anchor):
                cmds = list(backends['system'].get_commands('custom'))
        finally:
            options.set_custom_paths(original)
        self.assertEqual([cmd.path for cmd in cmds],
                         [filename, filename, folder])
        # Above the user-owned directory, pinned
        self.assertTrue(userdir.startswith(anchor + os.sep), anchor)
        self.assertEqual({cmd.top for cmd in cmds}, {anchor})
        self.assertIsNotNone(cmds[0].top.ident)

    def test_custom(self):
        """Test system.custom"""
        from bleachbit.Options import options
        original_custom_paths = options.get_custom_paths()

        test_pathname = os.path.join(self.tempdir, 'foo')

        # Check that custom cleaner doesn't iterate non-existent object
        for obj_type in ('folder', 'file'):
            options.set_custom_paths([(obj_type, test_pathname)])
            for cmd in backends['system'].get_commands('custom'):
                results = list(cmd.execute(really_delete=False))
                self.assertEqual(len(results), 0)

        # Create the file
        common.touch_file(test_pathname)
        self.assertExists(test_pathname)

        # Check it returns the file now
        for cmd in backends['system'].get_commands('custom'):
            results = list(cmd.execute(really_delete=False))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['path'], test_pathname)

        # Prepare an empty folder.
        test_dirname = os.path.join(self.tempdir, 'subdir')
        os.makedirs(test_dirname)
        self.assertExists(test_dirname)
        options.set_custom_paths([('folder', test_dirname)])

        # Check it returns the folder now.
        for cmd in backends['system'].get_commands('custom'):
            results = list(cmd.execute(really_delete=False))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['path'], test_dirname)

        # Children are deleted relative to the folder, the folder as itself
        child = os.path.join(test_dirname, 'child')
        common.touch_file(child)
        tops = {cmd.path: cmd.top
                for cmd in backends['system'].get_commands('custom')}
        # On Windows the folder itself is judged from its parent
        self.assertEqual(tops, {child: test_dirname, test_dirname:
                                self.tempdir if IS_WINDOWS else None})
        # pinned, so a swap of the folder during the walk is refused
        self.assertIsInstance(tops[child], bleachbit.FileUtilities.WalkTop)

        # Restore the original settings.
        options.set_custom_paths(original_custom_paths)

    @common.skipIfWindows
    def test_custom_protected_folder(self):
        """A protected custom folder such as /run/media is not walked"""
        from bleachbit.Options import options
        root = self.mkdtemp(prefix='bleachbit-custom-protected')
        inner = self.write_file(os.path.join(root, 'file'))
        original = options.get_custom_paths()
        try:
            options.set_custom_paths([('folder', root)])
            with mock.patch(
                    'bleachbit.FileUtilities._is_system_critical_posix',
                    side_effect=lambda path: path == root):
                cmds = list(backends['system'].get_commands('custom'))
                self.assertEqual([cmd.path for cmd in cmds], [root])
                for cmd in cmds:
                    list(cmd.execute(True))
        finally:
            options.set_custom_paths(original)
        self.assertExists(inner)

    def test_recycle_bin_keep_list(self):
        """The recycle bin is not emptied when it holds a kept item"""
        from bleachbit.Options import options
        bin_dir = self.mkdtemp()
        kept = self.write_file(os.path.join(bin_dir, 'kept.docx'))
        other = self.write_file(os.path.join(bin_dir, 'other.txt'))
        windows = mock.Mock()
        windows.get_recycle_bin.return_value = [kept, other]
        windows.get_recycle_bin_metadata.return_value = None
        windows.get_recycle_bin_orphaned_metadata.return_value = []

        def get_commands():
            with mock.patch('bleachbit.Cleaner.IS_WINDOWS', True), \
                    mock.patch('bleachbit.Cleaner.Windows', windows, create=True):
                return list(System().get_commands('recycle_bin'))

        options.set_whitelist_paths([('file', kept)])
        commands = get_commands()
        self.assertEqual([kept, other], [cmd.path for cmd in commands])
        self.assertFalse(any(isinstance(cmd, Command.Function)
                             for cmd in commands))

        options.set_whitelist_paths([])
        self.assertIsInstance(get_commands()[-1], Command.Function)

    @common.skipUnlessWindows
    def test_recycle_bin_listed_sizes(self):
        """Recycled entries and their records report the listed size"""
        bin_dir = self.mkdtemp()
        payload = self.write_file(os.path.join(bin_dir, '$RABC.txt'), b'x' * 7)
        record = self.write_file(os.path.join(bin_dir, '$IABC.txt'), b'y' * 9)
        windows = mock.Mock()
        windows.get_recycle_bin.return_value = [payload]
        windows.get_recycle_bin_metadata.return_value = record
        windows.get_recycle_bin_orphaned_metadata.return_value = []
        with mock.patch('bleachbit.Cleaner.Windows', windows), \
                mock.patch('bleachbit.FileUtilities.getsize',
                           side_effect=AssertionError):
            commands = list(System().get_commands('recycle_bin'))
            sizes = [next(cmd.execute(False))['size'] for cmd in commands[:2]]
        self.assertEqual([payload, record], [cmd.path for cmd in commands[:2]])
        self.assertEqual([7, 9], sizes)

    def test_recycle_bin_kept_sizes(self):
        """Kept bin entries are kept and not listed for their size"""
        from bleachbit.Options import options
        self.addCleanup(options.set_whitelist_paths,
                        options.get_whitelist_paths())
        bin_dir = self.mkdtemp()
        payload = os.path.join(bin_dir, '$RABC.txt')
        record = os.path.join(bin_dir, '$IABC.txt')
        windows = mock.Mock()
        windows.get_recycle_bin.return_value = [payload]
        windows.get_recycle_bin_metadata.return_value = record
        windows.get_recycle_bin_orphaned_metadata.return_value = []
        for kept, listed in ((payload, []), (record, [payload])):
            self.write_file(payload)
            self.write_file(record)
            options.set_whitelist_paths([('file', kept)])
            with mock.patch('bleachbit.Cleaner.IS_WINDOWS', True), \
                    mock.patch('bleachbit.Cleaner.Windows', windows,
                               create=True), \
                    mock.patch('bleachbit.FileUtilities.with_listed_size',
                               side_effect=lambda path, _: path) as sized:
                commands = list(System().get_commands('recycle_bin'))
            self.assertEqual(listed, [c.args[0] for c in sized.call_args_list])
            self.assertEqual([payload, record], [cmd.path for cmd in commands])
            for cmd in commands:
                list(cmd.execute(True))
            self.assertExists(kept)
            self.assertExists(record)

    @common.skipUnlessWindows
    def test_recycle_bin_temp_root(self):
        """A recycled temp root does not keep the bin from being emptied"""
        from bleachbit.Options import options
        recycled = r'C:\$Recycle.Bin\S-1-5-21-1\$RABCDEF'
        windows = mock.Mock()
        windows.get_recycle_bin.return_value = [
            os.path.join(recycled, 'AppData', 'Local', 'Temp'), recycled]
        windows.get_recycle_bin_metadata.return_value = None
        windows.get_recycle_bin_orphaned_metadata.return_value = []
        options.set_whitelist_paths([])
        with mock.patch('bleachbit.Cleaner.Windows', windows):
            commands = list(System().get_commands('recycle_bin'))
        self.assertIsInstance(commands[-1], Command.Function)

    @pytest.mark.no_xdist
    @pytest.mark.xdist_group('recycle-bin')
    @common.skipUnlessWindows
    @common.skipUnlessDestructive
    def test_recycle_bin_keep_list_destructive(self):
        """Real bin cleaning preserves kept items, then empties without them."""
        # pylint: disable=possibly-used-before-assignment
        self.addCleanup(Windows.empty_recycle_bin, None, True)

        def recycle(path):
            before = set(Windows.get_recycle_bin())
            Windows.move_to_recycle_bin(path)
            added = set(Windows.get_recycle_bin()) - before
            self.assertTrue(added)
            recycled = min(added, key=len)
            metadata = os.path.join(
                os.path.dirname(recycled), '$I' + os.path.basename(recycled)[2:])
            self.addCleanup(
                bleachbit.FileUtilities.delete, metadata, ignore_missing=True)
            return recycled

        kept = recycle(self.write_file('recycle kept.txt'))
        other = recycle(self.write_file('recycle other.txt'))
        kept_folder = self.mkdir('recycle kept folder')
        self.write_file(os.path.join(kept_folder, 'kept child.txt'))
        recycled_folder = recycle(kept_folder)
        kept_child = os.path.join(recycled_folder, 'kept child.txt')
        folder_metadata = os.path.join(
            os.path.dirname(recycled_folder), '$I' + os.path.basename(recycled_folder)[2:])
        other_metadata = os.path.join(
            os.path.dirname(other), '$I' + os.path.basename(other)[2:])
        container = self.mkdir('recycle container')
        temp_root = os.path.join(container, 'AppData', 'Local', 'Temp')
        os.makedirs(temp_root)
        self.write_file(os.path.join(temp_root, 'discard.txt'))
        recycled_container = recycle(container)
        recycled_temp = os.path.join(
            recycled_container, 'AppData', 'Local', 'Temp')
        kept_metadata = os.path.join(
            os.path.dirname(kept), '$I' + os.path.basename(kept)[2:])
        self.assertExists(kept_metadata)

        # The shell enumerates ordinary paths even for extended keep entries.
        bleachbit.Options.options.set_whitelist_paths(
            [('file', extended_path(kept)), ('file', kept_child)])
        commands = list(System().get_commands('recycle_bin'))
        self.assertFalse(any(isinstance(cmd, Command.Function)
                             for cmd in commands))
        for cmd in commands:
            list(cmd.execute(really_delete=False))
        for path in (kept, other, kept_metadata, other_metadata,
                     kept_child, folder_metadata):
            self.assertExists(path)
        for cmd in commands:
            list(cmd.execute(really_delete=True))
        self.assertExists(kept)
        self.assertExists(kept_metadata)
        self.assertExists(kept_child)
        self.assertExists(folder_metadata)
        self.assertNotExists(other)
        self.assertNotExists(other_metadata)
        self.assertExists(recycled_temp)

        bleachbit.Options.options.set_whitelist_paths([])
        commands = list(System().get_commands('recycle_bin'))
        self.assertIsInstance(commands[-1], Command.Function)
        for cmd in commands:
            list(cmd.execute(really_delete=True))
        self.assertEqual([], list(Windows.get_recycle_bin()))
        self.assertNotExists(kept_metadata)
        self.assertNotExists(folder_metadata)
        self.assertNotExists(recycled_container)

    @pytest.mark.no_xdist
    @pytest.mark.xdist_group('recycle-bin')
    @common.skipUnlessWindows
    @common.skipUnlessDestructive
    def test_recycle_bin_orphaned_metadata_destructive(self):
        """Clean metadata left by earlier runs, but honor payload keep entries."""
        # pylint: disable=possibly-used-before-assignment
        self.addCleanup(Windows.empty_recycle_bin, None, True)
        before = set(Windows.get_recycle_bin())
        Windows.move_to_recycle_bin(self.write_file('old orphan metadata.txt'))
        recycled = min(set(Windows.get_recycle_bin()) - before, key=len)
        metadata = os.path.join(
            os.path.dirname(recycled), '$I' + os.path.basename(recycled)[2:])
        self.addCleanup(
            bleachbit.FileUtilities.delete, metadata, ignore_missing=True)
        bleachbit.FileUtilities.delete(recycled)
        self.assertExists(metadata)

        for kept_path in (recycled, metadata):
            bleachbit.Options.options.set_whitelist_paths(
                [('file', kept_path)])
            for cmd in System().get_commands('recycle_bin'):
                list(cmd.execute(really_delete=True))
            self.assertExists(metadata)

        bleachbit.Options.options.set_whitelist_paths([])
        commands = list(System().get_commands('recycle_bin'))
        for cmd in commands:
            list(cmd.execute(really_delete=False))
        self.assertExists(metadata)
        for cmd in commands:
            list(cmd.execute(really_delete=True))
        self.assertNotExists(metadata)

    @pytest.mark.no_xdist
    @pytest.mark.xdist_group('recycle-bin')
    @common.skipUnlessWindows
    @common.skipUnlessDestructive
    def test_recycle_bin_metadata_shred_destructive(self):
        """Real bin metadata cleanup also works with shredding enabled."""
        bleachbit.Options.options.set('shred', True)
        self.test_recycle_bin_keep_list_destructive()

    def test_custom_folder_link(self):
        """A custom folder link is itself deleted without walking its target"""
        from bleachbit.Options import options
        target = self.mkdir('custom-link-target')
        inside = os.path.join(target, 'victim')
        common.touch_file(inside)
        link = os.path.join(self.tempdir, 'custom-link')
        if IS_WINDOWS:
            self._create_win_junction(target, link)
        else:
            os.symlink(target, link)
        original_custom_paths = options.get_custom_paths()
        try:
            options.set_custom_paths([('folder', link)])
            if IS_POSIX:
                with mock.patch('os.geteuid', return_value=1000):
                    cmds = list(
                        backends['system'].get_commands('custom'))
                with mock.patch('os.geteuid', return_value=0):
                    root_cmds = list(
                        backends['system'].get_commands('custom'))
                self.assertEqual([cmd.path for cmd in root_cmds], [link])
            else:
                cmds = list(backends['system'].get_commands('custom'))
        finally:
            options.set_custom_paths(original_custom_paths)
        self.assertEqual([cmd.path for cmd in cmds], [link])
        if not IS_POSIX:
            # The folder itself is judged from its parent, not the drive
            self.assertEqual(cmds[-1].top, self.tempdir)
        self.assertExists(inside)

    @common.skipUnlessWindows
    def test_system_tmp_junction(self):
        """Temporary files behind a junction at %TEMP% are still cleaned"""
        target = self.mkdir('tmp-junction-target')
        inside = os.path.join(target, 'file.tmp')
        common.touch_file(inside)
        link = os.path.join(self.tempdir, 'tmp-junction')
        self._create_win_junction(target, link)
        with mock.patch.dict(os.environ, {'TEMP': link}):
            paths = [cmd.path for cmd in
                     backends['system'].get_commands('tmp')]
        self.assertIn(os.path.join(link, 'file.tmp'), paths)
        self.assertExists(inside)

    @common.skipUnlessWindows
    def test_system_tmp_long_nonce(self):
        """An old D-Bus nonce file past MAX_PATH is cleaned, a recent one kept"""
        root = self.mkdtemp(prefix='bleachbit-long-nonce')
        self.addCleanup(shutil.rmtree, extended_path(root), ignore_errors=True)
        deep = root
        while len(deep) < 250:
            deep = os.path.join(deep, 'd' * 40)
        os.makedirs(extended_path(deep))
        old = os.path.join(deep, 'gdbus-nonce-file-OLD001')
        recent = os.path.join(deep, 'gdbus-nonce-file-NEW001')
        self.assertGreater(len(old), 260)
        for path in (old, recent):
            common.touch_file(extended_path(path))
        week_ago = time.time() - 8 * 24 * 60 * 60
        os.utime(extended_path(old), (week_ago, week_ago))
        real_stat = os.stat

        def stat_short_only(path, *args, **kwargs):
            # As with LongPathsEnabled=0, plain paths stop at MAX_PATH
            if isinstance(path, str) and len(path) >= 260 and \
                    not path.startswith('\\\\?\\'):
                raise FileNotFoundError(path)
            return real_stat(path, *args, **kwargs)
        with mock.patch.dict(os.environ, {'TEMP': root}), \
                mock.patch('os.stat', stat_short_only):
            paths = [cmd.path for cmd in
                     backends['system'].get_commands('tmp')]
        self.assertIn(old, paths)
        self.assertNotIn(recent, paths)

    def test_system_tmp_top(self):
        """Temporary files are deleted relative to their temporary directory"""
        for cmd in backends['system'].get_commands('tmp'):
            self.assertIsNotNone(cmd.top, cmd.path)
            top = os.path.normcase(os.path.normpath(cmd.top)) + os.sep
            self.assertTrue(
                os.path.normcase(os.path.normpath(cmd.path)).startswith(top),
                (cmd.path, cmd.top))

    def test_system_options_platform(self):
        """Test that System cleaner options match the current platform"""
        options_ids = [o[0] for o in System().get_options()]

        has_dns_flush = IS_WINDOWS
        if IS_LINUX:
            from bleachbit.Unix import can_flush_dns
            has_dns_flush = can_flush_dns()
        from bleachbit.GtkShim import gtk_may_be_available

        cases = (
            ('cache', IS_POSIX),
            ('clipboard', IS_WINDOWS or gtk_may_be_available()),
            ('custom', True),
            ('desktop_entry', IS_POSIX and not IS_MAC),
            ('dns_cache', has_dns_flush),
            ('empty_space', True),
            ('localizations', IS_POSIX and not IS_MAC),
            ('logs', IS_WINDOWS),
            ('memory', IS_LINUX),
            ('memory_dump', IS_WINDOWS),
            ('muicache', IS_WINDOWS),
            ('prefetch', IS_WINDOWS),
            ('recent_documents', IS_POSIX),
            ('recycle_bin', IS_WINDOWS),
            ('rotated_logs', IS_POSIX),
            ('tmp', True),
            ('trash', IS_POSIX),
            ('updates', IS_WINDOWS),
        )
        for option_id, expected in cases:
            with self.subTest(option_id=option_id):
                if expected:
                    self.assertIn(option_id, options_ids)
                else:
                    self.assertNotIn(option_id, options_ids)

    @common.skipUnlessWindows
    def test_system_options_do_not_ask_gtk(self):
        """Listing the System options on Windows must not import gi"""
        with mock.patch('bleachbit.Cleaner.gtk_may_be_available',
                        side_effect=AssertionError('asked about GTK')):
            options_ids = [o[0] for o in System().get_options()]
        self.assertIn('clipboard', options_ids)
