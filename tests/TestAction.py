# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test cases for module Action
"""

# standard imports
import itertools
import logging
import ntpath
import os
import posixpath
import shutil
import sys
import tempfile
import time
import unittest
import xml.parsers.expat
from unittest import mock
from xml.dom.minidom import parseString
from xml.sax.saxutils import quoteattr

# first party imports
from bleachbit import IS_WINDOWS, IS_POSIX, IS_LINUX, FS_CASE_SENSITIVE, logger
from bleachbit.Action import ActionProvider, ChromeOrphanedFrameworkVersions, Command, Delete, Process, has_empty_home, has_empty_var, has_glob, expand_multi_var
from bleachbit.CleanerML import CleanerML
from bleachbit import FileUtilities
from bleachbit.FileUtilities import close_delete_parent_lock
from tests import common
from tests.TestFileUtilities import ini_helper
from tests.TestFileUtilities import json_helper


def _action_str_to_commands(action_str):
    """Parse <action> and return commands"""
    dom = parseString(action_str)
    action_node = dom.childNodes[0]
    delete = Delete(action_node)
    yield from delete.get_commands()


def _action_str_to_results(action_str):
    """Parse <action> and return list of results

    It lists the files, but it does not really delete them.
    """
    return [next(cmd.execute(False)) for cmd in _action_str_to_commands(action_str)]


def benchmark_filter(filter_type):
    """Measure how fast listing files is with and without filter"""
    n_files = 100000
    logger.info('benchmark of %d files', n_files)

    # make a directory with many files
    dirname = tempfile.mkdtemp(prefix='bleachbit-action-bench')
    for x in range(0, n_files):
        common.touch_file(os.path.join(dirname, str(x)))

    # scan directory
    start = time.time()
    filter_code = ''
    if 'regex' == filter_type:
        # This regex matches everything, so the "no filter" and regex
        # are comparable
        filter_code = 'regex="."'
    action_str = f'<action command="delete" search="glob" path="{dirname}/*" {filter_code} />'
    _action_str_to_results(action_str)
    end = time.time()
    elapsed_seconds = end - start
    rate = n_files / elapsed_seconds
    logger.info('filter %s: elapsed: %.2f seconds, %.2f files/second',
                filter_type, elapsed_seconds, rate)

    # clean up
    shutil.rmtree(dirname)

    return rate


def dir_is_empty(dirname):
    """Check whether a directory is empty"""
    return not os.listdir(dirname)


class ActionTestCase(common.BleachbitTestCase):

    """Test cases for Action"""

    _TEST_PROCESS_CMD = 'cmd.exe /c dir' if IS_WINDOWS else 'dir'
    _TEST_PROCESS_SIMPLE = '<action command="process" cmd={cmd} />'

    def test_cookie_sidecars(self):
        """Clean SQLite journals only after deleting the cookie database."""
        from pathlib import Path
        from bleachbit.Action import Cookie

        for search, name in [('glob', 'cookies.sqlite'), ('file', 'Cookies'),
                             ('file', 'Extension Cookies'), ('file', 'Cookies.binarycookies')]:
            with self.subTest(name=name), mock.patch('bleachbit.Action.load_keep_list') as keep:
                root = Path(self.mkdtemp())
                profile = root / 'test-profile'
                profile.mkdir()
                database = profile / name
                database.touch()
                pattern = root / '*' / name if search == 'glob' else database
                action_str = f'<action command="cookie" search="{search}" path={quoteattr(str(pattern))}/>'
                action = Cookie(parseString(action_str).documentElement)
                for suffix in ('wal', 'shm', 'journal', 'backup'):
                    (profile / f'{name}-{suffix}').touch()
                keep.return_value = {'example.org'}
                commands = list(action.get_commands())
                self.assertEqual(1, len(commands))
                self.assertIsInstance(commands[0], Command.Function)
                keep.return_value = set()
                commands = list(action.get_commands())
                if name.endswith('.binarycookies'):
                    self.assertEqual(1, len(commands))
                    continue
                self.assertEqual(4, len(commands))
                for cmd in commands[1:]:
                    self.assertTrue(list(cmd.execute(False)))
                    self.assertFalse(list(cmd.execute(True)))
                database.unlink()
                for cmd in action.get_commands():
                    list(cmd.execute(True))
                self.assertEqual([name + '-backup'], os.listdir(profile))

    def _test_action_str(self, action_str, expect_exists=True):
        """Parse <action> and test it"""
        try:
            dom = parseString(action_str)
        except xml.parsers.expat.ExpatError as e:
            self.fail(f"parse error: {action_str}: {e}")
        action_node = dom.childNodes[0]
        command = action_node.getAttribute('command')
        filename = action_node.getAttribute('path')
        search = action_node.getAttribute('search')
        provider = None
        for actionplugin in ActionProvider.plugins:
            if actionplugin.action_key == command:
                provider = actionplugin(action_node)
        self.assertNotEqual(provider, None)
        for cmd in provider.get_commands():
            self.assertIsInstance(
                cmd, (Command.Delete, Command.Ini, Command.Json, Command.Function))
            if command not in ('process', 'process.terminate') and not has_glob(filename) and expect_exists:
                # process does not have a filename
                self.assertLExists(filename)
            # preview
            result = next(cmd.execute(really_delete=False))
            common.validate_result(self, result)
            self.assertNotEqual('/', result['path'])
            # delete
            next(cmd.execute(really_delete=True))
            if 'delete' == command:
                self.assertNotLExists(cmd.path)
            elif 'truncate' == command:
                self.assertLExists(filename)
                os.remove(filename)
                self.assertNotLExists(filename)
            elif command in ('process', 'process.terminate'):
                pass
            elif command in ('ini', 'json'):
                self.assertLExists(filename)
            else:
                raise RuntimeError(f'Unknown command {command}')
        if 'walk.all' == search:
            if expect_exists:
                self.assertTrue(dir_is_empty(
                    filename), f'directory not empty after walk.all: {filename}')

    def test_plugins_by_key_matches_plugin_scan(self):
        """plugins_by_key agrees with a linear scan of the plugins"""
        keys = {p.action_key for p in ActionProvider.plugins
                if getattr(p, 'action_key', None) is not None}
        self.assertTrue(keys)
        for key in keys:
            expected = None
            for plugin in ActionProvider.plugins:
                if getattr(plugin, 'action_key', None) == key:
                    # no break: the old scan let the last match win
                    expected = plugin
            self.assertIs(
                ActionProvider.plugins_by_key.get(key), expected, key)

    def test_plugins_by_key_indexes_late_registration(self):
        """A provider defined after bleachbit.Action is imported is indexed"""
        class LateRegisteredAction(ActionProvider):
            action_key = 'test.late.registration'

        self.assertIs(ActionProvider.plugins_by_key.get('test.late.registration'),
                      LateRegisteredAction)

    def test_delete(self):
        """Unit test for class Delete"""
        paths = ['~']
        if IS_WINDOWS:
            # Python 2.6 and later supports %foo%
            paths.append('%USERPROFILE%')
            # Python 2.5 and later supports $foo
            paths.append('${USERPROFILE}')
            paths.append('$USERPROFILE')
        elif IS_POSIX:
            paths.append('$HOME')
        for path in paths:
            for mode in ('delete', 'truncate', 'delete_forward'):
                expanded = os.path.expanduser(os.path.expandvars(path))
                filename = self.mkstemp(
                    dir=expanded, prefix='bleachbit-action-delete')
                command = mode
                if 'delete_forward' == mode:
                    # forward slash needs to be normalized on Windows
                    if IS_WINDOWS:
                        command = 'delete'
                        filename = filename.replace('\\', '/')
                    else:
                        # test not needed on this OS
                        os.remove(filename)
                        continue
                action_str = f'<action command="{command}" search="file" path="{filename}" />'
                self._test_action_str(action_str)
                self.assertNotExists(filename)

    def test_delete_special_filenames(self):
        """Unit test for deleting special filenames"""
        tests = [
            'normal',
            'space in name',
            'sigil$should-not-be-expanded',
        ]
        for test in tests:
            pathname = self.write_file(test)
            action_str = f'<action command="delete" search="file" path="{pathname}" />'
            self._test_action_str(action_str)
            self.assertNotExists(pathname)

    def test_expand_multi_var(self):
        """Unit test for the function expand_multi_var"""
        # each test is a tuple in format (input_str, vars, expected)
        tests = (
            # no variables
            ('/var/foo1', None, ('/var/foo1',)),
            # unknown variable
            ('/var/foo2$$bar$$', None, ('/var/foo2$$bar$$',)),
            # unused variable
            ('/var/foo3_$$bar$$', {'baz': ('a',)}, ('/var/foo3_$$bar$$',)),
            # used variable with one value
            ('/var/foo4_$$bar$$', {'bar': ('a',)}, ('/var/foo4_a',)),
            # used variable with two values
            ('/var/foo5_$$bar$$', {'bar': ('a', 'b')},
             ('/var/foo5_a', '/var/foo5_b')),
            # the system is case sensitive
            ('/var/foo6_$$BAR$$', {'bar': ('a',)}, ('/var/foo6_$$BAR$$',)),
            ('/var/foo7_$$bar$$', {'BAR': ('a',)}, ('/var/foo7_$$bar$$',)),
            # Windows-style
            (r'c:\temp\foo8_$$bar$$', {'bar': ('a',)}, (r'c:\temp\foo8_a',)),
            (r'$$basepath$$\file9.log', {'basepath': (
                r'c:\temp',)}, (r'c:\temp\file9.log',)),
            # two variables with one value each
            ('/var/foo10_$$foo$$_$$bar$$',
             {'foo': 'a', 'bar': 'b'}, ('/var/foo10_a_b',)),
            # two variables with 1 and 2 values, respectively
            ('/var/foo10_$$foo$$_$$bar$$',
             {'foo': 'a', 'bar': ('b', 'c')}, ('/var/foo10_a_b', '/var/foo10_a_c')),

        )

        for test in tests:
            input_str = test[0]
            variables = test[1]
            expected = test[2]
            actual = expand_multi_var(input_str, variables)
            self.assertSequenceEqual(actual, expected)

    def test_windows_system_var(self):
        """Unit test for expanding %WindowsSystem% in action paths."""
        action_xml = (
            r'<action command="delete" search="file" '
            r'path="%WindowsSystem%\foo.log"/>'
        )
        action_node = parseString(action_xml).childNodes[0]
        # absolute on every OS, so the unresolved-variable check keeps them
        expanded = [os.path.join(self.tempdir, 'Sysnative', 'foo.log'),
                    os.path.join(self.tempdir, 'SysWOW64', 'foo.log')]
        with mock.patch('bleachbit.Action.IS_WINDOWS', True), \
                mock.patch('bleachbit.Action.Windows', create=True) as mock_windows:
            mock_windows.expand_windows_system_vars.return_value = expanded
            action = Delete(action_node)
        self.assertEqual(expanded, action.paths)
        mock_windows.expand_windows_system_vars.assert_called_once_with(
            r'%WindowsSystem%\foo.log')

    def test_duplicate_var_paths(self):
        """Var values that expand to the same path are listed once"""
        action_node = parseString(
            '<action command="delete" search="file" path="$$base$$/foo"/>').childNodes[0]
        config_dir = os.path.expanduser('~/.config')
        with common.set_temporary_env('XDG_CONFIG_HOME', config_dir):
            action = Delete(action_node, {
                'base': ['$XDG_CONFIG_HOME/app', '~/.config/app', '~/snap/app']})
        expected = [os.path.expanduser(p)
                    for p in ('~/.config/app/foo', '~/snap/app/foo')]
        if IS_WINDOWS:
            expected = [os.path.normpath(p) for p in expected]
        self.assertEqual(expected, action.paths)

    def test_unresolved_var_paths(self):
        """Paths with an unset or empty variable or a $$var$$ left are skipped"""
        kept = os.path.join(self.tempdir, '$Recycle.Bin', 'foo')
        cases = (
            ('$BLEACHBIT_TEST_UNSET/foo', None, []),
            ('%BLEACHBIT_TEST_UNSET%/foo', None, []),
            ('$$nope$$/foo', None, []),
            ('$$profile$$/foo', {'profile': []}, []),
            ('~/$$profile$$/foo', {'profile': []}, []),
            ('$BLEACHBIT_TEST_EMPTY', None, []),
            ('$BLEACHBIT_TEST_EMPTY/foo', None, []),
            ('${BLEACHBIT_TEST_EMPTY}/foo', None, []),
            ('%BLEACHBIT_TEST_EMPTY%/foo', None, []),
            (os.path.join(self.tempdir, '$BLEACHBIT_TEST_EMPTY', 'foo'),
             None, []),
            # no path at all keeps its meaning, the home folder for deep scan
            ('', None, ['']),
            (kept, None, [kept]),
        )
        with common.set_temporary_env('BLEACHBIT_TEST_UNSET', None), \
                common.set_temporary_env('BLEACHBIT_TEST_EMPTY', ''):
            for raw_path, path_vars, expected in cases:
                with self.subTest(raw_path=raw_path):
                    action_node = parseString(
                        '<action command="delete" search="file"/>').childNodes[0]
                    action_node.setAttribute('path', raw_path)
                    action = Delete(action_node, path_vars)
                    self.assertEqual(expected, action.paths)

    def test_unresolved_multi_var_windows_expandvars(self):
        """A $$var$$ is skipped though Windows expandvars() turns $$ into $"""
        cases = (
            ('~/$$profile$$/foo', {'profile': []}),
            ('~/$$Config-File$$', {'Config-File': []}),
            # vuze.xml, the example in issue #616, and the path it became there
            ('$$ProgramFiles$$\\Vuze\\backup\\', None),
            ('%$ProgramFiles$$%\\Vuze\\backup', None),
        )
        for raw_path, path_vars in cases:
            with self.subTest(raw_path=raw_path):
                action_node = parseString(
                    '<action command="delete" search="walk.all"/>').childNodes[0]
                action_node.setAttribute('path', raw_path)
                with mock.patch('os.path.expandvars', ntpath.expandvars):
                    action = Delete(action_node, path_vars)
                self.assertEqual([], action.paths)

    def test_deep_scan_unresolved_root(self):
        """A deep scan whose root did not resolve scans nothing"""
        action_node = parseString(
            '<action command="delete" search="deep" skip_open="true" '
            'regex="x" path="$$nope$$"/>').childNodes[0]
        action = Delete(action_node)
        self.assertEqual([], action.paths)
        self.assertEqual([], list(action.get_deep_scan()))

    def test_deep_scan_without_path(self):
        """A deep scan without a path keeps its empty root, the home folder"""
        action_node = parseString(
            '<action command="delete" search="deep" regex="x"/>').childNodes[0]
        action = Delete(action_node)
        roots = [root for (root, _search) in action.get_deep_scan()]
        self.assertEqual([''], roots)

    def test_has_empty_var(self):
        """has_empty_var() reads variables the way expandvars() does"""
        cases = (
            # ntpath: quoted spans, %% and $$ are literal
            (True, r'C:\base\%%<S>%<E>%\cache', True),
            (True, r"C:\base\'%<E>%'\cache", False),
            (True, r'%<S>%%<E>%\x', True),
            (True, r'%%<E>%%\x', False),
            (True, r'$$<E>\x', False),
            (True, r'${<E>}\x', True),
            (True, r'$<E>-x\x', False),
            (True, r'C:\x\%<E>%\y', True),
            (True, r'%<S>%\x', False),
            # posixpath: no %var%, and a name stops at -
            (False, '$<E>/foo', True),
            (False, '${<E>}/foo', True),
            (False, '/opt/$<E>-x', True),
            (False, '$$<E>', True),
            (False, '%<E>%/foo', False),
            (False, '$<S>/foo', False),
        )
        with common.set_temporary_env('BLEACHBIT_TEST_EMPTY', ''), \
                common.set_temporary_env('BLEACHBIT_TEST_SET', 'x'):
            for nt, path, expected in cases:
                path = path.replace('<E>', 'BLEACHBIT_TEST_EMPTY').replace(
                    '<S>', 'BLEACHBIT_TEST_SET')
                with self.subTest(nt=nt, path=path):
                    self.assertEqual(expected, has_empty_var(path, nt=nt))

    def test_has_empty_var_same_as_expandvars(self):
        """has_empty_var() agrees with expandvars() of the running Python"""
        paths = ('$<E>/x', '${<E>}/x', '%<E>%/x', '$<E>-x', '$$<E>/x',
                 '%%<E>%%/x', "'$<E>'/x", '${<E>/x', '%<E>/x',
                 # Python point releases differ on these
                 '/tmp/${a/$<E>/x', '/tmp/${a/$<E>/${<E>}/x')
        for nt, expandvars in ((True, ntpath.expandvars),
                               (False, posixpath.expandvars)):
            for name, path in itertools.product(
                    ('BLEACHBIT_TEST_EMPTY', '$'), paths):
                path = path.replace('<E>', name)
                with self.subTest(nt=nt, path=path):
                    with common.set_temporary_env(name, ''):
                        empty = expandvars(path)
                        result = has_empty_var(path, nt=nt)
                    with common.set_temporary_env(name, 'x'):
                        self.assertEqual(expandvars(path) != empty, result)

    def test_has_empty_home_same_as_expanduser(self):
        """has_empty_home() agrees with expanduser() of the running Python"""
        for nt, name, expanduser in (
                (True, 'USERPROFILE', ntpath.expanduser),
                (False, 'HOME', posixpath.expanduser)):
            for path in ('~', '~/x', '/a/~/x', '$HOME/x', 'x', ''):
                with self.subTest(nt=nt, path=path):
                    with common.set_temporary_env(name, ''):
                        empty = expanduser(path)
                        result = has_empty_home(path, nt=nt)
                    with common.set_temporary_env(name, '/home/x'):
                        self.assertEqual(expanduser(path) != empty, result)
        with common.set_temporary_env('HOME', ''):
            self.assertFalse(has_empty_home('~root/x', nt=False))
        with common.set_temporary_env('USERPROFILE', None), \
                common.set_temporary_env('HOMEPATH', ''):
            self.assertTrue(has_empty_home('~\\x', nt=True))

    def test_empty_home_paths(self):
        """Paths below an empty home folder are skipped"""
        home = 'USERPROFILE' if IS_WINDOWS else 'HOME'
        with common.set_temporary_env(home, ''), \
                common.set_temporary_env('BLEACHBIT_TEST_HOME', '~'):
            for path in ('~', '~/*', '~/foo', '$BLEACHBIT_TEST_HOME/foo'):
                with self.subTest(path=path):
                    action = Delete(parseString(
                        '<action command="delete" search="glob" '
                        f'path={quoteattr(path)} />').firstChild)
                    self.assertEqual([], action.paths)

    def test_has_glob(self):
        """Unit test for function has_glob()"""
        tests = ((r'c:\windows\*.log', True),
                 (r'c:\windows\temp.log', False),
                 (r'c:\windows\temp?.log', True),
                 (r'c:\windows\temp[abc].log', True))
        for (test_input, test_expected) in tests:
            test_actual = has_glob(test_input)
            test_msg = f'test input: {test_input}, expected: {test_expected}, actual: {test_actual}'
            self.assertEqual(test_actual, test_expected, test_msg)

    def test_ini(self):
        """Unit test for class Ini"""
        def execute_ini(path, section, parameter):
            effective_parameter = ""
            if parameter is not None:
                effective_parameter = f'parameter="{parameter}"'
            action_str = (
                '<action command="ini" search="file" '
                f'path="{path}" section="{section}" {effective_parameter} />'
            )
            self._test_action_str(action_str)

        ini_helper(self, execute_ini)

    def test_json(self):
        """Unit test for class Json"""
        def execute_json(path, address):
            action_str = (
                '<action command="json" search="file" '
                f'path="{path}" address="{address}" />'
            )
            self._test_action_str(action_str)

        json_helper(self, execute_json)

    def test_process(self):
        """Unit test for process action"""
        tests = [ActionTestCase._TEST_PROCESS_SIMPLE,
                 '<action command="process" cmd={cmd} wait="{wait}" />',
                 ]

        if IS_WINDOWS:
            cmds = [
                'ping /?',
                '%windir%\\System32\\ping.exe /?',
                '"%windir%\\System32\\ping.exe" /?',
            ]
        else:
            ls_flag = '-l'
            cmds = ['ls', f'ls {ls_flag}', f'/bin/ls {ls_flag}', '/bin/ls']
        for cmd in cmds:
            cmd_qa = quoteattr(cmd)
            for wait in ('true', 't', 'false', 'f', 'no', 'n'):
                for test in tests:
                    self._test_action_str(test.format(cmd=cmd_qa, wait=wait))

    def test_process_with_space(self):
        """Test process action with space in command"""
        # This is a regression test for a bug where spaces in commands were not handled correctly
        delete_me = self.write_file('delete me.txt')
        if IS_WINDOWS:
            cmd = f'cmd /c del "{delete_me}"'
        else:
            delete_me_escaped = delete_me.replace(" ", "\\ ")
            cmd = f'rm {delete_me_escaped}'
        cmd_qa = quoteattr(cmd)
        action_str = f'<action command="process" cmd={cmd_qa} wait="true" />'
        self._test_action_str(action_str)
        self.assertNotExists(delete_me)

    def test_process_space(self):
        """Unit test for process action with space in path

        https://github.com/bleachbit/bleachbit/pull/871
        """
        fn = os.path.join(self.tempdir, 'file with space.txt')
        common.touch_file(fn)
        if IS_WINDOWS:
            cmd = f'cmd /c del &quot;{fn}&quot;'
        else:
            fn_for_cmd = fn.replace(" ", "\\ ")
            cmd = f'rm {fn_for_cmd}'
        action_str = f'<action command="process" wait="true" cmd="{cmd}" />'
        self._test_action_str(action_str)
        self.assertNotExists(fn)

    def test_process_unbalanced_quote(self):
        """A command line that cannot be split raises RuntimeError"""
        action_node = parseString(
            '<action command="process" cmd="foo &quot;bar" />').childNodes[0]
        cmd = next(Process(action_node).get_commands())
        with mock.patch('bleachbit.Action.General.run_external') as mock_run:
            with self.assertRaises(RuntimeError) as context:
                cmd.func()
        mock_run.assert_not_called()
        self.assertIn('No closing quotation', str(context.exception))

    def test_process_unicode_stderr(self):
        """
        Test what happens when we have return code != 0 and unicode string in stderr.

        In other words we test the case when we have an error and a non-ascii language setting.
        """
        with mock.patch('bleachbit.Action.General.run_external', return_value=(11, '', 'Уникод, който чупи кода!')):
            # If exception occurs in logger `handleError` is called.
            with mock.patch.object(logging.Handler, 'handleError') as MockHandleError:
                try:
                    # When GtkLoggerHandler is used the exceptions are raised directly
                    # and handleError is not called
                    self._test_action_str(
                        ActionTestCase._TEST_PROCESS_SIMPLE.format(cmd=quoteattr(ActionTestCase._TEST_PROCESS_CMD)))
                except UnicodeDecodeError:
                    self.fail(
                        "test_process_unicode_stderr() raised UnicodeDecodeError unexpectedly!")
                else:
                    MockHandleError.assert_not_called()

    def test_process_terminate(self):
        """Unit test for process.terminate action"""
        with mock.patch('bleachbit.Process.terminate_process', return_value=[1234]) as mock_term:
            self._test_action_str(
                '<action command="process.terminate" name="explorer.exe" />')
            mock_term.assert_called_once_with('explorer.exe', True)

        with mock.patch('bleachbit.Process.terminate_process', return_value=[]) as mock_term:
            self._test_action_str(
                '<action command="process.terminate" name="explorer.exe" same_user="false" />')
            mock_term.assert_called_once_with('explorer.exe', False)

        for bad_action in (
            '<action command="process.terminate" />',
            '<action command="process.terminate" name="" />',
            '<action command="process.terminate" name="explorer.exe" same_user="1" />',
        ):
            with self.subTest(bad_action=bad_action), \
                    self.assertRaises(RuntimeError):
                _action_str_to_results(bad_action)

    def test_regex(self):
        """Unit test for regex option"""
        # abspath() adds the drive that Windows needs
        pattern = os.path.abspath('/tmp/foo*')
        with mock.patch('glob.iglob', lambda x: ['/tmp/foo1', '/tmp/foo2', '/tmp/bar1']), \
                mock.patch('bleachbit.FileUtilities.getsize', lambda x: 1):
            # should match three files using no regexes
            action_str = f'<action command="delete" search="glob" path="{pattern}" />'
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 3)

            # should match second file using positive regex
            action_str = f'<action command="delete" search="glob" path="{pattern}" regex="^foo2$"/>'
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['path'], '/tmp/foo2')

            # On case-insensitive filesystems (Windows, macOS) the regex
            # should match case-insensitively.
            action_str = f'<action command="delete" search="glob" path="{pattern}" regex="^FOO2$"/>'
            results = _action_str_to_results(action_str)
            if FS_CASE_SENSITIVE:
                self.assertEqual(len(results), 0)
            else:
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]['path'], '/tmp/foo2')

            # should match second file using negative regex
            action_str = (
                '<action command="delete" search="glob" '
                f'path="{pattern}" nregex="^(foo1|bar1)$"/>'
            )
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['path'], '/tmp/foo2')

            # should match second file using both regexes
            action_str = (
                '<action command="delete" search="glob" '
                f'path="{pattern}" regex="^f" nregex="1$"/>'
            )
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['path'], '/tmp/foo2')

            # should match nothing using positive regex
            action_str = (
                '<action command="delete" search="glob" '
                f'path="{pattern}" regex="^bar$"/>'
            )
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 0)

            # should match nothing using negative regex
            action_str = (
                '<action command="delete" search="glob" '
                f'path="{pattern}" nregex="."/>'
            )
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 0)

            # should give an error
            action_str = (
                '<action command="delete" search="invalid" '
                f'path="{pattern}" regex="^bar$"/>'
            )
            self.assertRaises(
                RuntimeError, lambda: _action_str_to_results(action_str))

    def test_search_glob(self):
        """Unit test for search=glob"""

        fname = 'abcdefg'
        pathname = self.write_file(fname)
        tests = (pathname,
                 os.path.join(self.tempdir, 'abc*'),
                 os.path.join(self.tempdir, '*efg'),
                 os.path.join(self.tempdir, 'a*c*e*g'),
                 os.path.join(self.tempdir, 'a?cdefg'),
                 os.path.join(self.tempdir, 'a?????g'),
                 os.path.join(self.tempdir, '[a-z]b?d*'))
        for test in tests:
            with self.subTest(test=test):
                pathname = self.write_file(fname)
                self.assertExists(pathname)
                action_str = (
                    '<action command="delete" search="glob" '
                    f'path="{test}" />'
                )
                self._test_action_str(action_str)
                self.assertNotExists(pathname)

    def test_wholeregex(self):
        """Unit test for wholeregex filter"""
        # abspath() adds the drive that Windows needs
        pattern = os.path.abspath('/tmp/foo*')
        with mock.patch('glob.iglob', lambda x: ['/tmp/foo1', '/tmp/foo2', '/tmp/bar1']), \
                mock.patch('bleachbit.FileUtilities.getsize', lambda x: 1):
            # should match three files using no regexes
            action_str = (
                '<action command="delete" search="glob" '
                f'path="{pattern}" />'
            )
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 3)

            # should match two files using wholeregex
            action_str = (
                '<action command="delete" search="glob" '
                f'path="{pattern}" wholeregex="^/tmp/foo.*$"/>'
            )
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0]['path'], '/tmp/foo1')

            # should match third file using nwholeregex
            action_str = (
                '<action command="delete" search="glob" '
                f'path="{pattern}" nwholeregex="^/tmp/foo.*$"/>'
            )
            results = _action_str_to_results(action_str)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['path'], '/tmp/bar1')

    def test_type(self):
        """Unit test for type attribute"""
        dirname = self.mkdtemp(prefix='bleachbit-action-type')
        filename = os.path.join(dirname, 'file')

        # this should not delete anything
        common.touch_file(filename)
        action_str = f'<action command="delete" search="file" type="d" path="{filename}" />'
        self._test_action_str(action_str)
        self.assertExists(filename)

        # should delete file
        action_str = f'<action command="delete" search="file" type="f" path="{filename}" />'
        self._test_action_str(action_str)
        self.assertNotExists(filename)

        # should delete file
        common.touch_file(filename)
        action_str = f'<action command="delete" search="file" path="{filename}" />'
        self._test_action_str(action_str)
        self.assertNotExists(filename)

        # should not delete anything
        action_str = f'<action command="delete" search="file" type="f" path="{dirname}" />'
        self._test_action_str(action_str)
        self.assertExists(dirname)

        # should delete directory
        action_str = f'<action command="delete" search="file" type="d" path="{dirname}" />'
        self._test_action_str(action_str)
        self.assertNotExists(dirname)

    def test_type_invalid(self):
        """An unknown type must not silently disable the filter"""
        for object_type in ('', 'file', 'F'):
            action_str = f'<action command="delete" search="file" type="{object_type}" path="{self.tempdir}" />'
            with self.subTest(object_type=object_type), \
                    self.assertRaises(RuntimeError):
                _action_str_to_results(action_str)

    def test_skip_open_non_deep_invalid(self):
        """skip_open is rejected when search is not deep"""
        action_str = f'<action command="delete" search="file" skip_open="true" path="{self.tempdir}" />'
        with self.assertRaises(RuntimeError):
            _action_str_to_results(action_str)

    def test_walk_all_top(self):
        """Unit test for walk.all and walk.top"""

        variants = ('all', 'top')
        for variant in variants:
            dirname = self.mkdtemp(prefix=f'bleachbit-walk-{variant}')

            # this sub-directory should be deleted
            subdir = os.path.join(dirname, 'sub')
            os.mkdir(subdir)
            self.assertExists(subdir)

            # this file should be deleted too
            filename = os.path.join(subdir, 'file')
            common.touch_file(filename)

            action_str = f'<action command="delete" search="walk.{variant}" path="{dirname}" />'
            self._test_action_str(action_str)
            self.assertNotExists(subdir)
            if variant == 'all':
                self.assertExists(dirname)
                close_delete_parent_lock()
                os.rmdir(dirname)
            elif variant == 'top':
                self.assertNotExists(dirname)

            # If the path does not exist, it should be silently ignored.
            # The top directory no long exists, so just replay it.
            self._test_action_str(action_str, False)

    def test_walk_files(self):
        """Unit test for walk.files"""
        path = r'$WINDIR\system32' if IS_WINDOWS else '/var'

        action_str = f'<action command="delete" search="walk.files" path="{path}" />'
        results = 0
        for cmd in _action_str_to_commands(action_str):
            # No result for a file that vanished since the walk
            for result in cmd.execute(False):
                common.validate_result(self, result)
                path = result['path']
                self.assertFalse(
                    os.path.isdir(path), f'{path} is a directory')
                results += 1
        self.assertGreater(results, 0)

    @common.skipIfWindows
    def test_walk_protected_root(self):
        """A walk search does not walk a protected root such as /run"""
        root = self.mkdtemp(prefix='bleachbit-walk-protected')
        inner = self.write_file(os.path.join(root, 'file'))
        with mock.patch('bleachbit.FileUtilities._is_system_critical_posix',
                        side_effect=lambda path: path == root):
            for search in ('walk.all', 'walk.files', 'walk.top'):
                action_str = (f'<action command="delete" search="{search}" '
                              f'path="{root}" />')
                cmds = list(_action_str_to_commands(action_str))
                expected = [root] if search == 'walk.top' else []
                self.assertEqual([cmd.path for cmd in cmds], expected, search)
                for cmd in cmds:
                    list(cmd.execute(True))
        self.assertExists(inner)

    @common.also_with_sudo
    def test_walk_top_for_delete(self):
        """walk.* actions hand a pinned directory to Command.Delete as top"""
        dirname = self.mkdtemp(prefix='bleachbit-walk-top')
        subdir = os.path.join(dirname, 'sub')
        os.mkdir(subdir)
        filename = os.path.join(subdir, 'file')
        common.touch_file(filename)
        root = IS_POSIX and os.geteuid() == 0
        # As root, pin the parent so the walked directory is checked too.
        walk_top = os.path.dirname(dirname) if root else dirname
        for search in ('walk.all', 'walk.files', 'walk.top'):
            with self.subTest(search=search):
                action_str = f'<action command="delete" search="{search}" path="{dirname}" />'
                tops = {cmd.path: cmd.top
                        for cmd in _action_str_to_commands(action_str)}
                self.assertEqual(tops[filename], walk_top)
                self.assertIsNotNone(tops[filename].ident)
                if search == 'walk.all':
                    self.assertEqual(tops[subdir], walk_top)
                if search == 'walk.top':
                    self.assertIsNone(tops[dirname])
                else:
                    self.assertNotIn(dirname, tops)
        # A single file or a glob match is not found by walking a directory;
        # on Windows the parent lock judges it from the named directory, but
        # only where the lock is taken (test_glob_pinned_only_under_the_lock).
        # On POSIX, root also pins the parent directory.
        if IS_WINDOWS:
            # pylint: disable-next=import-outside-toplevel
            from bleachbit import Windows
            # pylint: disable-next=protected-access
            locked = Windows._delete_parent_lock_needed(filename)
        else:
            locked = root
        for search, path in (('file', filename),
                             ('glob', os.path.join(subdir, 'f*'))):
            with self.subTest(search=search):
                action_str = f'<action command="delete" search="{search}" path="{path}" />'
                tops = {cmd.path: cmd.top
                        for cmd in _action_str_to_commands(action_str)}
                self.assertEqual(tops, {filename: subdir if locked
                                        else None})
                if locked:
                    self.assertIsNotNone(tops[filename].ident)

    @common.skipIfWindows
    def test_root_direct_child_search_retains_pin(self):
        """Root's file and glob matches keep the pin for the command."""
        dirname = self.mkdtemp()
        filename = self.write_file(os.path.join(dirname, 'cache.log'))
        for command in ('delete', 'truncate'):
            for search, path in (('file', filename),
                                 ('glob', os.path.join(dirname, '*.log'))):
                with self.subTest(command=command, search=search), \
                        mock.patch('os.geteuid', return_value=0):
                    action = (f'<action command="{command}" search="{search}" '
                              f'path={quoteattr(path)} />')
                    cmd, = _action_str_to_commands(action)
                    self.assertEqual(cmd.path, filename)
                    self.assertEqual(cmd.top, dirname)
                    self.assertIsNotNone(cmd.top.ident)

    @common.skipUnlessWindows
    def test_glob_pins_directory_once(self):
        """A glob pins its directory once for all its matches"""
        dirname = self.mkdtemp(prefix='bleachbit-glob-pin')
        for i in range(3):
            common.touch_file(os.path.join(dirname, f'file{i}'))
        action_str = ('<action command="delete" search="glob" '
                      f'path={quoteattr(os.path.join(dirname, "file*"))} />')
        lock = mock.patch('bleachbit.Windows._delete_parent_lock_needed',
                          return_value=True)
        trusted = mock.patch('bleachbit.Windows.untrusted_chain',
                             return_value=False)
        with lock, trusted, mock.patch('bleachbit.FileUtilities.pin_top',
                                       wraps=FileUtilities.pin_top) as mock_pin:
            cmds = list(_action_str_to_commands(action_str))
        self.assertEqual(mock_pin.call_count, 1)
        self.assertEqual(len(cmds), 3)
        self.assertEqual(len({id(cmd.top) for cmd in cmds}), 1)
        self.assertIsNotNone(cmds[0].top.ident)
        # A directory that could not be pinned is tried again
        with lock, trusted, mock.patch('bleachbit.FileUtilities.pin_top',
                                       return_value=None) as mock_pin:
            cmds = list(_action_str_to_commands(action_str))
        self.assertEqual(mock_pin.call_count, 3)
        self.assertEqual([cmd.top for cmd in cmds], [None] * 3)

    @common.skipUnlessWindows
    def test_glob_pinned_only_under_the_lock(self):
        """A glob match is pinned only where the parent lock is taken"""
        dirname = self.mkdtemp(prefix='bleachbit-glob-lock')
        filename = self.write_file(os.path.join(dirname, 'file.log'))
        action_str = (f'<action command="delete" search="glob"'
                      f' path="{os.path.join(dirname, "*.log")}" />')
        for needed in (False, True):
            with self.subTest(needed=needed), mock.patch(
                    'bleachbit.Windows._delete_parent_lock_needed',
                    return_value=needed), mock.patch(
                    'bleachbit.Windows.untrusted_chain', return_value=False):
                cmds = list(_action_str_to_commands(action_str))
            self.assertEqual([cmd.path for cmd in cmds], [filename])
            self.assertEqual(cmds[0].top is not None, needed)

    @common.skipIfWindows
    def test_glob_root_link_at_prefix(self):
        """As root a match directly below a linked prefix is not deleted"""
        base = self.mkdtemp(prefix='bleachbit-glob-prefix')
        target = self.mkdir(os.path.join(base, 'target'))
        victim = self.write_file(os.path.join(target, 'victim.log'))
        os.symlink(target, os.path.join(base, 'link'))
        linked = os.path.join(base, 'link')
        anchor = unittest.mock.patch(
            'bleachbit.FileUtilities.root_owned_anchor', return_value=base)
        for search, path in (('glob', os.path.join(linked, '*.log')),
                             ('file', os.path.join(linked, 'victim.log'))):
            action_str = (f'<action command="delete" search="{search}"'
                          f' path="{path}" />')
            with self.subTest(search=search), \
                    unittest.mock.patch('os.geteuid', return_value=0), anchor:
                self.assertEqual(list(_action_str_to_commands(action_str)), [])
        self.assertExists(victim)
        # Below a real directory the command retains the directory pin.
        action_str = (f'<action command="delete" search="glob"'
                      f' path="{os.path.join(target, "*.log")}" />')
        with unittest.mock.patch('os.geteuid', return_value=0), anchor:
            cmds = list(_action_str_to_commands(action_str))
        self.assertEqual([cmd.path for cmd in cmds], [victim])
        self.assertEqual(cmds[0].top, target)
        self.assertIsNotNone(cmds[0].top.ident)

    @common.also_with_sudo
    def test_walk_top_link_not_walked(self):
        """A walked directory that is a link is skipped when privileged"""
        target = self.mkdtemp(prefix='bleachbit-walk-link-target')
        inside = os.path.join(target, 'file')
        common.touch_file(inside)
        link = os.path.join(self.tempdir, 'walk-link')
        if IS_WINDOWS:
            import _winapi
            _winapi.CreateJunction(target, link)
            unprivileged = mock.patch('bleachbit.FileUtilities.is_privileged',
                                      return_value=False)
        else:
            os.symlink(target, link)
            unprivileged = mock.patch('os.geteuid', return_value=1000)
        for search, suffix in itertools.product(
                ('walk.all', 'walk.files'), ('', os.sep)):
            action_str = (f'<action command="delete" search="{search}"'
                          f' path="{link}{suffix}" />')
            Delete.invalidate_cache()
            with self.subTest(search=search, suffix=suffix), \
                    mock.patch('bleachbit.FileUtilities.is_privileged',
                               return_value=True):
                if IS_WINDOWS:
                    with self.assertLogs('bleachbit.Action', 'WARNING') as cm:
                        self.assertEqual(
                            [], list(_action_str_to_commands(action_str)))
                    self.assertEqual(len(cm.records), 1)
                    message = cm.records[0].getMessage()
                    self.assertIn(f'folder link while running as administrator: {link}',
                                  message)
                    self.assertIn('without administrator privileges', message)
                    self.assertIn(
                        'select the folder the link points to', message)
                else:
                    self.assertEqual(
                        [], list(_action_str_to_commands(action_str)))
            # The user's own link is walked, pinned at its target
            Delete.invalidate_cache()
            with self.subTest(search=search, suffix=suffix, user=True), unprivileged:
                cmds = list(_action_str_to_commands(action_str))
                self.assertEqual([cmd.path for cmd in cmds],
                                 [os.path.join(link, 'file')])
                self.assertEqual(cmds[0].top.ident,
                                 FileUtilities.pin_top(target).ident)
        # walk.top still removes the link itself
        action_str = (f'<action command="delete" search="walk.top"'
                      f' path="{link}" />')
        with mock.patch('bleachbit.FileUtilities.is_privileged',
                        return_value=True):
            self.assertEqual(
                [cmd.path for cmd in _action_str_to_commands(action_str)],
                [link])
        self.assertExists(inside)

    @common.skipUnlessWindows
    def test_walk_failed_pin_does_not_warn_about_link(self):
        """A failed pin alone is not evidence of a directory link"""
        path = self.write_file('not-a-directory')
        inaccessible = self.mkdtemp(prefix='walk-inaccessible')
        action_str = (f'<action command="delete" search="walk.files"'
                      f' path={quoteattr(path)} />')
        with mock.patch('bleachbit.FileUtilities.is_privileged', return_value=True), \
                self.assertNoLogs('bleachbit.Action', 'WARNING'):
            self.assertEqual(list(_action_str_to_commands(action_str)), [])
            with mock.patch('bleachbit.Windows._final_path_by_handle',
                            side_effect=PermissionError):
                action_str = (f'<action command="delete" search="walk.files"'
                              f' path={quoteattr(inaccessible)} />')
                self.assertEqual(list(_action_str_to_commands(action_str)), [])

    @common.skipIfWindows
    def test_walk_trailing_sep_root(self):
        """As root a walk path with a trailing separator is still walked"""
        dirname = self.mkdtemp(prefix='bleachbit-walk-sep')
        filename = self.write_file(os.path.join(dirname, 'file'))
        for suffix in ('', os.sep):
            action_str = (f'<action command="delete" search="walk.all"'
                          f' path="{dirname}{suffix}" />')
            with self.subTest(suffix=suffix), \
                    mock.patch('os.geteuid', return_value=0):
                cmds = list(_action_str_to_commands(action_str))
            self.assertEqual([cmd.path for cmd in cmds], [filename])
            self.assertEqual(cmds[0].top, os.path.dirname(dirname))

    @common.skipIfWindows
    def test_sandbox_links(self):
        """A link at a sandbox root is skipped, one inside it is resolved"""
        home = self.mkdtemp(prefix='bleachbit-sandbox-links')
        apps = os.path.join(home, 'snap')
        outside = self.mkdir(os.path.join(home, 'outside'))
        secret = self.write_file(os.path.join(outside, 'secret.log'))
        moved = self.mkdir(os.path.join(home, 'moved'))
        self.write_file(os.path.join(
            self.mkdir(os.path.join(moved, 'cache')), 'a.log'))
        os.makedirs(apps)
        os.symlink(moved, os.path.join(apps, 'linked'))
        app = self.mkdir(os.path.join(apps, 'app'))
        rev = self.mkdir(os.path.join(app, '238', 'cache'))
        inside = self.write_file(os.path.join(rev, 'b.log'))
        os.symlink('238', os.path.join(app, 'current'))
        os.symlink(outside, os.path.join(app, 'escape'))
        dots = self.mkdir(os.path.join(app, '..dots'))
        dotted = self.write_file(os.path.join(dots, 'c.log'))
        with mock.patch('os.path.expanduser',
                        side_effect=lambda p: p.replace('~', home, 1)):
            found = {}
            for search, tail in (('glob', 'linked/cache/*.log'),
                                 ('walk.all', 'linked/cache/'),
                                 ('glob', 'app/escape/*.log'),
                                 ('walk.files', 'app/escape/'),
                                 ('glob', 'app/current/cache/*.log'),
                                 ('walk.files', 'app/current/cache/'),
                                 ('glob', 'app/.*/c.log')):
                action_str = (f'<action command="delete" search="{search}"'
                              f' path="{apps}/{tail}"/>')
                found[search, tail] = [
                    (cmd.path, cmd.top)
                    for cmd in _action_str_to_commands(action_str)]
        self.assertEqual(found, {
            ('glob', 'linked/cache/*.log'): [],
            ('walk.all', 'linked/cache/'): [],
            ('glob', 'app/escape/*.log'): [],
            ('walk.files', 'app/escape/'): [],
            ('glob', 'app/current/cache/*.log'): [(inside, app)],
            ('walk.files', 'app/current/cache/'): [(inside, app)],
            ('glob', 'app/.*/c.log'): [(dotted, app)],
        })
        self.assertExists(secret)

    @common.skipIfWindows
    @common.also_with_sudo
    def test_sandbox_glob_and_file_pinned(self):
        """glob and file searches in a sandboxed app refuse a planted link"""
        home = self.mkdtemp(prefix='bleachbit-sandbox-home')
        app = os.path.join(home, '.var', 'app', 'org.example.App')
        profile = os.path.join(app, '.mozilla', 'firefox', 'P')
        os.makedirs(profile)
        outside = self.mkdir(os.path.join(home, '.config', 'Code'))
        secret = self.write_file(os.path.join(outside, 'settings.json'))
        os.symlink(outside, os.path.join(profile, 'bookmarkbackups'))
        store = self.mkdir(os.path.join(profile, 'sessionstore'))
        real = self.write_file(os.path.join(store, 'a.json'))
        with mock.patch('os.path.expanduser',
                        side_effect=lambda p: p.replace('~', home, 1)):
            pattern = os.path.join(app, '.mozilla', 'firefox', '*',
                                   'bookmarkbackups', '*.json')
            action_str = (f'<action command="delete" search="glob"'
                          f' path="{pattern}"/>')
            self.assertEqual([], list(_action_str_to_commands(action_str)))
            pattern = os.path.join(app, '.mozilla', 'firefox', '*',
                                   'sessionstore', '*.json')
            action_str = (f'<action command="delete" search="glob"'
                          f' path="{pattern}"/>')
            cmds = list(_action_str_to_commands(action_str))
            self.assertEqual([cmd.path for cmd in cmds], [real])
            self.assertEqual(cmds[0].top, app)
            direct = self.write_file(os.path.join(app, 'direct.log'))
            action_str = (f'<action command="delete" search="file"'
                          f' path="{direct}"/>')
            cmd, = _action_str_to_commands(action_str)
            self.assertEqual(cmd.path, direct)
            self.assertEqual(cmd.top, app)
            self.assertIsNotNone(cmd.top.ident)
            through = os.path.join(profile, 'bookmarkbackups', 'settings.json')
            action_str = (f'<action command="delete" search="file"'
                          f' path="{through}"/>')
            self.assertEqual([], list(_action_str_to_commands(action_str)))
            # Outside the sandbox, only root pins this glob.
            downloads = self.mkdir(os.path.join(home, 'Downloads'))
            plain = self.write_file(os.path.join(downloads, 'a.log'))
            pattern = os.path.join(downloads, '*.log')
            action_str = (f'<action command="delete" search="glob"'
                          f' path="{pattern}"/>')
            cmds = list(_action_str_to_commands(action_str))
            top = downloads if os.geteuid() == 0 else None
            self.assertEqual([(cmd.path, cmd.top) for cmd in cmds],
                             [(plain, top)])
        self.assertExists(secret)

    @common.skipIfWindows
    def test_sandbox_walk_pinned(self):
        """walk.* in a sandboxed app refuses a link at any component"""
        home = self.mkdtemp(prefix='bleachbit-sandbox-walk')
        app = os.path.join(home, '.var', 'app', 'org.example.App')
        outside = self.mkdir(os.path.join(home, '.config', 'victim', 'sub'))
        secret = self.write_file(os.path.join(outside, 'secret'))
        os.makedirs(os.path.join(app, 'cache', 'real'))
        real = self.write_file(os.path.join(app, 'cache', 'real', 'x'))
        # A link at an intermediate component and at the walked leaf
        os.symlink(outside, os.path.join(app, 'config'))
        os.symlink(outside, os.path.join(app, 'leaf'))
        with mock.patch('os.path.expanduser',
                        side_effect=lambda p: p.replace('~', home, 1)):
            for search, tail in itertools.product(
                    ('walk.all', 'walk.files'),
                    ('config/sub', 'config/sub/', 'leaf', 'leaf/')):
                with self.subTest(search=search, tail=tail):
                    action_str = (f'<action command="delete" search="{search}"'
                                  f' path="{app}/{tail}"/>')
                    self.assertEqual(
                        [], list(_action_str_to_commands(action_str)))
            action_str = (f'<action command="delete" search="walk.all"'
                          f' path="{app}/cache/"/>')
            cmds = list(_action_str_to_commands(action_str))
        self.assertEqual([cmd.path for cmd in cmds],
                         [real, os.path.join(app, 'cache', 'real')])
        self.assertEqual({cmd.top for cmd in cmds}, {app})
        for cmd in cmds:
            list(cmd.execute(True))
        self.assertNotExists(real)
        self.assertExists(secret)

    def test_walk_files_cache_survives_early_abandon(self):
        """An abandoned walk.files generator must not poison the cache"""
        dirname = self.mkdtemp(prefix='bleachbit-walk-cache')
        filenames = [os.path.join(dirname, f'file{i}') for i in range(3)]
        for filename in filenames:
            common.touch_file(filename)

        action_str = f'<action command="delete" search="walk.files" path="{dirname}" />'

        # Abandon after the first result, like Cleaner.auto_hide() does
        commands = _action_str_to_commands(action_str)
        next(commands)
        del commands

        # A fresh walk of the same path must still see every file
        results = [next(cmd.execute(False))['path']
                   for cmd in _action_str_to_commands(action_str)]
        self.assertEqual(sorted(results), sorted(filenames))

    def test_walk_files_cache_hit_keeps_other_paths(self):
        """A walk.files cache hit on one path still walks the others"""
        dirs = [self.mkdtemp(prefix=f'bleachbit-walk-cache{i}')
                for i in range(2)]
        filenames = [os.path.join(dirname, 'file') for dirname in dirs]
        for filename in filenames:
            common.touch_file(filename)
        multi = Delete(parseString(
            '<action command="delete" search="walk.files" path="$$d$$" />'
        ).childNodes[0], {'d': dirs})
        self.assertEqual(len(multi.paths), 2)

        # Leave the first path of multi in the cache
        list(_action_str_to_commands(
            '<action command="delete" search="walk.files" '
            f'path={quoteattr(multi.paths[0])} />'))
        results = [cmd.path for cmd in multi.get_commands()]
        self.assertEqual(sorted(results), sorted(filenames))

    def test_package_manager_missing(self):
        """Unit test for when package manager is not installed"""
        with mock.patch('bleachbit.Language.setup_translation', return_value=None), \
                mock.patch('bleachbit.FileUtilities.exe_exists', return_value=False), \
                mock.patch('bleachbit.Unix.exe_exists', return_value=False):
            # APT is excluded because it includes walk.all.
            for cleaner_name in ['snap', 'pacman', 'yum', 'dnf']:
                # Reset run_external mock for each test.
                with self.subTest(cleaner_name=cleaner_name), mock.patch('bleachbit.General.run_external') as mock_run_external:
                    cleaner = CleanerML(
                        f'cleaners/{cleaner_name}.xml').get_cleaner()
                    # Cleaner remains usable because the action is registered, but it should auto-hide.
                    self.assertEqual(IS_LINUX, cleaner.is_usable())
                    self.assertTrue(cleaner.auto_hide())
                    mock_run_external.assert_not_called()

    @common.skipUnlessMac
    def test_chrome_orphaned_framework_versions(self):
        """The action deletes old files before their folder and keeps Current."""
        versions_dir = os.path.join(
            self.mkdtemp(), 'Chrome.app', 'Contents', 'Frameworks',
            'Chrome Framework.framework', 'Versions')
        orphan_dir = os.path.join(versions_dir, 'old')
        active_dir = os.path.join(versions_dir, 'active')
        os.makedirs(orphan_dir)
        os.mkdir(active_dir)
        orphan_file = os.path.join(orphan_dir, 'file.txt')
        active_file = os.path.join(active_dir, 'file.txt')
        self.write_file(orphan_file, b'old')
        self.write_file(active_file, b'active')
        current = os.path.join(versions_dir, 'Current')
        os.symlink('active', current)

        action_xml = (
            f'<action command="macos.orphaned_framework_versions" '
            f'search="file" path={quoteattr(versions_dir)}/>')
        action_node = parseString(action_xml).childNodes[0]
        action = ChromeOrphanedFrameworkVersions(action_node)

        commands = list(action.get_commands())
        self.assertEqual([c.path for c in commands], [orphan_file, orphan_dir])
        self.assertTrue(all(isinstance(c, Command.Delete) for c in commands))
        self.assertIsNotNone(commands[0].top.ident)
        self.assertIs(commands[0].top, commands[1].top)
        for cmd in commands:
            self.assertEqual(list(cmd.execute(True))[0]['n_deleted'], 1)
        self.assertFalse(os.path.lexists(orphan_dir))
        self.assertTrue(os.path.isfile(active_file))
        self.assertEqual(os.readlink(current), 'active')


def main():
    """Main function"""
    if 1 < len(sys.argv) and 'benchmark' == sys.argv[1]:
        for this_filter in ['none', 'regex']:
            rates = []
            iterations = 1
            if 3 == len(sys.argv):
                iterations = int(sys.argv[2])
            for _x in range(0, iterations):
                rate = benchmark_filter(this_filter)
                rates.append(rate)
            # combine all the rates for easy copy and paste into R for analysis
            print(
                f'rates for filter {this_filter}={",".join([str(rate) for rate in rates])}')
        sys.exit()
    unittest.main()


if __name__ == '__main__':
    main()
