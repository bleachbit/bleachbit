# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test case for module Options
"""

# These tests reach into internals on purpose.
# pylint: disable=protected-access

import errno
import os
import stat
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from unittest import mock

from tests.common import pytest

from tests import common
import bleachbit.Options
from bleachbit import IS_WINDOWS
from bleachbit.Options import (
    _option_index, _option_sort_key, _section_sort_key,
    protected_path_warning_key)
from bleachbit.Log import is_debugging_enabled_via_cli


class FakeTimer:
    """Fake timer to replace threading.Timer"""
    instances = []

    def __init__(self, interval, function, args=(), kwargs=None):
        """Init the fake timer"""
        self.interval = interval
        self.function = function
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = False
        self.started = False
        self.cancelled = False
        self.__class__.instances.append(self)

    def cancel(self):
        """Cancel the fake timer."""
        self.cancelled = True

    def fire(self):
        """Fire the fake timer."""
        if not self.cancelled:
            self.function(*self.args, **self.kwargs)

    def start(self):
        """Start the fake timer."""
        self.started = True


class OptionsTestCase(common.BleachbitTestCase):
    """Test case for class Options"""

    def _write_seed_options_file(self):
        """Write a seed options file for testing"""
        with open(bleachbit.options_file, 'w', encoding='utf-8-sig') as handle:
            handle.write(f'''[bleachbit]
version={bleachbit.APP_VERSION}
shred=False
check_online_updates=True
[hashpath]
[list/shred_drives]
''')

    def test_option_index(self):
        """Unit test for _option_index"""
        self.assertEqual(_option_index('0'), 0)
        self.assertEqual(_option_index('3'), 3)
        self.assertEqual(_option_index('1_type'), 1)
        self.assertEqual(_option_index('2_path'), 2)

    def _write_private_options_file(self, contents):
        """Point options_file to a file of this test only and seed it

        This keeps the seed out of the options file shared by the whole
        test case.
        """
        filename = os.path.join(self.tempdir, f'{self.id()}.ini')
        patcher = mock.patch('bleachbit.options_file', filename)
        patcher.start()
        self.addCleanup(patcher.stop)
        with open(filename, 'w', encoding='utf-8-sig') as handle:
            handle.write(contents)
        return filename

    @staticmethod
    def _section_keys(contents, section):
        """Return the keys of one section of an ini file"""
        keys = []
        in_section = False
        for line in contents.splitlines():
            if line.startswith('['):
                in_section = line == f'[{section}]'
            elif in_section and '=' in line:
                keys.append(line.split('=')[0].strip())
        return keys

    @common.skipIfWindows
    def test_config_path_root_link(self):
        """As root a link on the way to the configuration is refused"""
        base = self.mkdtemp()
        target = self.mkdir(os.path.join(base, 'target'))
        link = os.path.join(base, 'link')
        os.symlink(target, link)
        linked = os.path.join(link, 'bleachbit.ini')
        with mock.patch('os.geteuid', return_value=0), \
                mock.patch('bleachbit.Options.root_owned_anchor',
                           return_value=base):
            with self.assertRaises(OSError):
                bleachbit.Options._open_config_write(linked).close()
            with self.assertRaises(OSError):
                bleachbit.Options._open_config_read(linked).close()
            with bleachbit.Options._open_config_write(
                    os.path.join(target, 'bleachbit.ini')) as f:
                f.write('[bleachbit]\n')
        self.assertEqual(os.listdir(target), ['bleachbit.ini'])

    @common.skipIfWindows
    def test_init_configuration_root_link(self):
        """As root init_configuration() removes nothing through a link"""
        base = self.mkdtemp()
        target = self.mkdir(os.path.join(base, 'target'))
        kept = self.write_file(os.path.join(target, 'bleachbit.ini'),
                               b'[bleachbit]\n')
        link = os.path.join(base, 'link')
        os.symlink(target, link)
        with mock.patch('os.geteuid', return_value=0), \
                mock.patch('bleachbit.Options.root_owned_anchor',
                           return_value=base), \
                mock.patch.object(bleachbit, 'options_dir', link), \
                mock.patch.object(bleachbit, 'options_file',
                                  os.path.join(link, 'bleachbit.ini')):
            with self.assertRaises(OSError):
                bleachbit.Options.init_configuration(log=False)
        self.assertExists(kept)

    @common.skipIfWindows
    def test_config_fifo_as_root(self):
        """As root a FIFO at the configuration file is refused, not read"""
        fifo = os.path.join(self.mkdtemp(), 'bleachbit.ini')
        os.mkfifo(fifo)
        with mock.patch('os.geteuid', return_value=0), \
                mock.patch('bleachbit.Options.root_owned_anchor',
                           return_value=None):
            with self.assertRaises(OSError):
                bleachbit.Options._open_config_read(fifo).close()
            with self.assertRaises(OSError):
                bleachbit.Options._open_config_write(fifo).close()

    @common.skipIfWindows
    def test_config_hard_link_as_root(self):
        """As root a hard link at the configuration file is refused"""
        target = self.write_file('options-hard-link-target', b'secret\n')
        linked = os.path.join(self.mkdtemp(), 'bleachbit.ini')
        os.link(target, linked)
        with mock.patch('os.geteuid', return_value=0), \
                mock.patch('bleachbit.Options.root_owned_anchor',
                           return_value=None):
            with self.assertRaises(OSError):
                bleachbit.Options._open_config_write(linked).close()
            with self.assertRaises(OSError):
                bleachbit.Options._open_config_read(linked).close()
            with open(target, encoding='utf-8') as f:
                self.assertEqual(f.read(), 'secret\n')
            os.unlink(linked)
            with bleachbit.Options._open_config_write(linked) as f:
                f.write('[bleachbit]\n')
            with bleachbit.Options._open_config_read(linked) as f:
                self.assertEqual(f.read(), '[bleachbit]\n')

    @common.skipIfWindows
    def test_config_read_refuses_special_file_as_user(self):
        """Non-root readers also require a regular file."""
        with mock.patch('os.geteuid', return_value=1000):
            with self.assertRaises(PermissionError):
                bleachbit.Options._open_config_read(os.devnull).close()

    def test_set_rejects_invalid_key(self):
        """A key that would read back as another line or option is refused"""
        options = bleachbit.Options.options
        for key in ('a\nb', 'a=b', '[x]', 'a\rb', ' a', 'a ', ';a', '#a', ''):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    options.set(key, 'v')
                with self.assertRaises(ValueError):
                    options.set_tree(key, None, True)
                # A locale name comes from the system, so it is skipped
                options.set_language(key, True)
                self.assertFalse(options.get_language(key))
                # A warning key may carry a path, so it is encoded instead
                options.remember_warning_preference(key)
                self.assertTrue(options.get_warning_preference(key))
        options.set_tree('ok.key', 'child', True)
        options.set_tree('ok.key', 'child', False)

    def test_warning_key_survives_a_save(self):
        """An encoded warning key reads back as itself after a flush"""
        keys = (' a', 'a ', ';a', '#a', '[x]', 'a=b', '', 'cleaner:x.y:z')
        filename = self._write_private_options_file('[bleachbit]\n')
        o = bleachbit.Options.Options()
        try:
            for key in keys:
                o.remember_warning_preference(key)
            o.commit()
        finally:
            o.close()
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            contents = handle.read()
        self.assertNotIn('\n ', contents)
        o2 = bleachbit.Options.Options()
        try:
            for key in keys:
                self.assertTrue(o2.get_warning_preference(key), key)
        finally:
            o2.close()

    def test_set_hashpath_skips_invalid_key(self):
        """A path that cannot be a key is logged and skipped, not raised"""
        options = bleachbit.Options.options
        bad = os.path.join(self.tempdir, 'a=b.xml')
        with self.assertLogs('bleachbit.Options', level='WARNING'):
            options.set_hashpath(bad, 'abc')
        self.assertIsNone(options.get_hashpath(bad))
        good = os.path.join(self.tempdir, 'ok.xml')
        options.set_hashpath(good, 'abc')
        self.assertEqual(options.get_hashpath(good), 'abc')

    def test_option_sort_key(self):
        """Unit test for _option_sort_key"""
        self.assertEqual(
            sorted(['10_path', '2_path', '1_path'], key=_option_sort_key),
            ['1_path', '2_path', '10_path'])
        self.assertEqual(
            sorted(['shred', 'debug', 'Auto'], key=_option_sort_key),
            ['Auto', 'debug', 'shred'])
        # numeric keys come before named keys
        self.assertEqual(
            sorted(['debug', '1'], key=_option_sort_key), ['1', 'debug'])

    def test_sorted_file(self):
        """Test that the file is written with sections and keys sorted"""
        filename = self._write_private_options_file('''[tree]
system.tmp = True
firefox.cache = True
[bleachbit]
shred = False
auto_hide = True
''')
        o = bleachbit.Options.Options()
        o.set_list('sort_test', ['a'] * 11)
        o.close()
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            contents = handle.read()

        sections = [line[1:-1]
                    for line in contents.splitlines() if line.startswith('[')]
        self.assertIn('bleachbit', sections)
        self.assertIn('tree', sections)
        self.assertEqual(sections, sorted(sections, key=_section_sort_key))

        for section in sections:
            keys = self._section_keys(contents, section)
            self.assertEqual(keys, sorted(keys, key=_option_sort_key), section)

        # a list must not be written as 1, 10, 2
        self.assertEqual(self._section_keys(contents, 'list/sort_test'),
                         [str(i) for i in range(11)])

    def test_defaults_are_written(self):
        """Test that untouched preferences are written to the file"""
        filename = self._write_private_options_file(
            '[bleachbit]\nshred = True\n')
        o = bleachbit.Options.Options()
        o.close()
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            contents = handle.read()

        keys = self._section_keys(contents, 'bleachbit')
        for bkey in bleachbit.Options.boolean_keys:
            self.assertIn(bkey, keys)
        # an existing value must not be replaced by the default
        self.assertIn('shred = True', contents)

        o2 = bleachbit.Options.Options()
        try:
            self.assertTrue(o2.get('shred'))
            for bkey in bleachbit.Options.boolean_keys:
                self.assertIsInstance(o2.get(bkey), bool)
        finally:
            o2.close()

    def test_Options(self):
        """Unit test for class Options"""
        o = bleachbit.Options.options
        value = o.get("check_online_updates")

        # toggle a boolean
        o.toggle('check_online_updates')
        self.assertEqual(not value, o.get("check_online_updates"))

        # restore original boolean
        o.set("check_online_updates", value)
        self.assertEqual(value, o.get("check_online_updates"))

        # test delayed commit
        shred = o.get("shred")
        o.set("shred", not shred)
        self.assertEqual(not shred, o.get("shred"))

        o.restore()  # abandon uncommitted changes
        self.assertEqual(shred, o.get("shred"))

        o.set("shred", shred)
        o.close()  # commit
        self.assertEqual(shred, o.get("shred"))

        # try a list
        list_values = ['a', 'b', 'c']
        o.set_list("list_test", list_values)
        self.assertEqual(list_values, o.get_list("list_test"))

        # these should always be set
        for bkey in bleachbit.Options.boolean_keys:
            self.assertIsInstance(o.get(bkey), bool)

        # language
        value = o.get_language('en')
        self.assertIsInstance(value, bool)
        o.set_language('en', True)
        self.assertTrue(o.get_language('en'))
        o.set_language('en', False)
        self.assertFalse(o.get_language('en'))
        o.set_language('en', value)

        # tree
        o.set_tree("parent", "child", True)
        self.assertTrue(o.get_tree("parent", "child"))
        o.set_tree("parent", "child", False)
        self.assertFalse(o.get_tree("parent", "child"))
        o.config.remove_option("tree", "parent.child")
        self.assertFalse(o.get_tree("parent", "child"))

    def test_keep_list(self):
        """Test for get_whitelist_paths() / set_whitelist_paths()"""
        o = bleachbit.Options.options
        # FIXME: finish renaming whitelist to keep list
        self.assertIsInstance(o.get_whitelist_paths(), list)
        # abspath() adds the drive that Windows needs
        keep_list = [('file', os.path.abspath('/home/foo')),
                     ('folder', os.path.abspath('/home')),
                     ('file', os.path.abspath('/home/unicode/кодирование'))]
        old_keep_list = o.get_whitelist_paths()
        o.config.remove_section('whitelist/paths')
        self.assertIsInstance(o.get_whitelist_paths(), list)
        self.assertEqual(o.get_whitelist_paths(), [])
        o.set_whitelist_paths(keep_list)
        self.assertIsInstance(o.get_whitelist_paths(), list)
        self.assertEqual(set(keep_list), set(o.get_whitelist_paths()))
        o.set_whitelist_paths(old_keep_list)
        o.close()
        self.assertEqual(set(old_keep_list), set(o.get_whitelist_paths()))

    def test_paths_keep_surrounding_whitespace(self):
        """Keep list and custom paths come back unchanged after a restart"""
        self._write_private_options_file('[bleachbit]\n')
        data = os.path.abspath('/data')
        keep_list = [('folder', data + '/Photos '), ('file', data + '/b.txt\t'),
                     ('folder', data + '/plain'), ('file', data + '/cr\rpath'),
                     ('folder', data + '/nl\n  path')]
        custom = [('folder', data + '/old\u00a0')]
        drives = [data + '/drive ', data + '/cr\rdrive', data + '/plain']
        o = bleachbit.Options.Options()
        try:
            o.set_whitelist_paths(keep_list)
            o.set_custom_paths(custom)
            o.set_list('shred_drives', drives)
            o.commit()
        finally:
            o.close()
        o2 = bleachbit.Options.Options()
        try:
            self.assertEqual(o2.get_whitelist_paths(), keep_list)
            self.assertEqual(o2.get_custom_paths(), custom)
            self.assertEqual(o2.get_list('shred_drives'), drives)
        finally:
            o2.close()

    def test_paths_ignore_relative(self):
        """A relative path, quoted or not, is ignored: the GUI never
        writes one, and a legacy value starting with a quote is one"""
        data = os.path.abspath('/data')
        self._write_private_options_file(
            '[bleachbit]\n[whitelist/paths]\n'
            '0_type = file\n0_path = " foo"\n'
            '1_type = file\n1_path = "foo"\n'
            '2_type = file\n2_path = "\\tfoo"\n'
            '3_type = file\n3_path = foo\n'
            f'4_type = folder\n4_path = {data}\n')
        o = bleachbit.Options.Options()
        try:
            with self.assertLogs('bleachbit.Options', level='WARNING') as logs:
                self.assertEqual(o.get_whitelist_paths(), [('folder', data)])
        finally:
            o.close()
        self.assertEqual(len(logs.output), 4)

    def test_init_configuration(self):
        """Test for init_configuration()"""
        if os.path.exists(bleachbit.options_file):
            os.remove(bleachbit.options_file)
        self.assertNotExists(bleachbit.options_file)
        bleachbit.Options.init_configuration()
        self.assertExists(bleachbit.options_file)

    def test_init_configuration_chown_under_sudo(self):
        """init_configuration() must give the new file back to the sudo user"""
        with mock.patch('bleachbit.General.sudo_mode', return_value=True), \
                mock.patch('bleachbit.General.chownself') as mock_chownself:
            bleachbit.Options.init_configuration()
        mock_chownself.assert_any_call(bleachbit.options_file, mock.ANY)

    def test_init_configuration_refuses_raced_in_file(self):
        """A file that takes the name after the remove is left alone"""
        filename = self._write_private_options_file('[bleachbit]\n')
        victim = os.path.join(self.mkdtemp(), 'victim')
        with open(victim, 'w', encoding='utf-8') as handle:
            handle.write('victim\n')
        real_remove = os.remove

        def remove_then_link(path):
            real_remove(path)
            if path == filename:
                os.link(victim, path)

        with mock.patch('bleachbit.Options.os.remove',
                        side_effect=remove_then_link), \
                mock.patch('bleachbit.General.sudo_mode', return_value=True), \
                mock.patch('bleachbit.General.chownself') as mock_chownself:
            with self.assertRaises(FileExistsError):
                bleachbit.Options.init_configuration()
        mock_chownself.assert_not_called()
        with open(victim, 'r', encoding='utf-8') as handle:
            self.assertEqual(handle.read(), 'victim\n')

    def test_open_config_write_refuses_symlink(self):
        """The config write must not follow a symlink to another file"""
        filename = self.write_file('cfg_target', b'keepme')
        with mock.patch('bleachbit.FileUtilities.os.path.islink',
                        side_effect=lambda p: p == filename):
            with self.assertRaises(OSError):
                # nested with() so a regression that returns a handle
                # instead of raising does not leak it
                with bleachbit.Options._open_config_write(filename):
                    pass
        with open(filename, 'rb') as f:
            self.assertEqual(f.read(), b'keepme')

    def _start_blocked(self, thread):
        """Start thread and return once it waits for a file in use"""
        blocked = threading.Event()
        sleep = time.sleep

        def retry_sleep(seconds):
            blocked.set()
            sleep(seconds)

        with mock.patch('bleachbit.Options.time.sleep', retry_sleep):
            thread.start()
            self.assertTrue(blocked.wait(10))

    @common.skipUnlessWindows
    def test_read_waits_for_save(self):
        """Settings are never read while another instance rewrites them"""
        contents = '[bleachbit]\nshred = True\n'
        filename = self._write_private_options_file(contents)
        loaded = []
        thread = threading.Thread(
            target=lambda: loaded.append(bleachbit.Options.Options()))
        # Opening it empties the file
        with bleachbit.Options._open_config_write(filename) as f:
            with mock.patch('bleachbit.Options.SHARE_TIMEOUT_SECS', 0), \
                    self.assertLogs('bleachbit.Options', level='ERROR'):
                o = bleachbit.Options.Options()
            # Cleaning would ignore the keep list, so it must be an error
            self.assertTrue(o.read_error)
            o.close()
            self._start_blocked(thread)
            self.assertEqual(loaded, [])
            f.write(contents)
        thread.join(10)
        o = loaded[0]
        self.addCleanup(o.cancel_pending_flush)
        self.assertIsNone(o.read_error)
        self.assertTrue(o.get('shred'))

    @common.skipUnlessWindows
    def test_save_waits_for_read(self):
        """A save does not empty the file while another instance reads it"""
        filename = self._write_private_options_file('[bleachbit]\nold = 1\n')

        def save():
            with bleachbit.Options._open_config_write(filename) as f:
                f.write('[bleachbit]\nnew = 1\n')

        thread = threading.Thread(target=save)
        with bleachbit.Options._open_config_read(filename) as f:
            with mock.patch('bleachbit.Options.SHARE_TIMEOUT_SECS', 0), \
                    self.assertRaises(PermissionError):
                save()
            self._start_blocked(thread)
            self.assertTrue(thread.is_alive())
            self.assertIn('old = 1', f.read())
        thread.join(10)
        with bleachbit.Options._open_config_read(filename) as f:
            self.assertIn('new = 1', f.read())
        os.remove(filename)
        with self.assertRaises(FileNotFoundError):
            bleachbit.Options._open_config_read(filename).close()

    @common.skipUnlessWindows
    def test_failed_read_does_not_block_save(self):
        """A read that fails after opening the file lets go of it"""
        filename = self._write_private_options_file('[bleachbit]\n')
        with mock.patch('msvcrt.open_osfhandle',
                        side_effect=OSError(24, 'Too many open files')), \
                self.assertRaises(OSError):
            bleachbit.Options._open_config_read(filename).close()
        with mock.patch('bleachbit.Options.SHARE_TIMEOUT_SECS', 0):
            bleachbit.Options._open_config_write(filename).close()

    def test_remove_invalid_values(self):
        """Test remove_invalid_values()"""
        def _test_remove_invalid(contents, expected):
            with open(bleachbit.options_file, 'w', encoding='utf-8-sig') as f:
                f.write(contents)
            o = bleachbit.Options.Options()
            try:
                self.assertEqual(o.remove_invalid_values(), expected)
                self.assertEqual(o.remove_invalid_values(), [])
                return o
            finally:
                # cancel any real flush timer restore() may have scheduled
                o.cancel_pending_flush()

        # test blank
        _test_remove_invalid('', [])
        _test_remove_invalid('[bleachbit]\n', [])

        # test valid but non-standard boolean
        _test_remove_invalid('[bleachbit]\nshred=f\n', [])

        # test invalid boolean
        # https://github.com/bleachbit/bleachbit/issues/560#issuecomment-497361700
        # https://github.com/bleachbit/bleachbit/issues/1305
        o = _test_remove_invalid(
            "[bleachbit]\nshred=['True']\ndebug=['False']\n"
            "window_x=left\nauto_hide=False\n"
            "[tree]\nsystem.cache=True\n",
            ['debug', 'shred', 'window_x'])
        # the rest of the file is kept
        self.assertFalse(o.get('auto_hide'))
        self.assertTrue(o.get_tree('system', 'cache'))

        # an invalid value inherited from [DEFAULT]
        o = _test_remove_invalid(
            '[DEFAULT]\nwindow_font_size=left\n[bleachbit]\n',
            ['window_font_size'])
        self.assertFalse(o.has_option('window_font_size'))

        # a valid [DEFAULT] value under an invalid one is kept
        o = _test_remove_invalid(
            "[DEFAULT]\nshred=True\nwindow_x=10\n"
            "[bleachbit]\nshred=['False']\nwindow_x=left\n",
            ['shred', 'window_x'])
        self.assertTrue(o.get('shred'))
        self.assertEqual(o.get('window_x'), 10)
        os.remove(bleachbit.options_file)

    def test_get_invalid_value(self):
        """A corrupt value must not raise before the GUI can remove it"""
        self._write_private_options_file(
            '[bleachbit]\ndark_mode = Tru\nwindow_x = left\n')
        o = bleachbit.Options.Options()
        try:
            with self.assertLogs('bleachbit.Options',
                                 level='WARNING') as log_context:
                self.assertTrue(o.get('dark_mode'))
                self.assertIsNone(o.get('window_x'))
                # some options are read once per file, so warn only once
                self.assertTrue(o.get('dark_mode'))
            self.assertEqual(len(log_context.output), 2)
            self.assertEqual(o.remove_invalid_values(),
                             ['dark_mode', 'window_x'])
        finally:
            o.cancel_pending_flush()

    def test_get_language_invalid_value(self):
        """An invalid language value must match what get_languages() keeps"""
        self._write_private_options_file(
            "[preserve_languages]\nen = True\nzz = ['False']\n")
        o = bleachbit.Options.Options()
        try:
            with self.assertLogs('bleachbit.Options', level='WARNING'):
                self.assertTrue(o.get_language('zz'))
            self.assertIn('zz', o.get_languages())
        finally:
            o.cancel_pending_flush()

    def test_duplicate_key_keeps_later_sections(self):
        """A duplicate key must not stop the read before the keep list"""
        keep_path = os.path.abspath('/home/keep')
        self._write_private_options_file(f'''[bleachbit]
expert_mode = False
expert_mode = True
[whitelist/paths]
0_type = folder
0_path = {keep_path}
''')
        o = bleachbit.Options.Options()
        try:
            self.assertTrue(o.get('expert_mode'))
            self.assertEqual(o.get_whitelist_paths(),
                             [('folder', keep_path)])
        finally:
            o.cancel_pending_flush()

    def test_unreadable_file_stays_in_place(self):
        """A malformed file is neither moved aside nor overwritten"""
        filename = self._write_private_options_file('')
        contents = '[bleachbit]\nshred = True\n'.encode('utf-16')
        with open(filename, 'wb') as handle:
            handle.write(contents)
        with self.assertLogs('bleachbit.Options', level='ERROR'):
            o = bleachbit.Options.Options()
        try:
            self.assertIsNotNone(o.read_error)
            o.set('test_key', 'lost')
            o.commit()
            self.assertTrue(o._dirty)
        finally:
            o.close()
        with open(filename, 'rb') as handle:
            self.assertEqual(handle.read(), contents)
        self.assertFalse(os.path.exists(filename + '.bad'))

    @common.also_with_sudo
    def test_reset_moves_file_aside_and_restores_defaults(self):
        """reset() renames the unreadable file and unblocks writing"""
        filename = self._write_private_options_file('no header\n')
        with self.assertLogs('bleachbit.Options', level='ERROR'):
            o = bleachbit.Options.Options()
        try:
            self.assertIsNotNone(o.read_error)
            o.reset()
            self.assertIsNone(o.read_error)
            self.assertFalse(os.path.lexists(filename))
            with open(filename + '.bad', 'r', encoding='utf-8-sig') as handle:
                self.assertEqual(handle.read(), 'no header\n')
            o.set('test_key', 'saved')
            o.commit()
            self.assertFalse(o._dirty)
        finally:
            o.close()
        with open(filename, encoding='utf-8-sig') as handle:
            self.assertIn('test_key = saved', handle.read())

    @common.skipIfWindows
    @common.also_with_sudo
    def test_reset_refuses_linked_config_dir_as_root(self):
        """Root cannot reset settings through a user-owned directory link."""
        base = self.mkdtemp()
        target = self.mkdir(os.path.join(base, 'target'))
        contents = b'[bleachbit]\nshred = True\n'
        filename = self.write_file(os.path.join(target, 'bleachbit.ini'),
                                   contents)
        link = os.path.join(base, 'bleachbit')
        os.symlink(target, link)
        if common.have_root():
            # Root trusts its own links, so make this one user-owned.
            os.chown(link, bleachbit.General.get_real_uid() or 1, -1,
                     follow_symlinks=False)
            root_context = nullcontext()
        else:
            root_context = mock.patch('os.geteuid', return_value=0)

        with root_context, mock.patch.object(
                bleachbit, 'options_file', os.path.join(link, 'bleachbit.ini')):
            with self.assertLogs('bleachbit.Options', level='ERROR'):
                o = bleachbit.Options.Options()
            try:
                read_error = o.read_error
                self.assertIn('refusing to go through a link', read_error)
                with self.assertRaises(PermissionError):
                    o.reset()
                self.assertEqual(o.read_error, read_error)
            finally:
                o.close()

        self.assertEqual(os.listdir(target), ['bleachbit.ini'])
        with open(filename, 'rb') as handle:
            self.assertEqual(handle.read(), contents)

    def test_reset_keeps_older_bad_files(self):
        """Moving an unreadable file aside keeps older .bad files"""
        filename = self._write_private_options_file('no header\n')
        for suffix in ('.bad', '.bad.1'):
            with open(filename + suffix, 'w', encoding='utf-8') as handle:
                handle.write(suffix)
        with self.assertLogs('bleachbit.Options', level='ERROR'):
            o = bleachbit.Options.Options()
        try:
            o.reset()
        finally:
            o.close()
        for suffix, contents in (('.bad', '.bad'), ('.bad.1', '.bad.1'),
                                 ('.bad.2', 'no header\n')):
            with open(filename + suffix, 'r', encoding='utf-8-sig') as handle:
                self.assertEqual(handle.read(), contents)

    def test_reset_fails_when_move_fails(self):
        """reset() raises and stays blocked when the file cannot move"""
        filename = self._write_private_options_file('no header\n')
        denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        with self.assertLogs('bleachbit.Options', level='ERROR'):
            o = bleachbit.Options.Options()
        try:
            with mock.patch('os.replace', side_effect=denied):
                with self.assertRaises(PermissionError):
                    o.reset()
            self.assertIsNotNone(o.read_error)
        finally:
            o.close()
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            self.assertEqual(handle.read(), 'no header\n')

    def test_reset_with_missing_file(self):
        """reset() needs no move when the file is already missing"""
        filename = self._write_private_options_file('no header\n')
        with self.assertLogs('bleachbit.Options', level='ERROR'):
            o = bleachbit.Options.Options()
        try:
            os.unlink(filename)
            o.reset()
            self.assertIsNone(o.read_error)
        finally:
            o.close()
        self.assertFalse(os.path.exists(filename + '.bad'))

    def test_failed_read_does_not_overwrite_options(self):
        """Neither a forced save nor close replaces unread settings."""
        contents = '[bleachbit]\nshred = True\n'
        filename = self._write_private_options_file(contents)
        with mock.patch('bleachbit.Options._open_config_read',
                        side_effect=PermissionError('cannot read settings')), \
                self.assertLogs('bleachbit.Options', level='ERROR'):
            o = bleachbit.Options.Options()
        try:
            self.assertEqual(o.read_error, 'cannot read settings')
            o.commit()
            o.set('test_key', 'value')
        finally:
            o.close()
        with open(filename, encoding='utf-8-sig') as handle:
            self.assertEqual(handle.read(), contents)

    def test_purge(self):
        """Test purging"""
        # By default ConfigParser stores keys (the filenames) as lowercase.
        # This needs special consideration when combined with purging.
        o1 = bleachbit.Options.Options()
        pathname = self.write_file('foo.xml')
        myhash = '0ABCD'
        o1.set_hashpath(pathname, myhash)
        o1.close()
        self.assertEqual(myhash, o1.get_hashpath(pathname))
        if IS_WINDOWS:
            # check case sensitivity
            self.assertEqual(myhash, o1.get_hashpath(pathname.upper()))

        # reopen
        o2 = bleachbit.Options.Options()
        # write something, which triggers the purge
        o2.set('dummypath', 'dummyvalue', 'hashpath')
        o2.commit()
        # verify the path was not purged
        self.assertTrue(os.path.exists(pathname))
        self.assertEqual(myhash, o2.get_hashpath(pathname))

        # delete the path
        os.remove(pathname)
        # close and reopen
        o2.close()
        o3 = bleachbit.Options.Options()
        # write something, which triggers the purge
        o3.set('dummypath', 'dummyvalue', 'hashpath')
        o3.commit()
        # verify the path was purged
        self.assertIsNone(o3.get_hashpath(pathname))
        o3.close()

    def test_abbreviations(self):
        """Test non-standard, abbreviated booleans T and F"""

        # set values
        o = bleachbit.Options.options
        if not o.config.has_section('test'):
            o.config.add_section('test')
        o.config.set('test', 'test_t_upper', 'T')
        o.config.set('test', 'test_f_upper', 'F')
        o.config.set('test', 'test_t_lower', 't')
        o.config.set('test', 'test_f_lower', 'f')

        # read
        self.assertEqual(o.config.getboolean('test', 'test_t_upper'), True)
        self.assertEqual(o.config.getboolean('test', 'test_t_lower'), True)
        self.assertEqual(o.config.getboolean('test', 'test_f_upper'), False)
        self.assertEqual(o.config.getboolean('test', 'test_f_lower'), False)

    def test_percent(self):
        """Test that the percent sign can be used without quoting the string"""
        # https://github.com/bleachbit/bleachbit/issues/205

        opt = bleachbit.Options.options.config
        if not opt.has_section('test'):
            opt.add_section('test')
        opt.set('test', 'filename', '/var/log/samba/log.%m')

        # read
        self.assertEqual(opt.get('test', 'filename'), '/var/log/samba/log.%m')

    def test_error_disk_full(self):
        """Test graceful degradation when disk is full"""
        disk_full_error = OSError('No space left on device')
        disk_full_error.errno = errno.ENOSPC
        o = bleachbit.Options.Options()
        try:
            with mock.patch('builtins.open', side_effect=disk_full_error):
                with self.assertLogs(level='ERROR') as log_context:
                    o.set('test_key', 'test_value')
                    o.commit()
            self.assertIn('Disk was full', log_context.output[0])
            self.assertIn(bleachbit.options_file, log_context.output[0])
            self.assertEqual(o.get('test_key'), 'test_value')
        finally:
            # forced commit() failure above never clears dirty/cancels the timer
            o.cancel_pending_flush()

    def test_error_other_write_errors(self):
        """Test that other write errors are logged instead of raised"""
        o = bleachbit.Options.Options()
        try:
            for err in (errno.EROFS, errno.EPERM, errno.EDQUOT, errno.EIO):
                with self.subTest(errno=errno.errorcode[err]):
                    with mock.patch('builtins.open',
                                    side_effect=OSError(err, os.strerror(err))):
                        with self.assertLogs(level='ERROR') as log_context:
                            o.set('test_key', str(err))
                            o.commit()
                    self.assertIn(bleachbit.options_file,
                                  log_context.output[0])
                    self.assertTrue(o._dirty)
        finally:
            o.cancel_pending_flush()

    def test_failed_write_keeps_old_file(self):
        """A write that fails part way must leave the old file whole"""
        filename = self._write_private_options_file('''[bleachbit]
[whitelist/paths]
0_type = folder
0_path = /home/keep
''')
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            old_contents = handle.read()

        def write_then_fail(fileobj, *_args, **_kwargs):
            fileobj.write('[bleachbit]\n')
            raise OSError(errno.ENOSPC, 'No space left on device')

        o = bleachbit.Options.Options()
        try:
            with mock.patch.object(o.config, 'write', side_effect=write_then_fail):
                with self.assertLogs(level='ERROR'):
                    o.commit()
        finally:
            o.cancel_pending_flush()
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            self.assertEqual(handle.read(), old_contents)
        self.assertEqual(
            [name for name in os.listdir(self.tempdir) if name.endswith('.tmp')], [])

    @common.skipIfWindows
    def test_new_file_not_published_when_chown_fails(self):
        """Under sudo a new file that cannot be given to the user is not
        moved into place, since the user could not read it afterwards"""
        filename = os.path.join(self.mkdtemp(), 'bleachbit.ini')
        config = bleachbit.Options.configparser.RawConfigParser()
        config.add_section('bleachbit')
        with mock.patch('bleachbit.General.sudo_mode', return_value=True), \
                mock.patch('bleachbit.General.chownself',
                           return_value=False) as mock_chownself:
            with self.assertRaises(OSError):
                bleachbit.Options._write_config_file(config, filename)
        self.assertNotExists(filename)
        self.assertEqual(os.listdir(os.path.dirname(filename)), [])
        mock_chownself.assert_called_once()
        self.assertIsInstance(mock_chownself.call_args[0][1], int)
        with mock.patch('bleachbit.General.sudo_mode', return_value=True), \
                mock.patch('bleachbit.General.chownself', return_value=True):
            bleachbit.Options._write_config_file(config, filename)
        self.assertExists(filename)

    @common.skipIfWindows
    def test_swapped_temp_file_keeps_link_target(self):
        """Swapping the temporary file for a link leaves its target alone"""
        filename = self._write_private_options_file('')
        victim = os.path.join(self.mkdtemp(), 'victim')
        real_mkstemp = bleachbit.Options.tempfile.mkstemp

        def swap_for_link(temp_path):
            os.remove(temp_path)
            os.symlink(victim, temp_path)
            swapped.append(temp_path)

        def mkstemp_then_swap(*args, **kwargs):
            fd, temp_path = real_mkstemp(*args, **kwargs)
            swap_for_link(temp_path)
            return fd, temp_path

        # before the file is opened, and before its mode and owner are set
        for when in ('mkstemp', 'write'):
            with self.subTest(when=when):
                swapped = []
                with open(filename, 'w', encoding='utf-8') as handle:
                    handle.write('[bleachbit]\n')
                os.chmod(filename, 0o600)
                with open(victim, 'w', encoding='utf-8') as handle:
                    handle.write('victim\n')
                os.chmod(victim, 0o700)
                o = bleachbit.Options.Options()
                def write_then_swap(fileobj, *args,
                                    _real_write=o.config.write, **kwargs):
                    _real_write(fileobj, *args, **kwargs)
                    prefix = os.path.basename(filename) + '.'
                    for name in os.listdir(self.tempdir):
                        if name.startswith(prefix) and name.endswith('.tmp'):
                            swap_for_link(os.path.join(self.tempdir, name))

                if when == 'mkstemp':
                    patcher = mock.patch('bleachbit.Options.tempfile.mkstemp',
                                         side_effect=mkstemp_then_swap)
                else:
                    patcher = mock.patch.object(o.config, 'write',
                                                side_effect=write_then_swap)
                try:
                    with patcher:
                        o.commit()
                finally:
                    o.close()
                    if os.path.islink(filename):
                        os.remove(filename)
                self.assertEqual(len(swapped), 1)
                self.assertEqual(stat.S_IMODE(os.stat(victim).st_mode), 0o700)
                with open(victim, 'r', encoding='utf-8') as handle:
                    self.assertEqual(handle.read(), 'victim\n')

    @common.skipIfWindows
    def test_replace_drops_setuid(self):
        """The new file keeps the old permissions without the setuid bit"""
        filename = self._write_private_options_file('[bleachbit]\n')
        os.chmod(filename, 0o4700)
        if not os.stat(filename).st_mode & stat.S_ISUID:
            self.skipTest('the file system drops the setuid bit')
        o = bleachbit.Options.Options()
        try:
            o.commit()
        finally:
            o.close()
        self.assertEqual(stat.S_IMODE(os.stat(filename).st_mode), 0o700)

    def test_write_in_place_when_move_is_denied(self):
        """A writable file is saved in place when it cannot be replaced"""
        filename = self._write_private_options_file('[bleachbit]\n')
        denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        busy = OSError(errno.EBUSY, os.strerror(errno.EBUSY))
        for target, error in (('tempfile.mkstemp', denied),
                              ('os.replace', denied), ('os.replace', busy)):
            value = f'{target} {error.errno}'
            with self.subTest(value=value):
                o = bleachbit.Options.Options()
                try:
                    o.set('test_key', value)
                    with mock.patch(target, side_effect=error):
                        o.commit()
                    self.assertFalse(o._dirty)
                finally:
                    o.close()
                with open(filename, 'r', encoding='utf-8-sig') as handle:
                    self.assertIn(f'test_key = {value}', handle.read())
        self.assertEqual(
            [name for name in os.listdir(self.tempdir) if name.endswith('.tmp')], [])

    @common.skipUnlessWindows
    def test_unopenable_file_is_kept_on_windows(self):
        """A file the user cannot open is left alone instead of replaced"""
        filename = self._write_private_options_file('[bleachbit]\nkept = 1\n')
        with open(filename, 'rb') as handle:
            original = handle.read()
        user = os.environ['USERNAME']
        subprocess.run(['icacls', filename, '/deny', f'{user}:(RD)'],
                       check=True, capture_output=True)
        try:
            with self.assertLogs('bleachbit.Options', level='ERROR'):
                o = bleachbit.Options.Options()
            with mock.patch('bleachbit.Options._write_config_file') as write_config:
                try:
                    self.assertIn(os.strerror(errno.EACCES), o.read_error)
                    o.set('test_key', 'lost')
                    o.commit()
                finally:
                    o.close()
                write_config.assert_not_called()
        finally:
            subprocess.run(['icacls', filename, '/remove:d', user],
                           check=True, capture_output=True)
        with open(filename, 'rb') as handle:
            self.assertEqual(handle.read(), original)

    def test_error_permission(self):
        """Test graceful degradation with permission errors"""
        permission_error = PermissionError('Permission denied')
        permission_error.errno = errno.EACCES
        o = bleachbit.Options.Options()
        try:
            with mock.patch('builtins.open', side_effect=permission_error):
                with self.assertLogs(level='ERROR') as log_context:
                    o.set('test_key', 'test_value')
                    o.commit()
            self.assertIn('Permission denied', log_context.output[0])
            self.assertIn(bleachbit.options_file, log_context.output[0])
            self.assertEqual(o.get('test_key'), 'test_value')
        finally:
            o.cancel_pending_flush()

    def test_warning(self):
        """Test warning preferences"""
        o = bleachbit.Options.options
        self.assertFalse(o.get_warning_preference('test_key'))
        o.remember_warning_preference('test_key')
        self.assertTrue(o.get_warning_preference('test_key'))
        o.close()

    def test_warning_keys_with_colons(self):
        """Test restoring warning preferences with colons in keys"""
        with open(bleachbit.options_file, 'w', encoding='utf-8-sig') as handle:
            handle.write('''[bleachbit]
[warnings]
cleaner:google_chrome:passwords = True
cleaner:microsoft_edge:passwords = True
''')
        o = None
        try:
            if sys.version_info >= (3, 10):
                with self.assertNoLogs('bleachbit.Options', level='ERROR'):
                    o = bleachbit.Options.Options()
            else:
                o = bleachbit.Options.Options()
            self.assertTrue(o.get_warning_preference(
                'cleaner:google_chrome:passwords'))
            self.assertTrue(o.get_warning_preference(
                'cleaner:microsoft_edge:passwords'))
        finally:
            if o is not None:
                o.close()

    def test_corrupt_warning_preferences_are_migrated(self):
        """Test migration of warning preferences corrupted by colon parsing"""
        with open(bleachbit.options_file, 'w', encoding='utf-8-sig') as handle:
            handle.write('''[bleachbit]
[warnings]
cleaner = google_chrome:passwords = True
protected_path = /tmp = True
''')
        o = bleachbit.Options.Options()
        try:
            self.assertTrue(o.get_warning_preference(
                'cleaner:google_chrome:passwords'))
            self.assertTrue(o.get_warning_preference(
                protected_path_warning_key('/tmp')))
            self.assertFalse(o.config.has_option('warnings', 'cleaner'))
            self.assertFalse(o.config.has_option('warnings', 'protected_path'))
            o.commit()
        finally:
            o.close()
        with open(bleachbit.options_file, 'r', encoding='utf-8-sig') as handle:
            contents = handle.read()
        self.assertIn('cleaner:google_chrome:passwords = True', contents)
        self.assertIn(f'{protected_path_warning_key("/tmp")} = True', contents)
        self.assertNotIn('cleaner = google_chrome:passwords = True', contents)
        self.assertNotIn('protected_path = /tmp = True', contents)

    def test_protected_path_warning_keys(self):
        """Test paths that cannot be INI keys and raw keys from older files"""
        keep_path = os.path.abspath('/home/keep')
        filename = self._write_private_options_file(f'''[bleachbit]
[warnings]
protected_path = /srv/old=1 = True
protected_path:/srv/raw = True
protected_path:/srv/other=2 = True
[whitelist/paths]
0_type = folder
0_path = {keep_path}
''')
        cleaner_xml = self.write_file('a=b.xml')
        o = bleachbit.Options.Options()
        try:
            o.remember_warning_preference(
                protected_path_warning_key('/srv/year=2023'))
            o.set_hashpath(cleaner_xml, '0ABCD')
            o.commit()
        finally:
            o.close()
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            contents = handle.read()
        self.assertNotIn('protected_path:/', contents)

        o2 = bleachbit.Options.Options()
        try:
            for path in ('/srv/year=2023', '/srv/old=1', '/srv/raw',
                         '/srv/other=2'):
                self.assertTrue(o2.get_warning_preference(
                    protected_path_warning_key(path)), path)
            self.assertEqual(o2.get_whitelist_paths(),
                             [('folder', keep_path)])
        finally:
            o2.close()

    @common.skipIfWindows
    def test_hashpath_skips_keys_that_do_not_read_back(self):
        """Paths with a line break or edge whitespace get no hashpath key"""
        filename = self._write_private_options_file('[bleachbit]\n')
        dirname = self.mkdtemp()
        paths = [os.path.join(dirname, name)
                 for name in ('a\nb.xml', 'c.xml ')]
        for path in paths:
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('<cleaner/>')
        o = bleachbit.Options.Options()
        try:
            with self.assertLogs('bleachbit.Options', level='WARNING'):
                for path in paths:
                    o.set_hashpath(path, 'HASH')
            o.commit()
        finally:
            o.close()
        with open(filename, 'r', encoding='utf-8-sig') as handle:
            self.assertNotIn('HASH', handle.read())

    def test_overrides(self):
        """Test CLI override functionality"""
        o = bleachbit.Options.options

        debug_default = is_debugging_enabled_via_cli()

        # Check defaults which are assumed in later tests.
        self.assertFalse(o.get('shred'))
        self.assertEqual(o.get('debug'), debug_default)
        self.assertTrue(o.get('delete_confirmation'))

        # Test basic override
        o.set_override('shred', True)
        self.assertTrue(o.get('shred'))

        # Test that override takes precedence over get
        o.set('shred', False)
        self.assertTrue(o.get('shred'))  # override should still return True

        # Test multiple overrides
        o.set_override('debug', True)
        o.set_override('delete_confirmation', False)
        self.assertTrue(o.get('debug'))
        self.assertFalse(o.get('delete_confirmation'))

        # Test that flush doesn't write overridden values
        # First set persistent values different from overrides
        o.set('shred', False)
        o.set('debug', False)
        o.set('delete_confirmation', True)
        o.commit()

        # Verify overrides still work after flush
        self.assertTrue(o.get('shred'))
        self.assertTrue(o.get('debug'))
        self.assertFalse(o.get('delete_confirmation'))

        # Create new instance to verify persistent values were written correctly
        o2 = bleachbit.Options.Options()
        self.assertFalse(o2.get('shred'))
        self.assertEqual(o2.get('debug'), debug_default)
        self.assertTrue(o2.get('delete_confirmation'))
        o2.close()

    def test_override_does_not_persist(self):
        """Test that overrides don't persist after process restart"""
        o = bleachbit.Options.options

        # Set an override
        o.set_override('shred', True)
        self.assertTrue(o.get('shred'))

        # Create new instance (simulating process restart)
        o2 = bleachbit.Options.Options()
        # Override should not exist in new instance
        self.assertNotIn(('bleachbit', 'shred'), o2.overrides)
        o2.close()

        # Clean up
        o.reset_overrides()

    def test_override_with_sections(self):
        """Test overrides work with different sections"""
        o = bleachbit.Options.options

        # Test override in non-default section
        if not o.config.has_section('test_section'):
            o.config.add_section('test_section')
        o.config.set('test_section', 'test_key', 'original_value')

        o.set_override('test_key', 'override_value', section='test_section')
        self.assertEqual(
            o.get('test_key', section='test_section'), 'override_value')

        # Verify flush doesn't write override
        o.commit()
        o2 = bleachbit.Options.Options()
        self.assertEqual(
            o2.get('test_key', section='test_section'), 'original_value')
        o2.close()

        # Clean up
        o.reset_overrides()
        if o.config.has_section('test_section'):
            o.config.remove_section('test_section')

    def test_flush_mechanisms_timer_and_close(self):
        """Test that changes flush correctly via timer fire or explicit close()."""
        keep_path = os.path.abspath('/tmp/a')
        custom_path = os.path.abspath('/tmp/b')
        with mock.patch('bleachbit.Options.threading.Timer', FakeTimer):
            for commit_method in ['timer', 'close']:
                with self.subTest(commit=commit_method):
                    self._write_seed_options_file()
                    o = bleachbit.Options.Options()

                    def assert_pending_changes_uncommitted(instance):
                        self.assertFalse(instance.get('shred'))
                        self.assertIsNone(instance.get_list('list_test'))
                        self.assertEqual([], instance.get_whitelist_paths())
                        self.assertEqual([], instance.get_custom_paths())
                        self.assertFalse(instance.get_language('zz'))
                        self.assertFalse(instance.get_tree('system', 'cache'))
                        self.assertFalse(
                            instance.get_warning_preference('warn_key'))

                    # Ensure initial state has no pending changes
                    assert_pending_changes_uncommitted(o)

                    # Guard against premature flush
                    with mock.patch('builtins.open', side_effect=AssertionError('unexpected flush')):
                        o.set('shred', True)
                        o.set_list('list_test', ['a', 'b'])
                        o.set_whitelist_paths([('file', keep_path)])
                        o.set_custom_paths([('folder', custom_path)])
                        o.set_language('zz', True)
                        o.set_tree('system', 'cache', True)
                        o.remember_warning_preference('warn_key')

                    pending_timer = FakeTimer.instances[-1]
                    self.assertTrue(pending_timer.started)

                    # Verify uncommitted changes are invisible to new instance
                    o2 = bleachbit.Options.Options()
                    assert_pending_changes_uncommitted(o2)
                    o2.close()

                    # Commit via the specific mechanism being tested
                    if commit_method == 'timer':
                        pending_timer.fire()
                    else:
                        o.close()

                    # Verify all changes persisted
                    o3 = bleachbit.Options.Options()
                    self.assertTrue(o3.get('shred'))
                    self.assertEqual(['a', 'b'], o3.get_list('list_test'))
                    self.assertEqual([('file', keep_path)],
                                     o3.get_whitelist_paths())
                    self.assertEqual([('folder', custom_path)],
                                     o3.get_custom_paths())
                    self.assertTrue(o3.get_language('zz'))
                    self.assertTrue(o3.get_tree('system', 'cache'))
                    self.assertTrue(o3.get_warning_preference('warn_key'))
                    o3.close()

                    if commit_method == 'timer':
                        o.close()

    def test_mutators_flush_atomically_with_lock(self):
        """Test that mutating self.config and scheduling the flush is atomic"""
        self._write_seed_options_file()

        mutators = (
            ('set', lambda o: o.set('shred', 'RACE_PROBE')),
            ('set_list', lambda o: o.set_list('race_list', ['x'])),
            ('set_tree', lambda o: o.set_tree(
                'race_parent', 'race_child', True)),
            ('remember_warning_preference',
             lambda o: o.remember_warning_preference('race_key')),
        )

        with mock.patch('bleachbit.Options.threading.Timer', FakeTimer):
            for name, mutate in mutators:
                with self.subTest(mutator=name):
                    o = bleachbit.Options.Options()
                    entered = threading.Event()
                    finish = threading.Event()
                    real_schedule_flush = o._Options__schedule_flush

                    # blocks mid-flush so a concurrent lock probe can check who holds the lock
                    def blocking_schedule_flush():
                        # The closure runs inside the iteration that defines these names.
                        # pylint: disable=cell-var-from-loop
                        entered.set()
                        finish.wait(timeout=5)
                        real_schedule_flush()

                    with mock.patch.object(
                            o, '_Options__schedule_flush',
                            side_effect=blocking_schedule_flush):
                        t = threading.Thread(
                            target=mutate, args=(o,))
                        t.start()
                        self.assertTrue(
                            entered.wait(timeout=5),
                            f'{name}() never reached __schedule_flush')
                        # A `with` would block; this probes who holds the
                        # lock and must give up after the timeout.
                        # pylint: disable=consider-using-with
                        acquired = o._flush_lock.acquire(timeout=0.2)
                        if acquired:
                            o._flush_lock.release()
                        finish.set()
                        t.join(timeout=5)

                    self.assertFalse(
                        acquired,
                        f'{name}() released _flush_lock between '
                        'mutating self.config and scheduling the '
                        'flush - a concurrent background flush could '
                        'observe and persist the change before '
                        'restore() gets a chance to discard it')
                    # cancel_pending_flush(), not close(): probe values must never hit disk
                    o.cancel_pending_flush()

    @common.skipIfWindows
    def test_restore_link_as_root(self):
        """restore() follows no link at the configuration file as root"""
        target = self.write_file('options-link-target',
                                 b'[bleachbit]\nshred = True\n')
        if os.path.exists(bleachbit.options_file):
            os.unlink(bleachbit.options_file)
        os.symlink(target, bleachbit.options_file)
        try:
            o = bleachbit.Options.Options()
            self.assertTrue(o.get('shred'))
            with mock.patch('os.geteuid', return_value=0):
                o.restore()
            self.assertFalse(o.get('shred'))
            # The callers that clean must know the keep list is missing
            self.assertIn('link', o.read_error)
            o.restore()
            self.assertIsNone(o.read_error)
            o.close()
        finally:
            os.unlink(bleachbit.options_file)

    def test_pause_saving(self):
        """A pause saves nothing, not even at exit, and loses nothing"""
        seed = '[bleachbit]\n'
        filename = self._write_private_options_file(seed)

        def fire_timer(options):
            timer = options._flush_timer
            timer.function(*timer.args)

        def contents():
            with open(filename, encoding='utf-8-sig') as f:
                return f.read()

        o = bleachbit.Options.Options()
        self.addCleanup(o.cancel_pending_flush)
        o.pause_saving()
        o.set('dark_mode', False)
        fire_timer(o)
        o.commit()
        self.assertEqual(contents(), seed)
        o.resume_saving()
        self.assertFalse(o.get('dark_mode'))
        fire_timer(o)
        self.assertIn('dark_mode = False', contents())
        # As when it hands over to the running instance and exits
        o.pause_saving()
        o.set('dark_mode', True)
        o.close()
        self.assertIn('dark_mode = False', contents())

    def test_resume_saving(self):
        """Unsaved settings stay until another instance saves the file"""
        paths = [('file', os.path.abspath('/home/foo'))]
        self._write_private_options_file('[bleachbit]\n')
        o = bleachbit.Options.Options()
        self.addCleanup(o.cancel_pending_flush)
        o.set('dark_mode', False)
        o.resume_saving()
        self.assertFalse(o.get('dark_mode'))
        other = bleachbit.Options.Options()
        self.addCleanup(other.cancel_pending_flush)
        other.set_whitelist_paths(paths)
        other.commit()
        self.assertEqual(o.get_whitelist_paths(), [])
        o.resume_saving()
        self.assertEqual(o.get_whitelist_paths(), paths)
        # Saving, as quitting does, no longer drops it
        o.commit()
        other.restore()
        self.assertEqual(other.get_whitelist_paths(), paths)

    def test_restore_does_not_expose_partial_configuration(self):
        """Test restore() keeps setters out until all sections are rebuilt."""
        self._write_seed_options_file()
        o = bleachbit.Options.Options()
        entered_read = threading.Event()
        continue_restore = threading.Event()
        setter_finished = threading.Event()
        restore_errors = []
        setter_errors = []
        original_read_file = o.config.read_file

        def blocking_read_file(*args, **kwargs):
            entered_read.set()
            continue_restore.wait(timeout=5)
            return original_read_file(*args, **kwargs)

        def restore():
            try:
                o.restore()
            except Exception as error:
                restore_errors.append(error)

        def set_option():
            try:
                o.set('race_probe', 'True')
            except Exception as error:
                setter_errors.append(error)
            finally:
                setter_finished.set()

        restore_thread = threading.Thread(target=restore)
        setter_thread = threading.Thread(target=set_option)
        try:
            with mock.patch.object(
                    o.config, 'read_file', side_effect=blocking_read_file):
                restore_thread.start()
                self.assertTrue(entered_read.wait(timeout=5))
                setter_thread.start()

                self.assertFalse(
                    setter_finished.wait(timeout=0.2),
                    'set() ran while restore() had cleared self.config')

                continue_restore.set()
                restore_thread.join(timeout=5)
                setter_thread.join(timeout=5)

            self.assertFalse(restore_thread.is_alive())
            self.assertFalse(setter_thread.is_alive())
            self.assertEqual([], restore_errors)
            self.assertEqual([], setter_errors)
            self.assertTrue(o.get('race_probe'))
        finally:
            continue_restore.set()
            restore_thread.join(timeout=5)
            setter_thread.join(timeout=5)
            o.cancel_pending_flush()
            o.close()

    def test_close_unregisters_atexit_and_is_idempotent(self):
        """Test close() unregisters its atexit callback and only flushes once."""
        self._write_seed_options_file()
        with mock.patch('bleachbit.Options.atexit.unregister') as mock_unregister:
            o = bleachbit.Options.Options()
            with mock.patch.object(o, '_Options__flush') as mock_flush:
                o.close()
                o.close()

            mock_flush.assert_called_once_with(force=False)
            mock_unregister.assert_called_once()

    @pytest.mark.no_xdist
    def test_unicode_paths(self):
        """Test that paths with various Unicode characters"""
        # On Linux, os.listdir() may return filenames with surrogate-escaped
        # bytes (e.g. invalid UTF-8 byte sequences decoded with
        # 'surrogateescape').  These contain unpaired surrogates (U+D800 to
        # U+DFFF) which cannot be encoded as UTF-8, causing UnicodeEncodeError
        # when ConfigParser writes the .ini file.
        # https://github.com/bleachbit/bleachbit/issues/2082

        # A drive on Windows, where /tmp alone is not absolute
        tmp = os.path.join(os.path.abspath(os.sep), 'tmp')
        test_cases = [
            ('surrogate', os.path.join(tmp, 'invalid_unicode_surrogate_\udce9')),
            ('cjk', os.path.join(tmp, '中文日本語한국어')),
            ('european', os.path.join(tmp, 'àéïöüñçß')),
            ('cyrillic', os.path.join(tmp, 'кодирование')),
            ('arabic', os.path.join(tmp, 'العربية')),
            ('emoji', os.path.join(tmp, '🎉🚀💻')),
            ('mixed', os.path.join(tmp, 'mixed_中文_àéï_\udce9')),
        ]

        def verify_paths(o, keep_list, custom_list):
            """Helper to verify whitelist and custom paths"""
            o.set_whitelist_paths(keep_list)
            o.commit()
            self.assertEqual(keep_list, o.get_whitelist_paths())

            o.set_custom_paths(custom_list)
            o.commit()
            self.assertEqual(custom_list, o.get_custom_paths())

            # Verify round-trip: new instance reads from disk
            o2 = bleachbit.Options.Options()
            self.assertEqual(keep_list, o2.get_whitelist_paths())
            self.assertEqual(custom_list, o2.get_custom_paths())
            o2.close()

        o = bleachbit.Options.options
        for name, path in test_cases:
            with self.subTest(unicode_type=name):
                keep_list = [('file', path)]
                custom_list = [('folder', path)]
                verify_paths(o, keep_list, custom_list)

        o.close()
