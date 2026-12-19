# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test case for the context menu command
"""


import os
import sys
import subprocess
import time
from contextlib import ExitStack, suppress
from unittest import mock

import psutil

from tests import common
from tests.common import pytest

import bleachbit
from bleachbit import IS_WINDOWS
from bleachbit.GtkShim import is_gtk_available
from bleachbit.Options import options

HAVE_GTK = is_gtk_available()
START_TIMEOUT_SECONDS = 20
MAX_PATH_DISPLAY = 200
SHRED_TARGET_PREFIXES = ('shred_target_no_spaces', 'shred target with spaces')


def is_bleachbit_running_process(process_name, cmdline):
    """Return whether process_name/cmdline represent a running BleachBit GUI/context process."""
    assert isinstance(process_name, str)
    assert isinstance(cmdline, list)
    name_lower = (process_name or '').lower()
    normalized_cmdline = [str(arg).lower() for arg in (cmdline or [])]
    cmdline_str = ' '.join(normalized_cmdline)

    image_is_python = name_lower.startswith('python')
    # With subprocess shell=True, process image is cmd.exe instead of python.
    image_is_cmd = name_lower in ('cmd.exe', 'cmd')
    launches_python = 'python.exe' in cmdline_str or 'python3' in cmdline_str
    if not (image_is_python or (image_is_cmd and launches_python)):
        return False

    has_bleachbit_entrypoint = any(
        'bleachbit.py' in arg
        for arg in normalized_cmdline
    )
    has_context_arg = any(
        '--context-menu' in arg or '--gui' in arg for arg in normalized_cmdline)
    return has_bleachbit_entrypoint and has_context_arg


def wait_for_process_tree_windows(process, timeout=60, poll_interval=0.1):
    """Wait for a process and its grandchildren to complete on Windows.

    This function handles the case where a child process spawns a grandchild
    and then exits. It monitors the process tree to ensure all descendants
    have completed before returning.

    Args:
        process: subprocess.Popen object for the child process
        timeout: Maximum time to wait in seconds (default: 60)
        poll_interval: How often to check process status in seconds (default: 0.1)

    Returns:
        The return code of the child process

    Raises:
        subprocess.TimeoutExpired: If the process tree doesn't complete within timeout
    """

    start_time = time.time()
    child_pid = process.pid
    grandchild_pids = set()
    child_exited = False

    while True:
        elapsed = time.time() - start_time
        if elapsed > timeout:
            process.kill()
            process.wait()
            raise subprocess.TimeoutExpired(process.args, timeout)

        if not child_exited:
            child_status = process.poll()
            if child_status is not None:
                child_exited = True
            else:
                with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    parent_process = psutil.Process(child_pid)
                    current_children = {
                        child.pid for child in parent_process.children(recursive=True)}
                    grandchild_pids.update(current_children)

        if child_exited:
            if not grandchild_pids:
                return process.returncode

            still_running = set()
            for pid in grandchild_pids:
                with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    if psutil.pid_exists(pid):
                        proc = psutil.Process(pid)
                        if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                            still_running.add(pid)

            grandchild_pids = still_running
            if not grandchild_pids:
                return process.returncode

        time.sleep(poll_interval)


class ApplicationRunningTracker:
    """Tracks processes and window titles during application run detection"""

    def __init__(self, check_window_title=False, timeout=0):
        self.check_window_title = check_window_title
        self.timeout = timeout
        self.seen_processes = set()
        self.seen_window_titles = set()
        self.elapsed_time = None
        # This search is more broader than criteria for whether application
        # is running, in case the other criteria is too strict.
        self.candidate_search = ['bleach', 'python']

    def _check_application_state(self):
        """Check current application state without timeout logic.

        Returns tuple (is_running, window_open) where:
        - is_running: True if bleachbit process found
        - window_open: True if bleachbit window found (Windows only)
        """
        is_process_running = False
        window_open = False

        for process in psutil.process_iter(['name', 'cmdline']):
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                name = process.info['name'] or ''
                cmdline = process.info['cmdline'] or []
                name_and_cmdline = f"{name}: {' '.join(cmdline)[:MAX_PATH_DISPLAY]}"

                # Track all interesting processes
                for candidate in self.candidate_search:
                    if candidate in name_and_cmdline.lower():
                        self.seen_processes.add(name_and_cmdline)

                if is_bleachbit_running_process(name, cmdline):
                    is_process_running = True

        # Check window titles on Windows
        if IS_WINDOWS and self.check_window_title:
            opened_windows_titles = common.get_opened_windows_titles()
            window_open = any(
                'BleachBit' == window_title for window_title in opened_windows_titles)

            for window_title in opened_windows_titles:
                for candidate in self.candidate_search:
                    if candidate in window_title.lower():
                        self.seen_window_titles.add(window_title)
                        break

        return is_process_running, window_open

    def _is_running_based_on_checks(self, is_process_running, window_open):
        """Determine if application is running based on check_window_title setting."""
        if self.check_window_title and IS_WINDOWS:
            return is_process_running and window_open
        return is_process_running or window_open

    def is_application_running(self, expect_running=True):
        """Check if the application is running with optional timeout polling.

        Args:
            expect_running: If True, poll until timeout waiting for app to start.
                           If False, return immediately.

        Returns:
            bool: True if application is running, False otherwise
        """
        if expect_running and self.timeout > 0:
            start_time = time.time()
            while True:
                is_process_running, window_open = self._check_application_state()
                if self._is_running_based_on_checks(is_process_running, window_open):
                    return True
                self.elapsed_time = time.time() - start_time
                if self.elapsed_time >= self.timeout:
                    return False
                # Add safety check to prevent infinite loops
                if self.elapsed_time > self.timeout + 5:  # Extra safety margin
                    return False
                time.sleep(0.1)
        else:
            is_process_running, window_open = self._check_application_state()
            return self._is_running_based_on_checks(is_process_running, window_open)

    def not_running_msg(self):
        """Returns a string with diagnostic information

        Returns
        - count of window titles
        - list of potential matches for window titles (including those seen earlier)
        - count of processes running
        - list of potential matches for processes (including those seen earlier)
        - check_window_title
        - timeout limit
        - time elapsed waiting
        """
        window_title_str = ""
        if IS_WINDOWS and self.check_window_title:
            opened_window_titles = common.get_opened_windows_titles()
            window_title_count = len(opened_window_titles)
            interesting_window_titles = []

            # Include currently seen interesting titles
            for window_title in opened_window_titles:
                for candidate in self.candidate_search:
                    if candidate in window_title.lower():
                        interesting_window_titles.append(window_title)
                        break

            # Also include titles we saw earlier but don't see now
            missing_titles = self.seen_window_titles - \
                set(opened_window_titles)
            if missing_titles:
                interesting_window_titles.extend(
                    [f"[PREVIOUSLY SEEN] {title}" for title in missing_titles])

            window_title_str = f"currently {window_title_count} window titles, interesting:\n" + \
                "\n".join(
                    f"  - {title}" for title in interesting_window_titles)

        interesting_processes = []
        process_count = 0
        current_processes = set()

        for process in psutil.process_iter(['name', 'cmdline']):
            process_count += 1
            name = process.info['name'] or ''
            cmdline = process.info['cmdline'] or []
            name_and_cmdline = f"{name}: {' '.join(cmdline)[:MAX_PATH_DISPLAY]}"
            current_processes.add(name_and_cmdline)

            for candidate in self.candidate_search:
                if candidate in name_and_cmdline.lower():
                    interesting_processes.append(name_and_cmdline)
                    break

        # Also include processes we saw earlier but don't see now
        missing_processes = self.seen_processes - current_processes
        if missing_processes:
            interesting_processes.extend(
                [f"[PREVIOUSLY SEEN] {proc}" for proc in missing_processes])

        process_str = f"currently {process_count} processes, interesting:\n" + \
            "\n".join(f"  - {proc}" for proc in interesting_processes)

        return f"{window_title_str}\n{process_str}" \
            f"\ncheck_window_title: {self.check_window_title}" \
            f"\ntimeout: {self.timeout}" \
            f"\ntime elapsed: {round(self.elapsed_time, 2)}"


@pytest.mark.xdist_group('gui')
class ExternalCommandTestCase(common.BleachbitTestCase):
    """Test case for the context menu command"""

    @classmethod
    def setUpClass(cls):
        """Set up the test case"""
        cls.old_language = common.get_env('LANGUAGE')
        cls._lang_env = common.set_temporary_env('LANGUAGE', 'en')
        cls._lang_env.__enter__()
        super().setUpClass()
        cls._test_options_env = None
        # override, not a committed set: never hits the shared file, so it
        # can't leak to other tests (subprocesses get --no-delete-confirmation)
        options.set_override('delete_confirmation', False)
        if 'BLEACHBIT_TEST_OPTIONS_DIR' not in os.environ:
            # Set environment variable for child process.
            cls._test_options_env = common.set_temporary_env(
                'BLEACHBIT_TEST_OPTIONS_DIR', cls.tempdir)
            # The context manager spans setUpClass and tearDownClass.
            # pylint: disable-next=unnecessary-dunder-call
            cls._test_options_env.__enter__()

    @classmethod
    def tearDownClass(cls):
        """Tear down the test case"""
        if cls._test_options_env:
            cls._test_options_env.__exit__(None, None, None)
        cls._lang_env.__exit__(None, None, None)
        super().tearDownClass()

    def assertRunning(self, expect_running=True, check_window_title=True, timeout=START_TIMEOUT_SECONDS):
        """Assert whether BleachBit GUI processes are running or not

        Args:
            expect_running: If True (default), assert that processes ARE running.
                           If False, assert that processes are NOT running.
            check_window_title: Whether to also check for window title (Windows only)
            timeout: Maximum time to wait for process to be running (only used when expect_running=True)
        """
        tracker = ApplicationRunningTracker(
            check_window_title=check_window_title,
            timeout=timeout if expect_running else 0
        )
        is_running = tracker.is_application_running(
            expect_running=expect_running)

        if expect_running and not is_running:
            self.fail(
                f"Expected BleachBit GUI process to be running, but none found\n{tracker.not_running_msg()}")
        elif not expect_running and is_running:
            self.fail("BleachBit GUI process is still running")

    def _wait_for_main_window(self, process):
        """Wait for the idle GUI launched by this test to show its main window."""
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while True:
            self.assertIsNone(process.poll(),
                              f"GUI process {process.pid} exited during startup: {process.returncode}")
            titles = common.get_opened_windows_titles(pid=process.pid)
            if bleachbit.APP_NAME in titles:
                return
            if time.monotonic() >= deadline:
                self.fail(f"GUI process {process.pid} did not open its main window "
                          f"within {START_TIMEOUT_SECONDS} seconds. Visible titles: {titles!r}")
            time.sleep(0.1)

    def _context_helper(self, fn_prefix):
        """Unit test for 'Shred with BleachBit' Windows Explorer context menu command

        Called from
        - test_windows_explorer_context_menu_natural
        - test_context_menu_command_while_the_app_is_running

        This test is more likely an integration test as it imitates user behavior.
        It could be interpreted as TestCLI->test_gui_no-uac_shred_exit
        but it is more explicit to have it here as a separate case.
        It covers a single case where one file is shred without delete confirmation dialog.
        """

        file_to_shred = self.mkstemp(prefix=fn_prefix)
        self.assertExists(file_to_shred)
        # --no-delete-confirmation skips the dialog only in expert mode
        options.set('expert_mode', True)
        options.commit()
        args = [sys.executable, 'bleachbit.py', '--no-delete-confirmation',
                '--no-first-start']
        if IS_WINDOWS:
            # Only the dedicated elevation test should launch an elevated child.
            args.append('--no-uac')
        args.extend(('--context-menu', file_to_shred))
        subprocess.run(args, cwd=bleachbit.bleachbit_exe_path,
                       timeout=60, check=True)
        self.assertNotExists(file_to_shred)

    def test_windows_explorer_context_menu_natural(self):
        """Test shredding a file with the context menu command in a natural way"""
        # First, test the simple case of a pathname without embedded spaces.
        # Then, test a pathname with a space.
        if not HAVE_GTK:
            self.skipTest('GTK is not available')
        for fn_prefix in SHRED_TARGET_PREFIXES:
            self._context_helper(fn_prefix)

    @common.skipUnlessWindows
    def test_windows_explorer_context_menu_privilege_escalation(self):
        """Exercise the runas handoff and child process in elevated CI."""
        from win32com.shell import shell

        if not shell.IsUserAnAdmin():
            self.skipTest('Requires an elevated test runner.')
        self._require_context_menu_elevation()
        with mock.patch.object(shell, 'IsUserAnAdmin', return_value=False):
            for fn_prefix in SHRED_TARGET_PREFIXES:
                with self.subTest(fn_prefix=fn_prefix):
                    self._assert_elevated_child_shreds(fn_prefix)

    @common.skipUnlessWindows
    def test_windows_explorer_context_menu_uac(self):
        """Run with pytest -s and approve two UAC prompts from a regular terminal."""
        import win32api
        import win32security

        if os.environ.get('BLEACHBIT_TEST_UAC') != '1':
            self.skipTest('Set BLEACHBIT_TEST_UAC=1 for the interactive test.')
        self.assertTrue(sys.stdin.isatty(),
                        'Run with pytest -s in a terminal so you can confirm the UAC prompts.')
        self._require_context_menu_elevation()
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(),
                                               win32security.TOKEN_QUERY)
        try:
            elevation_type = win32security.GetTokenInformation(
                token, win32security.TokenElevationType)
        finally:
            token.Close()
        self.assertEqual(
            elevation_type, win32security.TokenElevationTypeLimited,
            'Start from a regular terminal on an administrator account with UAC enabled.')
        print('Approve the Windows UAC prompt for each of the two test files.',
              flush=True)
        for fn_prefix in SHRED_TARGET_PREFIXES:
            with self.subTest(fn_prefix=fn_prefix):
                self._assert_elevated_child_shreds(fn_prefix)
        answer = input(
            'Did you see and approve both Windows UAC prompts? [y/N] ')
        self.assertEqual(answer.strip().lower(), 'y',
                         'The two UAC prompts require confirmation from the tester.')

    def _require_context_menu_elevation(self):
        """Check whether the source checkout can request elevation."""
        if bleachbit.Windows.path_on_network(bleachbit.bleachbit_exe_path):
            self.skipTest('Escalation is not attempted on network paths.')
        if not HAVE_GTK:
            self.skipTest('GTK is not available')

    @common.skipUnlessWindows
    def test_context_menu_command_while_the_app_is_running(self):
        """Test the context menu command while the application is running"""
        if not HAVE_GTK:
            self.skipTest('GTK is not available')
        # Start an idle process that will keep running.
        # The --no-uac flag prevents launching grandchild process.
        # The --no-load-cleaners makes it faster.
        args = [sys.executable, 'bleachbit.py',
                '--gui', '--no-load-cleaners', '--no-check-online-updates', '--no-uac']
        with subprocess.Popen(args) as process:
            try:
                self._wait_for_main_window(process)
                self._context_helper('while_app_is_running')
                self.assertIsNone(
                    process.poll(), "The idle GUI exited during shredding")
            finally:
                if process.poll() is None:
                    process.kill()

    def _assert_elevated_child_shreds(self, fn_prefix):
        """Run the context-menu CLI and check the exact child returned by runas."""
        import pywintypes
        import win32event
        import win32process
        import win32security
        from win32com.shell import shell, shellcon

        from bleachbit.CLI import process_cmd_line

        file_to_shred = self.mkstemp(prefix=fn_prefix)
        self.assertExists(file_to_shred)
        # --no-delete-confirmation skips the dialog only in expert mode
        options.set('expert_mode', True)
        options.commit()
        argv = ['bleachbit.py', '--no-delete-confirmation', '--context-menu',
                file_to_shred]
        shell_execute = shell.ShellExecuteEx
        child = None

        def capture_child(**kwargs):
            nonlocal child
            self.assertEqual(kwargs['lpVerb'], 'runas')
            try:
                result = shell_execute(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS,
                                       **kwargs)
            except pywintypes.error as exc:
                raise self.failureException(
                    'Windows could not start the elevated child: '
                    f'{exc}') from exc
            child = result['hProcess']
            handles.callback(child.Close)
            return result

        with ExitStack() as handles:
            with mock.patch.object(shell, 'ShellExecuteEx', side_effect=capture_child), \
                    mock.patch.object(sys, 'argv', argv), self.assertRaises(SystemExit) as launcher_exit:
                process_cmd_line()
            self.assertEqual(launcher_exit.exception.code, 0)
            self.assertIsNotNone(child, 'The command never launched runas.')
            token = win32security.OpenProcessToken(
                child, win32security.TOKEN_QUERY)
            handles.callback(token.Close)
            self.assertTrue(win32security.GetTokenInformation(token, win32security.TokenElevation),
                            'The child launched by runas must be elevated.')
            self.assertEqual(win32event.WaitForSingleObject(child, 60_000),
                             win32event.WAIT_OBJECT_0, 'The elevated child did not exit within 60 seconds.')
            self.assertEqual(win32process.GetExitCodeProcess(child), 0)

        self.assertNotExists(file_to_shred)

    def test_is_bleachbit_running_process(self):
        """Test process-matching helper without depending on live processes."""
        # Path as seen in CI
        py_dir = r'C:\\projects\\bleachbit\\vcpkg_installed\\x86-windows\\tools\\python3\\'
        py_exe = os.path.join(py_dir, 'python.exe')
        tests = (
            # Test runner.
            (False, 'python.exe',
                [
                    py_exe,
                    os.path.join(py_dir, 'coverage.exe'),
                    'run',
                    '--include=bleachbit/*',
                    '-m',
                    'tests.TestAll',
                ]
             ),
            # D-Bus session bus.
            (False, 'gdbus.exe',
                [os.path.join(py_dir, 'gdbus.exe'), '_win32_run_session_bus']
             ),
            # This is the cleaning process.
            (True, 'cmd.exe',
                [
                    'C:\\Windows\\system32\\cmd.exe',
                    '/c',
                    py_exe,
                    'bleachbit.py',
                    '--no-delete-confirmation',
                    '--no-first-start',
                    '--context-menu'  # followed by a pathname to delete
                ]
             ),
            # This is the cleaning process as seen in CI with shell=True where arguments are grouped.
            (True, 'cmd.exe',
                [
                    'C:\\Windows\\system32\\cmd.exe',
                    '/c',
                    f'{py_exe} bleachbit.py --no-delete-confirmation --no-first-start --context-menu C:\\Users\\runneradmin\\AppData'
                ]
             ),
            # This is the idle process.
            (True, 'python.exe',
                [py_exe, 'bleachbit.py', '--gui', '--no-load-cleaners',
                    '--no-check-online-updates', '--no-uac']
             ),
        )
        for expected, process_name, cmdline in tests:
            self.assertEqual(
                expected,
                is_bleachbit_running_process(process_name, cmdline)
            )

    def test_wait_for_grandchild_process(self):
        """Test that wait_for_process_tree_windows waits for grandchild processes"""
        marker_file = self.mkstemp(prefix='grandchild_marker_')
        os.remove(marker_file)
        self.assertNotExists(marker_file)

        grandchild_script = os.path.join(self.tempdir, 'grandchild.py')
        with open(grandchild_script, 'w', encoding='utf-8') as f:
            f.write(f'''import time
import sys
time.sleep(2)
with open({repr(marker_file)}, "w") as f:
    f.write("grandchild completed")
sys.exit(0)
''')

        child_script = os.path.join(self.tempdir, 'child.py')
        with open(child_script, 'w', encoding='utf-8') as f:
            f.write(f'''import subprocess
import sys
import time
p = subprocess.Popen([sys.executable, {repr(grandchild_script)}])
time.sleep(0.5)
p.wait()
sys.exit(0)
''')

        # The process is handed to the wait helper below.
        # pylint: disable-next=consider-using-with
        process = subprocess.Popen([sys.executable, child_script])

        start_time = time.time()
        returncode = wait_for_process_tree_windows(process, timeout=10)
        elapsed = time.time() - start_time

        self.assertEqual(returncode, 0)
        self.assertExists(marker_file)
        self.assertGreater(elapsed, 1.5)
