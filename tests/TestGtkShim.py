# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test case for module GtkShim
"""

import ctypes
import os
import subprocess
import sys
import unittest
from types import ModuleType
from unittest import mock

from tests.common import pytest

from tests import common
from bleachbit import IS_BSD, IS_LINUX, IS_WINDOWS
from bleachbit.General import get_executable
from bleachbit.GtkShim import (
    _build_error_html,
    _fix_arg,
    _patched_argv,
    _show_windows_error_dialog,
    path_has_lib_or_bin,
)


class PathHasLibOrBinTestCase(unittest.TestCase):
    """Test path_has_lib_or_bin() detection logic."""

    def test_path_has_lib_or_bin(self):
        """Test path_has_lib_or_bin() with various paths."""
        tests = [
            # (path, expected_result)
            # Standalone 'bin' directory triggers detection
            (r'C:\bin', 'bin'),
            (r'C:\bin\xlib', 'bin'),
            (r'C:\libx\bin', 'bin'),
            (r'C:\bin\bin', 'bin'),
            (r'C:\Users\username\Downloads\bin\BleachBit-Portable', 'bin'),
            # Standalone 'lib' directory triggers detection
            (r'C:\lib', 'lib'),
            (r'C:\lib\xbin', 'lib'),
            (r'C:\binx\lib', 'lib'),
            (r'C:\lib\lib', 'lib'),
            (r'C:\Users\username\Downloads\lib\BleachBit-Portable', 'lib'),
            (r'C:\ProgramData\chocolatey\lib\bleachbit.portable\BleachBit-Portable', 'lib'),
            # Detection is case-insensitive
            (r'C:\Users\BIN\app', 'bin'),
            (r'C:\Users\Lib\app', 'lib'),
            # 'binx' is not 'bin'
            (r'C:\Users\username\Downloads\binx\BleachBit-Portable', None),
            # 'xbin' is not 'bin'
            (r'C:\Users\username\Downloads\xbin\BleachBit-Portable', None),
            # 'libfoo' is not 'lib'
            (r'C:\ProgramData\libfoo\app', None),
            # Normal portable path without lib or bin
            (r'C:\Users\username\Downloads\BleachBit-5.0.0-portable\BleachBit-Portable', None),
            # Empty path returns None
            ('', None),
            # 'lib' or 'bin' embedded in longer names should not match
            (r'C:\calibre\library\app', None),
            (r'C:\cabinet\app', None),
        ]
        case_functions = (
            lambda x: x.lower(),
            lambda x: x.upper(),
            lambda x: x.title(),
            lambda x: x.title().swapcase(),
        )
        for path, expected in tests:
            with self.subTest(path=path, expected=expected):
                joined = os.path.join(path, 'bleachbit.exe')
                for func in case_functions:
                    self.assertEqual(path_has_lib_or_bin(
                        func(joined)), expected)


class BuildErrorHtmlTestCase(unittest.TestCase):
    """Tests for _build_error_html()."""

    def test_unknown_error_includes_traceback_and_sysinfo(self):
        """Unknown-error HTML must include traceback and system information."""
        html = _build_error_html(
            RuntimeError('something broke'),
            traceback_text='Traceback (most recent call last):...',
        )
        self.assertIn('Error: something broke', html)
        self.assertIn('Traceback (most recent call last):...', html)
        self.assertIn('System information:\n', html)
        self.assertIn('textarea', html)
        self.assertIn('Copy to clipboard', html)
        self.assertIn("function copyBugReport()", html)
        self.assertIn('get-help', html)
        self.assertEqual(html.count('<textarea'), 1)
        self.assertEqual(html.count('<pre>'), 0)

    def test_unknown_error_escapes_html_in_error_message(self):
        """Error message containing HTML special chars must be escaped."""
        html = _build_error_html(
            RuntimeError('<script>alert(1)</script>'),
        )
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)

    def test_html_structure(self):
        """Output must be valid minimal HTML with required elements."""
        html = _build_error_html(
            Exception('test'),
        )
        self.assertIn('<!DOCTYPE html>', html)
        self.assertIn('<html', html)
        self.assertIn('BleachBit cannot start', html)


class ShowWindowsErrorDialogTestCase(unittest.TestCase):
    """Tests for _show_windows_error_dialog() (non-Windows stubs)."""

    @common.skipUnlessWindows
    def test_yes_writes_html_file(self):
        """Selecting Yes must write the HTML file and open the browser."""
        with mock.patch.object(
            ctypes.windll.user32, 'MessageBoxW', return_value=6
        ), mock.patch('bleachbit.Windows.open_unelevated') as mock_open:
            _show_windows_error_dialog('BleachBit', '<html>test</html>')
            mock_open.assert_called_once()
            html_path = mock_open.call_args[0][0]
            self.addCleanup(os.remove, html_path)
            with open(html_path, encoding='utf-8') as f:
                self.assertIn('test', f.read())

    @common.skipUnlessWindows
    def test_no_does_not_write_file(self):
        """Selecting No must not open the browser."""
        with mock.patch.object(
            ctypes.windll.user32, 'MessageBoxW', return_value=7
        ), mock.patch('bleachbit.Windows.open_unelevated') as mock_open:
            _show_windows_error_dialog('BleachBit', '<html/>')
            mock_open.assert_not_called()


@common.skipUnlessWindows
class WindowsStartupErrorTestCase(unittest.TestCase):
    """GTK probes are silent until the launcher requests a GUI."""

    def test_report_once(self):
        """Keep the cause and traceback for both early and deferred failures."""
        import bleachbit.GtkShim as shim

        missing_typelib = mock.Mock()
        missing_typelib.require_version.side_effect = ValueError(
            'missing typelib')
        for gi, reason in ((None, 'PyGObject (gi) module not installed'),
                           (missing_typelib, 'missing typelib'),
                           (mock.Mock(), 'missing DLL')):
            for frozen in ('console_exe', 'windows_exe'):
                with self.subTest(reason=reason, frozen=frozen), \
                        mock.patch.multiple(shim, _gi=None, _gtk_preconditions_met=None,
                                            _gtk_libraries_imported=False,
                                            _gtk_libraries_available=False,
                                            _gtk_import_traceback=None,
                                            _gtk_unavailable_reason=None), \
                        mock.patch.dict(sys.modules, {'gi': gi}), \
                        mock.patch('sys.frozen', frozen, create=True), \
                        mock.patch('ctypes.WinDLL', side_effect=OSError('missing DLL')), \
                        mock.patch.object(shim, '_show_windows_error_dialog') as dialog, \
                        self.assertLogs(shim.logger, level='ERROR') as logs:
                    self.assertFalse(shim.is_gtk_available())
                    dialog.assert_not_called()
                    with self.assertRaises(RuntimeError) as cm:
                        shim.require_gtk()
                    shim.report_gui_startup_error(cm.exception)
                    self.assertEqual(len(logs.records), 1)
                    self.assertIn(reason, logs.output[0])
                    if frozen == 'windows_exe':
                        dialog.assert_called_once()
                        html = dialog.call_args[0][1]
                        self.assertIn(reason, html)
                        self.assertIn('Traceback', html)
                        self.assertIn('System information', html)
                    else:
                        dialog.assert_not_called()


class FixArgTestCase(unittest.TestCase):
    """Tests for _fix_arg()."""

    def test_ascii_unchanged(self):
        """ASCII strings must pass through unchanged."""
        self.assertEqual(_fix_arg('hello'), 'hello')

    @pytest.mark.no_xdist
    def test_surrogate_replaced(self):
        """Unpaired surrogates must be replaced with the replacement character."""
        arg = 'prefix' + chr(0xD800) + 'suffix'
        fixed = _fix_arg(arg)
        self.assertNotIn(chr(0xD800), fixed)
        self.assertIn('\ufffd', fixed)

    def test_valid_unicode_unchanged(self):
        """Valid Unicode characters must pass through unchanged."""
        self.assertEqual(_fix_arg('\u2014em-dash'), '\u2014em-dash')
        self.assertEqual(_fix_arg('\U0001F525'), '\U0001F525')


class PatchedArgvTestCase(unittest.TestCase):
    """Tests for _patched_argv()."""

    def test_transform_applied(self):
        """Transform function must be applied to all argv elements."""
        original = sys.argv[:]
        with _patched_argv(lambda a: a.swapcase()):
            self.assertEqual(sys.argv, [a.swapcase() for a in original])
        self.assertEqual(sys.argv, original)

    def test_restored_on_exception(self):
        """sys.argv must be restored even when exception occurs."""
        original = sys.argv[:]

        def boom():
            with _patched_argv(lambda a: 'x'):
                raise RuntimeError('boom')
        self.assertRaises(RuntimeError, boom)
        self.assertEqual(sys.argv, original)

    def test_restores_reference_identity(self):
        """sys.argv must be restored to the exact same object reference."""
        original = sys.argv
        with _patched_argv(lambda a: a):
            pass
        self.assertIs(sys.argv, original)


class TryImportGtkTestCase(unittest.TestCase):
    """Test GTK import flow with surrogate paths in argv."""

    def test_surrogate_in_argv(self):
        """Must not crash for surrogates in sys.argv."""
        bad_path = os.path.join(
            'c:\\', 'temp', 'surrogate') + chr(0xD800) + 'beta_test0'

        if IS_WINDOWS:
            script = f'''
import ctypes
import sys
from unittest import mock
sys.argv = ['bleachbit.py', {bad_path!r}]
with mock.patch.object(ctypes.windll.user32, 'MessageBoxW', return_value=7):
    from bleachbit.GtkShim import is_gtk_available
    success = is_gtk_available()
print(f"OK success={{success}}")
'''
        else:
            script = f'''
import sys
sys.argv = ['bleachbit.py', {bad_path!r}]
from bleachbit.GtkShim import is_gtk_available
success = is_gtk_available()
print(f"OK success={{success}}")
'''

        result = subprocess.run(
            [get_executable(), '-c', script],
            capture_output=True, text=True,
            timeout=30, check=False,
        )

        self.assertEqual(result.returncode, 0,
                         f'stderr: {result.stderr}')
        self.assertIn('OK success=', result.stdout,
                      'surrogate argv caused GTK import to crash')

    @common.skipIfWindows
    @common.skipIfMac
    def test_no_display_does_not_import_gtk_libraries(self):
        """A failed display precondition must not import gi.repository."""
        script = '''
import sys
import bleachbit.GtkShim as shim
if shim.is_gtk_available():
    sys.exit('is_gtk_available() is true without a display')
if shim.gtk_may_be_available():
    sys.exit('gtk_may_be_available() is true without a display')
from bleachbit.GtkShim import Gtk
if Gtk is not None:
    sys.exit('Gtk is not None without a display')
imported = [n for n in sys.modules if n.startswith('gi.repository')]
if imported:
    sys.exit(f'imported GTK libraries: {imported}')
print('OK')
'''
        env = os.environ.copy()
        env.pop('DISPLAY', None)
        env.pop('WAYLAND_DISPLAY', None)
        env.pop('XDG_RUNTIME_DIR', None)
        result = subprocess.run(
            [get_executable(), '-c', script],
            capture_output=True, text=True, env=env, timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0,
                         f'stderr: {result.stderr}')
        self.assertIn('OK', result.stdout, f'stderr: {result.stderr}')

    def test_import_does_not_import_gi(self):
        """Importing GtkShim leaves gi alone until something asks for it"""
        script = '''
import sys
import bleachbit.GtkShim as shim
if 'gi' in sys.modules:
    sys.exit('importing GtkShim imported gi')
if (shim.gi is None) == ('gi' in sys.modules):
    sys.exit('GtkShim.gi does not match the gi import')
print('OK')
'''
        result = subprocess.run(
            [get_executable(), '-c', script],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0,
                         f'stderr: {result.stderr}')
        self.assertIn('OK', result.stdout, f'stderr: {result.stderr}')


class GtkAvailabilityTestCase(unittest.TestCase):
    """Test actual and preflight GTK availability states."""

    @unittest.skipUnless(IS_LINUX or IS_BSD or IS_WINDOWS,
                         'requires Linux, BSD or Windows')
    def test_session_bus_address_at_gtk_import(self):
        """Windows and root elsewhere must ignore the session bus before GTK initializes."""
        import bleachbit.GtkShim as shim

        def get_library(name):
            if name == 'Gtk':
                # Record the address at the point GTK would initialize.
                return os.environ.get('DBUS_SESSION_BUS_ADDRESS')
            raise AttributeError(name)

        repository = ModuleType('gi.repository')
        repository.__getattr__ = get_library
        for library in ('Gdk', 'Gio', 'GLib', 'GObject'):
            setattr(repository, library, mock.Mock())
        address = 'unix:path=/run/user/1000/bus'
        for euid, inherited, expected in (
            (0, address, 'disabled:'),
            (0, None, 'disabled:'),
            (1000, address, 'disabled:' if IS_WINDOWS else address),
        ):
            with self.subTest(euid=euid, inherited=inherited):
                gtk_modules = {}
                with mock.patch.object(os, 'geteuid', return_value=euid,
                                       create=IS_WINDOWS), \
                        mock.patch.dict(os.environ), \
                        mock.patch.dict(sys.modules, {'gi.repository': repository}), \
                        mock.patch.multiple(shim, _gi=mock.Mock(),
                                            _gtk_preconditions_met=True, _gtk_modules=gtk_modules):
                    if inherited is None:
                        os.environ.pop('DBUS_SESSION_BUS_ADDRESS', None)
                    else:
                        os.environ['DBUS_SESSION_BUS_ADDRESS'] = inherited
                    # pylint: disable-next=protected-access
                    imported = shim._import_gtk_libraries()
                    self.assertEqual(imported, (True, None))
                self.assertEqual(gtk_modules['Gtk'], expected)

    def test_preconditions_checked_once_on_first_question(self):
        """The cheap check runs once, on the first question about GTK"""
        import bleachbit.GtkShim as shim

        with mock.patch.multiple(
            shim,
            _gtk_preconditions_met=None,
            _gtk_libraries_imported=False,
            _gtk_libraries_available=False,
            _gtk_unavailable_reason=None,
        ), mock.patch.object(
            shim, '_check_gtk_available',
            return_value=(False, 'simulated precondition failure'),
        ) as check:
            check.assert_not_called()
            self.assertFalse(shim.gtk_may_be_available())
            self.assertFalse(shim.is_gtk_available())
            self.assertEqual(shim.get_gtk_unavailable_reason(),
                             'simulated precondition failure')
            check.assert_called_once_with()

    def test_failed_precondition_check_is_not_cached(self):
        """A check that raises must raise again on the next question"""
        import bleachbit.GtkShim as shim

        with mock.patch.multiple(
            shim,
            _gtk_preconditions_met=None,
            _gtk_libraries_imported=False,
            _gtk_libraries_available=False,
            _gtk_unavailable_reason=None,
        ), mock.patch.object(
            shim, '_check_gtk_available',
            side_effect=OSError('simulated broken gi'),
        ) as check:
            for question in (shim.gtk_may_be_available,
                             shim.is_gtk_available, shim.require_gtk):
                with self.assertRaisesRegex(OSError, 'simulated broken gi'):
                    question()
            self.assertEqual(check.call_count, 3)

    def test_require_gtk_reports_deferred_import_failure(self):
        """A deferred import failure raises RuntimeError and reports the reason."""
        import bleachbit.GtkShim as shim

        with mock.patch.multiple(
            shim,
            _gtk_preconditions_met=True,
            _gtk_libraries_imported=False,
            _gtk_libraries_available=False,
            _gtk_unavailable_reason=None,
        ), mock.patch.object(
            shim, '_import_gtk_libraries',
            return_value=(False, 'simulated GTK import failure'),
        ):
            self.assertTrue(shim.gtk_may_be_available())
            self.assertFalse(shim.is_gtk_available())
            with self.assertRaisesRegex(
                RuntimeError, 'simulated GTK import failure',
            ):
                shim.require_gtk()

    def test_check_gtk_available_preserves_linker_import_error(self):
        """A non-missing-module ImportError (e.g. GLIBC mismatch) is preserved."""
        import builtins
        import bleachbit.GtkShim as shim

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == 'gi':
                raise ImportError(
                    "/lib/x86_64-linux-gnu/libc.so.6: version `GLIBC_2.43' not found")
            return real_import(name, *args, **kwargs)

        with mock.patch('builtins.__import__', side_effect=fake_import):
            success, reason = shim._check_gtk_available()  # pylint: disable=protected-access
        self.assertFalse(success)
        self.assertIn('Failed to load PyGObject (gi):', reason)
        self.assertIn('GLIBC_2.43', reason)

    def test_check_gtk_available_missing_gi_module(self):
        """ModuleNotFoundError for gi reports that PyGObject is not installed."""
        import builtins
        import bleachbit.GtkShim as shim

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == 'gi':
                raise ModuleNotFoundError("No module named 'gi'", name='gi')
            return real_import(name, *args, **kwargs)

        with mock.patch('builtins.__import__', side_effect=fake_import):
            success, reason = shim._check_gtk_available()  # pylint: disable=protected-access
        self.assertFalse(success)
        self.assertEqual(reason, 'PyGObject (gi) module not installed')


class ShowPosixErrorDialogTestCase(unittest.TestCase):
    """Tests for show_posix_error_dialog()."""

    def _show(self, env, zenity='/usr/bin/zenity', **run_kwargs):
        """Call show_posix_error_dialog() with a fake zenity"""
        from bleachbit.GtkShim import show_posix_error_dialog

        with mock.patch('bleachbit.GtkShim.IS_POSIX', True), \
                mock.patch.dict('os.environ', env, clear=True), \
                mock.patch('bleachbit.General.resolve_exe', return_value=zenity), \
                mock.patch('subprocess.run', **run_kwargs) as mock_run:
            result = show_posix_error_dialog('BleachBit', 'Error <details>')
        return result, mock_run

    @common.skipIfWindows
    def test_shows_dialog(self):
        """Run zenity without a time limit when a display is available"""
        for returncode in (0, 1):
            with self.subTest(returncode=returncode):
                result, mock_run = self._show(
                    {'DISPLAY': ':0'},
                    return_value=mock.Mock(returncode=returncode))
                self.assertTrue(result)
                mock_run.assert_called_once()
                self.assertEqual(
                    mock_run.call_args[0][0],
                    ['/usr/bin/zenity', '--error', '--no-markup',
                     '--title', 'BleachBit', '--text', 'Error <details>'])
                self.assertNotIn('timeout', mock_run.call_args[1])

    @common.skipIfWindows
    def test_appimage_env(self):
        """zenity must not load the libraries bundled in the AppImage"""
        _result, mock_run = self._show(
            {'DISPLAY': ':0', 'APPDIR': '/tmp/.mount_x',
             'LD_LIBRARY_PATH': '/tmp/.mount_x/usr/lib:'},
            return_value=mock.Mock(returncode=0))
        self.assertEqual(mock_run.call_args[1]['env'].get('DISPLAY'), ':0')
        self.assertNotIn('LD_LIBRARY_PATH', mock_run.call_args[1]['env'])

    @common.skipIfWindows
    def test_root_session_bus(self):
        """As root, zenity must not use the session bus of a user"""
        bus = 'unix:path=/run/user/1000/bus'
        for euid, expected in ((0, 'disabled:'), (1000, bus)):
            with self.subTest(euid=euid), \
                    mock.patch('bleachbit.GtkShim.IS_LINUX', True), \
                    mock.patch('os.geteuid', return_value=euid):
                _result, mock_run = self._show(
                    {'DISPLAY': ':0', 'DBUS_SESSION_BUS_ADDRESS': bus},
                    return_value=mock.Mock(returncode=0))
                self.assertEqual(
                    mock_run.call_args[1]['env']['DBUS_SESSION_BUS_ADDRESS'],
                    expected)

    @common.skipIfWindows
    def test_zenity_fails(self):
        """Return False when zenity cannot start"""
        # The dynamic linker exits 127
        result, mock_run = self._show(
            {'DISPLAY': ':0'}, return_value=mock.Mock(returncode=127))
        self.assertFalse(result)
        self.assertEqual(mock_run.call_args[1]['errors'], 'replace')
        result, _mock_run = self._show(
            {'DISPLAY': ':0'}, side_effect=OSError('cannot execute'))
        self.assertFalse(result)

    def test_skips(self):
        """Do not run zenity without a display or when it is not installed"""
        for env, zenity in (({}, '/usr/bin/zenity'),
                            ({'WAYLAND_DISPLAY': 'wayland-0'}, 'zenity')):
            with self.subTest(env=env):
                result, mock_run = self._show(env, zenity)
                self.assertFalse(result)
                mock_run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
