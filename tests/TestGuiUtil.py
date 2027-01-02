# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test cases for GuiUtil module.
"""


import os
import shutil
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import common
from tests.common import pytest

from bleachbit import General, logger
from bleachbit.GtkShim import Gdk, Gtk, is_gtk_available

HAVE_GTK = is_gtk_available()
if HAVE_GTK:
    from bleachbit.GuiUtil import (apply_dark_mode, clear_clipboard, fit_geometry,
                                   flush_gtk_events, get_clipboard_paths,
                                   get_font_size_from_name, notify, rescale_geometry,
                                   threaded)

CLIPBOARD_TIMEOUT_SECONDS = 5
CLIPBOARD_SLEEP_SECONDS = 0.05


# setUp and tearDown use the shared clipboard even for tests with mock data.
@pytest.mark.no_xdist
@unittest.skipUnless(HAVE_GTK, 'requires GTK+ module and a display environment')
class GUIUtilClipboardTestCase(common.BleachbitTestCase):
    """Test case for module GUI Util"""

    def setUp(self):
        """Set up before each test method."""
        super().setUp()
        # The class is skipped unless GTK bound this name.
        # pylint: disable-next=possibly-used-before-assignment
        clear_clipboard()
        self.paths = [
            self.write_file('clipboard-path-1'),
            self.write_file('clipboard-path-2'),
        ]

    def tearDown(self):
        """Clean up after each test method."""
        super().tearDown()
        # Verify that clearing the clipboard works.
        clear_clipboard()
        # pylint: disable-next=possibly-used-before-assignment
        self.assertEqual([], list(get_clipboard_paths()))

    def _wait_for_clipboard_text(self, clipboard, text):
        """Wait for GTK to publish clipboard text."""
        start_time = time.time()
        deadline = start_time + CLIPBOARD_TIMEOUT_SECONDS
        if clipboard.wait_for_text() == text:
            logger.debug(
                'clipboard text available after first wait attempt at %.1fs', time.time() - start_time)
            return True
        while time.time() < deadline:
            # pylint: disable-next=possibly-used-before-assignment
            flush_gtk_events()
            if clipboard.wait_for_text() == text:
                elapsed = time.time() - start_time
                logger.info(
                    "clipboard text became available after %.1fs", elapsed)
                return True
            time.sleep(CLIPBOARD_SLEEP_SECONDS)
        elapsed = time.time() - start_time
        logger.warning(
            "clipboard text was still not available after %.1fs", elapsed)
        return False

    def test_clear_clipboard_wayland(self):
        """Clear what another program copied while this process has no focus"""
        if 'WAYLAND_DISPLAY' not in os.environ or not shutil.which('wl-copy'):
            self.skipTest('requires Wayland and wl-clipboard')

        def paste():
            return subprocess.run(['wl-paste'], capture_output=True,
                                  timeout=10, check=False).stdout

        windows = Gtk.Window.list_toplevels()
        # wl-copy leaves a process that owns the clipboard, so no pipes here
        subprocess.run(['wl-copy', 'secret'], timeout=10, check=True)
        self.assertIn(b'secret', paste())
        clear_clipboard()
        self.assertEqual(b'', paste())
        self.assertEqual(windows, Gtk.Window.list_toplevels())

    @common.skipUnlessLinux
    def test_clear_clipboard_pending_focus_loss(self):
        """Dispatch a pending focus loss before trusting the active window."""
        with mock.patch('bleachbit.GuiUtil._is_wayland', return_value=True), \
                mock.patch('bleachbit.GuiUtil.flush_gtk_events') as flush, \
                mock.patch.object(Gtk.Window, 'present') as present, \
                mock.patch('bleachbit.GuiUtil._has_focus',
                           side_effect=lambda: not flush.called or present.called), \
                mock.patch.object(Gtk.Clipboard, 'get') as clipboard:
            clear_clipboard()

        present.assert_called_once()
        clipboard.return_value.clear.assert_called_once()

    @common.skipUnlessLinux
    def test_clear_clipboard_xwayland(self):
        """Keep the blank selection long enough for Xwayland to relay it."""
        from bleachbit import GuiUtil

        class X11Display:
            get_default_seat = mock.Mock()

        display = X11Display()
        seat = mock.Mock()
        unnamed = mock.Mock()
        unnamed.get_name.return_value = None
        keyboard = mock.Mock()
        keyboard.get_name.return_value = 'xwayland-keyboard:16'
        clipboard = mock.Mock()
        with mock.patch.object(Gdk.Display, 'get_default', return_value=display), \
                mock.patch.object(Gtk.Clipboard, 'get', return_value=clipboard), \
                mock.patch.object(GuiUtil, '_wait_until', clipboard.wait):
            display.get_default_seat.return_value = None
            clear_clipboard()
            clipboard.wait.assert_not_called()
            clipboard.reset_mock()

            display.get_default_seat.return_value = seat
            seat.get_slaves.return_value = [unnamed, keyboard]
            clear_clipboard()

        clipboard.assert_has_calls([
            mock.call.set_text(' ', 1),
            mock.call.wait(mock.ANY, GuiUtil.XWAYLAND_HOLD_SECONDS),
            mock.call.clear()])

    @common.skipUnlessLinux
    def test_clear_clipboard_wayland_focus(self):
        """Open a window only to get focus, and close it even when that fails"""
        windows = Gtk.Window.list_toplevels()
        with mock.patch.object(Gtk.Window, 'present') as present, \
                mock.patch('bleachbit.GuiUtil._is_wayland', return_value=True), \
                mock.patch('bleachbit.GuiUtil.FOCUS_TIMEOUT_SECONDS', 0.1), \
                mock.patch('bleachbit.GuiUtil._has_focus') as has_focus:
            has_focus.side_effect = [False, True]
            clear_clipboard()
            present.assert_not_called()

            has_focus.side_effect = (present.called for _ in range(100))
            clear_clipboard()
            present.assert_called_once()
            self.assertEqual(windows, Gtk.Window.list_toplevels())

            has_focus.side_effect = [False] * 100
            flushed = []
            with mock.patch('bleachbit.GuiUtil.flush_gtk_events',
                            side_effect=lambda: flushed.append(Gtk.Window.list_toplevels())), \
                    self.assertRaisesRegex(RuntimeError, 'keyboard focus'):
                clear_clipboard()
            self.assertEqual(windows, Gtk.Window.list_toplevels())
            # The window stays on the screen until events are processed again
            self.assertEqual(windows, flushed[-1])

    def _copy_paths_to_windows_clipboard(self):
        """Copy test paths using the shell clipboard, like Explorer."""
        pattern = os.path.join(self.tempdir, 'clipboard-path-*')
        # The user profile only slows down startup
        args = ('powershell.exe', '-NoProfile', '-NonInteractive',
                'Set-Clipboard', '-Path', pattern)
        rc, _stdout, stderr = General.run_external(args)
        self.assertEqual(0, rc, stderr)

    def _wait_for_windows_clipboard_paths(self, clipboard, paths):
        """Wait for the production clipboard path to return file paths."""
        expected = sorted(paths)
        start_time = time.time()
        deadline = start_time + CLIPBOARD_TIMEOUT_SECONDS
        while time.time() < deadline:
            flush_gtk_events()
            got = sorted(get_clipboard_paths())
            if got == expected:
                elapsed = time.time() - start_time
                logger.info(
                    "clipboard paths became available after %.1fs", elapsed)
                return
            time.sleep(CLIPBOARD_SLEEP_SECONDS)
        got = sorted(get_clipboard_paths())
        _has_targets, targets = clipboard.wait_for_targets()
        target_names = [target.name() for target in targets] if targets else []
        elapsed = time.time() - start_time
        self.fail(
            'clipboard file paths were still not available after '
            f'{elapsed:.1f}s: expected {expected}, got {got}, '
            f'targets={target_names}')

    def test_get_clipboard_paths_text_plain(self):
        """Get text/plain paths from the real clipboard."""

        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard_text = '\n'.join([f'  {self.paths[0]}  ', self.paths[1], ''])
        clipboard.set_text(clipboard_text, -1)
        if not self._wait_for_clipboard_text(clipboard, clipboard_text):
            self.skipTest('clipboard text is unavailable')

        # Getting should not affect the clipboard state.
        get1 = get_clipboard_paths()
        get2 = get_clipboard_paths()
        self.assertIsInstance(get1, list)
        self.assertIsInstance(get2, list)
        self.assertEqual(get1, get2)
        self.assertEqual(self.paths, get1)

    @common.skipIfWindows
    def test_get_clipboard_paths_uri_list(self):
        """Get text/uri-list paths like those copied from a file manager."""
        uris = [Path(path).as_uri() for path in self.paths]

        class ClipboardContents:
            """Mock clipboard contents for testing"""

            def get_uris(self):
                """Return the URIs"""
                return uris

        class Clipboard:
            """Mock clipboard for testing"""

            def wait_for_contents(self, _target):
                """Return mock clipboard contents"""
                return ClipboardContents()

        targets = [Gdk.Atom.intern('text/uri-list', False)]

        get1 = get_clipboard_paths(Clipboard(), targets)
        get2 = get_clipboard_paths(Clipboard(), targets)
        self.assertIsInstance(get1, list)
        self.assertIsInstance(get2, list)
        self.assertEqual(get1, get2)
        self.assertEqual(self.paths, get1)

    @common.skipIfWindows
    def test_get_clipboard_paths_matches_target_names(self):
        """Match targets by name because Gdk.Atom objects may not compare equal"""
        uris = [Path(path).as_uri() for path in self.paths]
        text = '\n'.join(self.paths)

        class Target:
            """Stand-in for a Gdk.Atom that only exposes its name"""

            def __init__(self, name):
                self._name = name

            def name(self):
                """Return the target name"""
                return self._name

        class ClipboardContents:
            """Mock clipboard contents for testing"""

            def get_uris(self):
                """Return the URIs"""
                return uris

        class Clipboard:
            """Mock clipboard for testing"""

            def wait_for_contents(self, _target):
                """Return mock clipboard contents"""
                return ClipboardContents()

            def wait_for_text(self):
                """Return the paths as plain text"""
                return text

        for target_name in ('text/uri-list', 'text/plain', 'UTF8_STRING'):
            with self.subTest(target=target_name):
                self.assertEqual(self.paths, get_clipboard_paths(
                    Clipboard(), [Target(target_name)]))

    @common.skipIfWindows
    def test_get_clipboard_paths_text_skips_relative_paths(self):
        """Skip plain-text lines that are not absolute paths"""
        text = '\n'.join(['Downloads', '../..', self.paths[0]])

        class Target:
            """Stand-in for the text/plain Gdk.Atom"""

            def name(self):
                """Return the target name"""
                return 'text/plain'

        class Clipboard:
            """Mock clipboard for testing"""

            def wait_for_text(self):
                """Return relative and absolute paths as plain text"""
                return text

        self.assertEqual([self.paths[0]],
                         get_clipboard_paths(Clipboard(), [Target()]))

    @common.skipIfWindows
    def test_get_clipboard_paths_unusable_target_name(self):
        """Fall back to a fresh atom when a target's name cannot be decoded.

        Regression test for a real-world bug where Gdk.atom_intern_static_string()
        returned an atom whose name() raised UnicodeDecodeError.
        """
        uris = [Path(path).as_uri() for path in self.paths]

        class UnusableTarget:
            """Stand-in for a Gdk.Atom with a corrupted, undecodable name"""

            def name(self):
                """Simulate a corrupted atom name"""
                raise UnicodeDecodeError(
                    'utf-8', b'\xff', 0, 1, 'invalid start byte')

        class ClipboardContents:
            """Mock clipboard contents for testing"""

            def get_uris(self):
                """Return the URIs"""
                return uris

        class Clipboard:
            """Mock clipboard for testing"""

            def wait_for_contents(self, _target):
                """Return mock clipboard contents"""
                return ClipboardContents()

        result = get_clipboard_paths(Clipboard(), [UnusableTarget()])
        self.assertEqual(self.paths, result)

    @common.skipIfWindows
    def test_get_clipboard_paths_none_target(self):
        """Fall back to a fresh atom when a target is None.

        Regression test for a real-world crash on macOS/Quartz where a
        clipboard target whose NSPasteboard type could not be mapped to
        a Gdk.Atom appeared as None in the target list (alongside a
        'gdk_atom_intern: assertion atom_name != NULL failed' GDK
        warning) instead of a valid atom object, crashing on
        target.name() with AttributeError.
        """
        uris = [Path(path).as_uri() for path in self.paths]

        class ClipboardContents:
            """Mock clipboard contents for testing"""

            def get_uris(self):
                """Return the URIs"""
                return uris

        class Clipboard:
            """Mock clipboard for testing"""

            def wait_for_contents(self, _target):
                """Return mock clipboard contents"""
                return ClipboardContents()

        result = get_clipboard_paths(Clipboard(), [None])
        self.assertEqual(self.paths, result)

    @common.skipUnlessWindows
    def test_get_clipboard_paths_windows(self):
        """Get file paths from the clipboard on Windows."""
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        self._copy_paths_to_windows_clipboard()
        self._wait_for_windows_clipboard_paths(clipboard, self.paths)

        # Getting should not affect the clipboard state.
        get1 = get_clipboard_paths()
        get2 = get_clipboard_paths()
        self.assertIsInstance(get1, list)
        self.assertIsInstance(get2, list)
        self.assertEqual(get1, get2)
        self.assertEqual(sorted(self.paths), sorted(get1))


@unittest.skipUnless(HAVE_GTK, 'requires GTK+ module and a display environment')
class GUIUtilGeometryTestCase(common.BleachbitTestCase):
    """Test case for the saved window geometry helpers"""

    def test_rescale_geometry(self):
        """Geometry is converted between scales"""
        tests = (
            ((840, 339, 1930, 1357), 1, 2, (420, 170, 965, 678)),
            ((420, 170, 965, 678), 2, 1, (840, 340, 1930, 1356)),
            ((-300, 10, 800, 600), 2, 3, (-200, 7, 533, 400)),
            ((840, 339, 1930, 1357), 2, 2, (840, 339, 1930, 1357)),
        )
        for geometry, saved_scale, scale, expected in tests:
            with self.subTest(geometry=geometry, saved_scale=saved_scale, scale=scale):
                # pylint: disable-next=possibly-used-before-assignment
                actual = rescale_geometry(geometry, saved_scale, scale)
                self.assertEqual(actual, expected)

    def test_fit_geometry(self):
        """Geometry is shrunk and moved into the area"""
        area = (0, 0, 1806, 899)
        tests = (
            ((420, 170, 965, 678), (420, 170, 965, 678)),
            ((840, 339, 1930, 1357), (0, 0, 1806, 899)),
            ((1500, 800, 800, 600), (1006, 299, 800, 600)),
            ((-50, -20, 800, 600), (0, 0, 800, 600)),
            ((10, 10, 0, -5), (10, 10, 1, 1)),
        )
        for geometry, expected in tests:
            with self.subTest(geometry=geometry):
                # pylint: disable-next=possibly-used-before-assignment
                self.assertEqual(fit_geometry(geometry, area), expected)
        # second monitor left of the primary one
        self.assertEqual(fit_geometry((-1000, 100, 800, 600), (-1920, 0, 1920, 1040)),
                         (-1000, 100, 800, 600))


@unittest.skipUnless(HAVE_GTK, 'requires GTK+ module and a display environment')
class GUIUtilFontTestCase(common.BleachbitTestCase):
    """Test case for font size utility"""

    def test_get_font_size_from_name_valid(self):
        """Extract font size from valid font names."""
        tests = (
            ('Sans 12', 12),
            ('Monospace Bold 14', 14),
            ('12', 12),
            ('Arial 10.5', 10),
        )
        for font_name, expected in tests:
            # pylint: disable-next=possibly-used-before-assignment
            self.assertEqual(get_font_size_from_name(font_name), expected,
                             f"Font name '{font_name}' should return {expected}")

    def test_get_font_size_from_name_invalid(self):
        """Return None for invalid inputs."""
        tests = (
            None,
            123,
            '',
            'Sans',
            'Sans abc',
            'Sans 0',
            'Sans -1',
            'Sans 0.5',
            'Sans 10.5px',
            'Sans 11 @opsz=10.5',
        )
        for font_name in tests:
            self.assertIsNone(get_font_size_from_name(font_name),
                              f"Font name '{font_name}' should return None")


@unittest.skipUnless(HAVE_GTK, 'requires GTK+ module and a display environment')
class GUIUtilDarkModeTestCase(common.BleachbitTestCase):
    """Test case for apply_dark_mode()"""

    def test_apply_dark_mode(self):
        """apply_dark_mode() sets the preference only when it differs"""
        fake = mock.Mock()
        fake.get_property.return_value = True
        with mock.patch.object(Gtk.Settings, 'get_default', return_value=fake):
            # pylint: disable-next=possibly-used-before-assignment
            apply_dark_mode(True)
            fake.set_property.assert_not_called()
            apply_dark_mode(False)
        fake.set_property.assert_called_once_with(
            'gtk-application-prefer-dark-theme', False)


@unittest.skipUnless(HAVE_GTK, 'requires GTK+ module and a display environment')
class GUIUtilNotifyTestCase(common.BleachbitTestCase):
    """Test case for notify()"""

    def test_notify_plyer_only_on_windows(self):
        """Outside Windows, notify() does not use an installed plyer"""
        with mock.patch('bleachbit.GuiUtil.IS_WINDOWS', False), \
                mock.patch('bleachbit.GuiUtil.IS_MAC', False), \
                mock.patch('importlib.util.find_spec', return_value=object()), \
                mock.patch('bleachbit.GuiUtil.notify_plyer') as mock_plyer, \
                mock.patch('bleachbit.GuiUtil.notify_gi') as mock_gi:
            # pylint: disable-next=possibly-used-before-assignment
            notify('test')
        mock_plyer.assert_not_called()
        mock_gi.assert_called_once_with('test')


@unittest.skipUnless(HAVE_GTK, 'requires GTK+ module and a display environment')
class GUIUtilThreadedTestCase(common.BleachbitTestCase):
    """Test case for the threaded decorator"""

    def test_threaded_starts_daemon_thread(self):
        """A hung background task must not keep the process from exiting"""
        is_daemon = []
        done = threading.Event()

        # pylint: disable-next=possibly-used-before-assignment
        @threaded
        def task():
            is_daemon.append(threading.current_thread().daemon)
            done.set()

        task()
        self.assertTrue(done.wait(5))
        self.assertEqual([True], is_daemon)
