# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test case for module Windows
"""

# These tests reach into internals on purpose.
# pylint: disable=protected-access


# standard imports
from contextlib import closing
import ctypes
import errno
import itertools
import os
import platform
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from decimal import Decimal
from pathlib import Path
from unittest import mock
from random import randint

import psutil
from tests.common import pytest

# first party imports
from tests import common

import bleachbit
from bleachbit import FileUtilities, General
from bleachbit.Command import Delete, Function
from bleachbit.FileUtilities import extended_path, extended_path_undo
from bleachbit.Log import NoFollowFileHandler
from bleachbit.Windows import (
    clear_clipboard,
    delete_locked_file,
    delete_registry_key,
    delete_registry_value,
    delete_updates,
    get_running_dependent_services,
    is_service_running,
    run_net_service_command,
    detect_registry_key,
    empty_recycle_bin,
    flush_dns,
    get_clipboard_paths,
    get_fixed_drives,
    get_font_conf_file,
    get_known_folder_path,
    get_recycle_bin,
    get_recycle_bin_metadata,
    get_windows_system_paths,
    get_windows_version,
    elevate_privileges,
    fix_appdata_acl,
    has_broken_appdata_acl,
    has_fontconfig_cache,
    is_junction,
    move_to_recycle_bin,
    parse_windows_build,
    path_on_network,
    set_environ,
    setup_environment,
    shell_change_notify,
    split_registry_key,
    read_registry_key,
    get_sid_token_48,
    is_ots_elevation,
    _add_command_line_parameters,
    get_splash_screen_delay_seconds,
    expand_windows_system_vars,
    SplashThread,
)
from bleachbit import logger


class WindowsSystemPathsTestCase(common.BleachbitTestCase):
    """Test Windows system directory expansion."""

    def test_get_windows_system_paths_32_bit_os(self):
        """Unit test get_windows_system_paths() for 32-bit Windows."""
        env = {'PROCESSOR_ARCHITECTURE': 'x86'}
        with mock.patch('bleachbit.Windows.get_system_windows_directory',
                        return_value=r'C:\Windows'):
            self.assertEqual(
                [r'C:\Windows\System32'],
                get_windows_system_paths(env, process_bits=32))

    @common.skipUnlessWindows
    def test_get_windows_system_paths_api(self):
        """The system paths share the Windows directory of the system binaries."""
        windir = os.path.dirname(
            bleachbit.Windows.win32api.GetSystemDirectory())
        paths = get_windows_system_paths()
        self.assertTrue(paths)
        for path in paths:
            self.assertEqual(os.path.dirname(path).lower(), windir.lower())
        with mock.patch.dict(os.environ, {'WINDIR': r'C:\Users\x\fake',
                                          'SYSTEMROOT': r'C:\Users\x\fake'}):
            self.assertEqual(get_windows_system_paths(), paths)

    @common.skipUnlessWindows
    def test_setup_environment_windir(self):
        """setup_environment() takes the Windows directory from the API"""
        windir = bleachbit.Windows.get_system_windows_directory()
        with mock.patch.dict(os.environ, {'WINDIR': r'C:\Users\x\fake',
                                          'SYSTEMROOT': r'C:\Users\x\fake'}):
            bleachbit.Windows.setup_environment()
            self.assertEqual(os.environ['WINDIR'], windir)
            self.assertEqual(os.environ['SYSTEMROOT'], windir)

    @common.skipUnlessWindows
    def test_system_directory_failure_does_not_use_environment(self):
        """An API failure prevents startup and cannot launch a DNS command."""
        bleachbit.Windows.get_system_windows_directory.cache_clear()
        with mock.patch.object(bleachbit.Windows._kernel32,
                               'GetSystemWindowsDirectoryW', return_value=0), \
                mock.patch.dict(os.environ, {'WINDIR': self.tempdir,
                                             'SYSTEMROOT': self.tempdir}), \
                mock.patch('bleachbit.General.run_external') as run_external:
            self.assertEqual(get_windows_system_paths(), [])
            self.assertEqual(expand_windows_system_vars(
                r'%WindowsSystem%\LogFiles\*.log'), [])
            with self.assertRaisesRegex(OSError, 'GetSystemWindowsDirectoryW'):
                setup_environment()
            with self.assertRaisesRegex(RuntimeError, 'Windows system directory'):
                flush_dns()
            run_external.assert_not_called()

    def test_get_windows_system_paths_64_bit_process(self):
        """Unit test get_windows_system_paths() for 64-bit Python."""
        env = {'PROCESSOR_ARCHITECTURE': 'AMD64'}
        with mock.patch('bleachbit.Windows.get_system_windows_directory',
                        return_value=r'C:\Windows'):
            self.assertEqual(
                [r'C:\Windows\System32', r'C:\Windows\SysWOW64'],
                get_windows_system_paths(env, process_bits=64))

    def test_get_windows_system_paths_wow64_process(self):
        """Unit test get_windows_system_paths() for 32-bit Python on 64-bit Windows."""
        env = {
            'PROCESSOR_ARCHITECTURE': 'x86',
            'PROCESSOR_ARCHITEW6432': 'AMD64',
        }
        with mock.patch('bleachbit.Windows.get_system_windows_directory',
                        return_value=r'C:\Windows'):
            self.assertEqual(
                [r'C:\Windows\Sysnative', r'C:\Windows\SysWOW64'],
                get_windows_system_paths(env, process_bits=32))

    def test_get_windows_system_paths(self):
        """Test get_windows_system_paths() in general"""
        # Test with default environment
        ret = get_windows_system_paths()
        self.assertIsInstance(ret, list)
        for path in ret:
            self.assertTrue(os.path.isabs(path))
            self.assertExists(path)

    def test_expand_windows_system_vars(self):
        """Unit test expand_windows_system_vars()."""
        path_arg = r'%WindowsSystem%\LogFiles\*.log'
        # Without providing system paths
        paths = expand_windows_system_vars(path_arg)
        self.assertIsInstance(paths, list)
        # On 32-bit OS, it returns one. On 64-bit OS, it returns
        # 2 (regardless of bitness of the process).
        self.assertIn(len(paths), (1, 2))
        # Provide system paths
        paths = expand_windows_system_vars(
            path_arg,
            [r'C:\Windows\Sysnative', r'C:\Windows\SysWOW64'])
        self.assertEqual(
            [r'C:\Windows\Sysnative\LogFiles\*.log',
             r'C:\Windows\SysWOW64\LogFiles\*.log'],
            paths)


if bleachbit.IS_WINDOWS:
    import pywintypes
    import win32api
    import win32con
    import win32gui
    import win32service
    import winreg
    from win32com.shell import shell, shellcon

    # pylint: disable-next=ungrouped-imports
    from bleachbit import Windows
else:
    # WindowsError is a builtin only on Windows
    # pylint: disable-next=redefined-builtin
    from bleachbit.General import WindowsError


def put_objects_into_recycle_bin():
    """Put a file and a folder into the recycle bin"""
    count = 0
    # make a file and move it to the recycle bin
    tests = ['regular', 'unicode-emdash-u\u2014',
             'long' + 'x' * 100] + common.SPECIAL_TEST_STRINGS
    for test in tests:
        with tempfile.NamedTemporaryFile(
                prefix='bleachbit-recycle-file', suffix=test, delete=False) as f:
            filename = f.name
            # Write enough data to exceed the MFT resident threshold.
            f.write(b'x' * (1024 * 32))
        move_to_recycle_bin(filename)
        count += 1
    # make a folder and move it to the recycle bin
    dirname = tempfile.mkdtemp(prefix='bleachbit-recycle-folder')
    common.touch_file(os.path.join(dirname, 'file'))
    move_to_recycle_bin(dirname)
    count += 1
    return count


class WindowsLinksMixIn():
    """Mixin class for Windows link creation methods."""

    def _create_win_dir_symlink(self, target, linkname):
        """Create a directory symlink"""

        self.assertFalse(os.path.lexists(linkname),
                         f'Link must not exist: {linkname}')
        self.assertTrue(os.path.isabs(target),
                        f'Target must be absolute path: {target}')
        self.assertTrue(os.path.isabs(linkname),
                        f'Link must be absolute path: {linkname}')
        self.assertExists(target)
        target_path = Path(target)
        self.assertTrue(target_path.is_dir(),
                        f'Target must be an existing directory: {target}')

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateSymbolicLinkW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        kernel32.CreateSymbolicLinkW.restype = ctypes.c_ubyte
        result = kernel32.CreateSymbolicLinkW(
            linkname, target, 1)  # SYMBOLIC_LINK_FLAG_DIRECTORY
        if result == 0:
            err = ctypes.GetLastError()
            raise OSError(err, ctypes.FormatError(err))
        self.assertExists(linkname)
        link_path = Path(linkname)
        self.assertTrue(link_path.is_symlink())
        self.assertTrue(link_path.is_dir())
        # pylint: disable-next=possibly-used-before-assignment
        self.assertFalse(Windows.is_junction(linkname))
        self.assertFalse(FileUtilities.is_normal_directory(linkname))

    def _create_win_file_symlink(self, target, linkname):
        """Create a file symlink"""

        self.assertFalse(os.path.lexists(linkname),
                         f'Link must not exist: {linkname}')
        self.assertTrue(os.path.isabs(target),
                        f'Target must be absolute path: {target}')
        self.assertTrue(os.path.isabs(linkname),
                        f'Link must be absolute path: {linkname}')
        self.assertExists(target)
        target_path = Path(target)
        self.assertTrue(target_path.is_file(),
                        f'Target must be an existing file: {target}')

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateSymbolicLinkW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        kernel32.CreateSymbolicLinkW.restype = ctypes.c_ubyte
        result = kernel32.CreateSymbolicLinkW(
            linkname, target, 0)  # SYMBOLIC_LINK_FLAG_FILE
        if result == 0:
            err = ctypes.GetLastError()
            raise OSError(err, ctypes.FormatError(err))
        self.assertExists(linkname)
        link_path = Path(linkname)
        self.assertTrue(link_path.is_symlink())
        self.assertTrue(link_path.is_file())

    def _set_mount_point(self, directory, target):
        """Turn an existing empty directory into a junction, as an attacker"""
        subst = ('\\??\\' + target).encode('utf-16-le')
        prnt = target.encode('utf-16-le')
        names = subst + b'\0\0' + prnt + b'\0\0'
        data = struct.pack('<HHHH', 0, len(subst), len(subst) + 2,
                           len(prnt)) + names
        buf = struct.pack('<IHH', 0xA0000003, len(data), 0) + data
        win = bleachbit.Windows
        handle = win.win32file.CreateFile(
            directory, win.win32con.GENERIC_WRITE,
            win.win32con.FILE_SHARE_READ | win.win32con.FILE_SHARE_WRITE |
            win.win32con.FILE_SHARE_DELETE, None, win.win32con.OPEN_EXISTING,
            win.win32con.FILE_FLAG_BACKUP_SEMANTICS | 0x00200000, None)
        try:
            # FSCTL_SET_REPARSE_POINT
            win.win32file.DeviceIoControl(handle, 0x900A4, buf, None)
        finally:
            handle.Close()
        self.assertTrue(Windows.is_junction(directory))

    def _create_win_hard_link(self, target, linkname):
        """Create a hard link to a file"""

        self.assertFalse(os.path.lexists(linkname),
                         f'Link must not exist: {linkname}')
        self.assertTrue(os.path.isabs(target),
                        f'Target must be absolute path: {target}')
        self.assertTrue(os.path.isabs(linkname),
                        f'Link must be absolute path: {linkname}')
        self.assertExists(target)
        target_path = Path(target)
        self.assertTrue(target_path.is_file(),
                        f'Target must be an existing file: {target}')
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateHardLinkW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_void_p,
        ]
        kernel32.CreateHardLinkW.restype = ctypes.c_bool
        result = kernel32.CreateHardLinkW(linkname, target, None)
        if not result:
            err = ctypes.GetLastError()
            raise OSError(err, ctypes.FormatError(err))
        self.assertExists(linkname)
        link_path = Path(linkname)
        self.assertTrue(link_path.is_file())
        self.assertFalse(link_path.is_symlink())
        self.assertFalse(Windows.is_junction(linkname))
        self.assertTrue(os.path.samefile(target, linkname))
        self.assertFalse(FileUtilities.is_normal_directory(linkname))

    def _create_win_junction(self, target, linkname):
        """Create a directory junction using mklink /J."""

        if os.path.lexists(linkname):
            raise OSError(f'Link already exists: {linkname}')
        self.assertTrue(os.path.isabs(target),
                        f'Target must be absolute path: {target}')
        self.assertTrue(os.path.isabs(linkname),
                        f'Link must be absolute path: {linkname}')
        self.assertExists(target)
        target_path = Path(target)
        self.assertTrue(target_path.is_dir(),
                        f'Target must be an existing directory: {target}')
        cmd = ['cmd', '/c', 'mklink', '/J',
               extended_path(linkname), extended_path(target)]
        subprocess.check_call(cmd)
        self.assertExists(linkname)
        self.assertTrue(Windows.is_junction(linkname))
        path = Path(linkname)
        self.assertTrue(path.is_dir())
        self.assertTrue(path.is_junction())


@common.skipUnlessWindows
class WindowsTestCase(common.BleachbitTestCase, WindowsLinksMixIn):

    """Test case for module Windows"""

    def skipUnlessAdmin(self):
        # pylint: disable-next=possibly-used-before-assignment
        if not shell.IsUserAnAdmin():
            self.skipTest('requires administrator privileges')

    def test_flush_dns_uses_absolute_path(self):
        """flush_dns runs an absolute ipconfig path, not a bare name"""
        with mock.patch('bleachbit.General.run_external',
                        return_value=(0, '', '')) as mock_run:
            flush_dns()
        args = mock_run.call_args[0][0]
        self.assertTrue(os.path.isabs(args[0]), args[0])
        self.assertTrue(args[0].lower().endswith('ipconfig.exe'), args[0])
        self.assertEqual(args[1], '/flushdns')

    @pytest.mark.xdist_group('recycle-bin')
    def test_get_recycle_bin(self):
        """Unit test for get_recycle_bin"""
        for f in get_recycle_bin():
            self.assertLExists(extended_path(f))

    def test_get_recycle_bin_metadata(self):
        """Only top-level recycled payloads have associated restore records."""
        payload = r'C:\$Recycle.Bin\S-1-5-21-1\$RABCDEF.txt'
        metadata = r'C:\$Recycle.Bin\S-1-5-21-1\$IABCDEF.txt'
        for path in (payload, payload.swapcase(), extended_path(payload)):
            with self.subTest(path=path):
                self.assertEqual(
                    os.path.normcase(metadata),
                    os.path.normcase(get_recycle_bin_metadata(path)))
        for path in (r'C:\Users\me\$RABCDEF.txt', payload + r'\child',
                     r'C:\Users\me\$Recycle.Bin\S-1-5-21-1\$RABCDEF.txt',
                     r'C:\$Recycle.Bin\S-1-5-21-1\$RROOT\sub\$RABCDEF.txt',
                     metadata, '$RABCDEF.txt'):
            with self.subTest(path=path):
                self.assertIsNone(get_recycle_bin_metadata(path))

    @pytest.mark.no_xdist
    @pytest.mark.xdist_group('recycle-bin')
    @common.skipUnlessDestructive
    def test_get_recycle_bin_destructive(self):
        """Unit test the destructive part of get_recycle_bin"""
        added_count = put_objects_into_recycle_bin()
        # clear recycle bin
        counter = 0
        for f in get_recycle_bin():
            counter += 1
            FileUtilities.delete(f)
        self.assertGreaterEqual(counter, added_count, 'deleted %d' % counter)
        # now it should be empty
        for _f in get_recycle_bin():
            self.fail('recycle bin should be empty, but it is not')

    def _test_link_helper(self, mklink_option, recycle_container, clear_recycle_bin):
        """Helper function for testing directory junctions and symlinks in the recycle bin.

        Tests that get_recycle_bin() correctly handles Windows directory links
        when they are placed in the recycle bin, and verifies that the original
        target directory and its contents are preserved after clearing the bin.

        Args:
            mklink_option: Link type to create. '/j' for directory junction,
                '/d' for directory symbolic link.
            recycle_container: If True, move the container directory to the
                recycle bin. If False, move only the link itself.
            clear_recycle_bin: If True, clear the recycle bin after moving
                the link. If False, manually delete items from get_recycle_bin().

        Note:
            Directory symbolic links (/d) require administrator privileges.
        """
        assert mklink_option in ('/j', '/d')
        if mklink_option == '/d':
            self.skipUnlessAdmin()
        # make a normal directory with a file in it
        target_dir = self.mkdir('target_dir')

        canary_base = f'do_not_delete{randint(10000, 9999999)}'
        canary_fn = os.path.join(target_dir, canary_base)
        common.touch_file(canary_fn)
        self.assertFalse(is_junction(canary_fn))

        # make a normal directory to hold a link
        container_dir = self.mkdir('container_dir')

        # create the link
        link_pathname = os.path.join(container_dir, 'link')
        if mklink_option == '/j':
            self._create_win_junction(target_dir, link_pathname)
        else:
            self._create_win_dir_symlink(target_dir, link_pathname)

        # put the link in the recycle bin
        move_to_recycle_bin(
            container_dir if recycle_container else link_pathname)

        def cleanup_dirs():
            shutil.rmtree(container_dir, True)
            self.assertNotExists(container_dir)
            shutil.rmtree(target_dir, True)

        if not clear_recycle_bin:
            cleanup_dirs()
            return

        # clear the recycle bin
        for f in get_recycle_bin():
            if canary_base in f:
                logger.error('get_recycle_bin() returned canary: %s', f)
            FileUtilities.delete(f, shred=False)

        # verify the canary is still there
        self.assertExists(canary_fn)

        # clean up
        cleanup_dirs()

    @pytest.mark.xdist_group('recycle-bin')
    def test_link_types(self):
        """Unit test for directory junctions and symlinks with recycle bin"""
        for mklink_option, recycle_container, clear_recycle_bin in itertools.product(
            ('/j', '/d'), (False, True), (False, True)
        ):
            with self.subTest(mklink_option=mklink_option,
                              recycle_container=recycle_container,
                              clear_recycle_bin=clear_recycle_bin):
                self._test_link_helper(
                    mklink_option, recycle_container, clear_recycle_bin)

    def _test_broken_link_in_recycle_bin(self, mklink_option, recycle_container,
                                         break_before_recycle):
        """Helpful function to test broken directory junctions and symlinks
        in the recycle bin.

        When a broken link (target deleted) is in the recycle bin, deleting it
        should delete the link itself, not attempt to follow or restore the
        target.

        Args:
            mklink_option: Link type to create. '/j' for directory junction,
                '/d' for directory symbolic link.
            recycle_container: If True, move the container directory to the
                recycle bin. If False, move only the link itself.
            break_before_recycle: If True, delete the target before moving
                the link to the recycle bin. If False, recycle first and then
                delete the target.
        """
        assert mklink_option in ('/j', '/d')
        if mklink_option == '/d':
            self.skipUnlessAdmin()

        before = set(get_recycle_bin())
        target_dir = self.mkdir('target_dir')
        canary_fn = os.path.join(
            target_dir, f'canary{randint(10000, 9999999)}')
        common.touch_file(canary_fn)

        container_dir = self.mkdir('container_dir')
        link_pathname = os.path.join(container_dir, 'link')
        if mklink_option == '/j':
            self._create_win_junction(target_dir, link_pathname)
        else:
            self._create_win_dir_symlink(target_dir, link_pathname)

        self.assertTrue(os.path.lexists(link_pathname))
        self.assertExists(canary_fn)

        if break_before_recycle:
            shutil.rmtree(target_dir)
            self.assertTrue(os.path.lexists(link_pathname))
            self.assertFalse(os.path.exists(link_pathname))

        move_to_recycle_bin(
            container_dir if recycle_container else link_pathname)

        if not break_before_recycle:
            shutil.rmtree(target_dir)
            if not recycle_container:
                shutil.rmtree(container_dir)

        try:
            added = [p for p in get_recycle_bin() if p not in before]
            self.assertTrue(
                added, 'recycle bin should contain recycled link')

            broken = []
            for f in added:
                ep = extended_path(f)
                self.assertLExists(ep)
                if ((os.path.islink(ep) or is_junction(ep)) and
                        not os.path.exists(ep)):
                    broken.append(f)
            self.assertTrue(
                broken, 'expected broken link (lexists, not exists)')

            for f in added:
                ep = extended_path(f)
                self.assertTrue(FileUtilities.delete(ep, shred=False))
                self.assertNotLExists(ep)

            self.assertFalse(os.path.lexists(link_pathname))
            self.assertFalse(os.path.lexists(target_dir))
            if recycle_container or not break_before_recycle:
                self.assertFalse(os.path.lexists(container_dir))
            else:
                self.assertTrue(os.path.lexists(container_dir))
        finally:
            empty_recycle_bin(None, True)
            if os.path.lexists(container_dir):
                shutil.rmtree(container_dir, True)
            if os.path.lexists(target_dir):
                shutil.rmtree(target_dir, True)

    def _test_broken_link_delete(self, mklink_option, shred):
        """Helper function to test FileUtilities.delete() on a broken
        link outside the recycle bin.

        - Tests both junctions and directory symlinks.
        - Test is Windows only.
        - Target is a directory (not a file).
        - Target is broken (does not exist).
        - Tests both shredding and unlink.
        - Does not invoke the recycle bin.
        """
        assert mklink_option in ('/j', '/d')
        if mklink_option == '/d':
            self.skipUnlessAdmin()

        target_dir = self.mkdir('broken_link_delete_target')
        container_dir = self.mkdir('broken_link_delete_container')
        link_pathname = os.path.join(container_dir, 'link')
        if mklink_option == '/j':
            self._create_win_junction(target_dir, link_pathname)
        else:
            self._create_win_dir_symlink(target_dir, link_pathname)
        shutil.rmtree(target_dir)
        self.assertLExists(link_pathname)
        self.assertFalse(os.path.exists(link_pathname))
        self.assertTrue(FileUtilities.delete(link_pathname, shred=shred))
        self.assertNotLExists(link_pathname)
        FileUtilities.close_delete_parent_lock()
        shutil.rmtree(container_dir, True)

    @pytest.mark.xdist_group('recycle-bin')
    def test_broken_link_in_recycle_bin(self):
        """Unit test for broken directory junctions and symlinks in recycle bin

        - Tests both junctions and directory symlinks.
        - Target is a directory (not a file).
        - Target is broken (does not exist).
        - Tests both container in recycle bin and outside recycle bin.
        - Tests both break target before and after recycling.
        - Test is Windows only (of course).
        """
        for mklink_option, recycle_container, break_before_recycle in itertools.product(
            ('/j', '/d'), (False, True), (False, True)
        ):
            with self.subTest(mklink_option=mklink_option,
                              recycle_container=recycle_container,
                              break_before_recycle=break_before_recycle):
                self._test_broken_link_in_recycle_bin(
                    mklink_option, recycle_container, break_before_recycle)
        for mklink_option, shred in itertools.product(
            ('/j', '/d'), (False, True)
        ):
            with self.subTest(mklink_option=mklink_option, shred=shred,
                              outside_bin=True):
                self._test_broken_link_delete(mklink_option, shred)

    def test_delete_locked_file(self):
        """Unit test for delete_locked_file"""
        tests = ('regular', 'unicode-emdash-u\u2014', 'long' + 'x' * 100)
        for test in tests:
            with self.subTest(suffix=test):
                pathname = self.mkstemp(suffix=test)
                self.assertExists(pathname)
                logger.debug('delete_locked_file(%s) ', pathname)
                with open(pathname, 'rb'), mock.patch.object(
                        ctypes.windll.kernel32, 'MoveFileExW',
                        wraps=ctypes.windll.kernel32.MoveFileExW) as move_file:
                    with self.assertRaises(PermissionError) as locked:
                        os.remove(pathname)
                    self.assertEqual(locked.exception.winerror, 32)
                    if not shell.IsUserAnAdmin():
                        # pylint: disable-next=possibly-used-before-assignment
                        with self.assertRaises(WindowsError) as denied:
                            delete_locked_file(pathname)
                        self.assertEqual(denied.exception.errno, errno.EACCES)
                    else:
                        delete_locked_file(pathname)
                    move_file.assert_called_once_with(pathname, None, 4)
                self.assertExists(pathname)

    def test_delete_locked_file_errors(self):
        pathname = self.mkstemp()
        for error_code in (5, 32, 123):
            with self.subTest(winerror=error_code):
                error = ctypes.WinError(error_code)
                with mock.patch.object(
                        ctypes.windll.kernel32, 'MoveFileExW', return_value=0) as move_file, \
                        mock.patch('bleachbit.Windows.ctypes.WinError', return_value=error):
                    with self.assertRaises(OSError) as caught:
                        delete_locked_file(pathname)
                move_file.assert_called_once_with(pathname, None, 4)
                if isinstance(error, PermissionError):
                    self.assertEqual(caught.exception.errno, errno.EACCES)
                    self.assertEqual(caught.exception.filename, pathname)
                    self.assertIs(caught.exception.__cause__, error)
                else:
                    self.assertIs(caught.exception, error)
                self.assertExists(pathname)

    def test_delete_locked_file_missing(self):
        pathname = self.mkstemp()
        os.remove(pathname)
        with mock.patch.object(ctypes.windll.kernel32, 'MoveFileExW') as move_file:
            delete_locked_file(pathname)
        move_file.assert_not_called()

    # FileAttributeTagInfo of a plain directory
    _DIRECTORY_TAG_INFO = {'FileAttributes': 0x10, 'ReparseTag': 0}

    def test_delete_parent_lock_needed(self):
        """The lock is needed outside the profile and in low trust folders"""
        needed = Windows._delete_parent_lock_needed
        low_env = {'USERPROFILE': r'C:\Users\bleachbit',
                   'APPDATA': r'C:\Users\bleachbit\AppData\Roaming',
                   'LOCALAPPDATA': r'C:\Users\bleachbit\AppData\Local',
                   'TEMP': r'C:\Users\bleachbit\AppData\Local\Temp'}
        with mock.patch.dict(os.environ, low_env):
            # other users can plant a junction there, admin or not
            self.assertTrue(needed(r'C:\Windows\Temp\bleachbit-test-file'))
            self.assertTrue(needed(r'C:\ProgramData\Microsoft\WER\x'))
            local = r'C:\Users\bleachbit\AppData\Local'
            self.assertFalse(needed(local + r'\Temp\file'))
            self.assertFalse(needed(local + r'\Temp\Lower\file'))
            self.assertTrue(needed(local + r'\Temp\Low\file'))
            self.assertTrue(needed(local + r'\Temp\Low\a\b\file'))
            self.assertTrue(needed(
                r'C:\Users\bleachbit\AppData\LocalLow\Mozilla\file'))
            self.assertTrue(needed(local + r'\Packages\App_x\AC\Temp\file'))
            self.assertFalse(needed(local + r'\Microsoft\file'))
            inet = local + r'\Microsoft\Windows\INetCookies'
            self.assertTrue(needed(inet + r'\Low\file'))
            self.assertFalse(needed(inet + r'\file'))
            self.assertTrue(needed(
                local + r'\Microsoft\Windows\IECompatCache\Low\f'))
            self.assertTrue(needed(
                r'C:\Users\bleachbit\AppData\Roaming\Microsoft'
                r'\Windows\Cookies\Low\file'))
        # a TEMP on another drive must not hide the other folders
        with mock.patch.dict(os.environ, dict(low_env, TEMP=r'D:\Temp')):
            self.assertTrue(needed(
                r'C:\Users\bleachbit\AppData\LocalLow\Mozilla\file'))
            self.assertTrue(needed(r'D:\Temp\Low\file'))

    def test_low_trust_by_label(self):
        """A folder labeled Low is low trust whatever its name"""
        base = self.mkdtemp(prefix='bleachbit-label')
        if not Windows._path_in_user_profile(base):
            self.skipTest('temporary directory outside the profile')
        low = self.mkdir(os.path.join(base, 'low'))
        medium = self.mkdir(os.path.join(base, 'medium'))
        rc = subprocess.run(['icacls', low, '/setintegritylevel', 'Low'],
                            capture_output=True, check=False).returncode
        if rc:
            self.skipTest('icacls could not set the label')
        # The checks expand the names, so the files must exist
        self.mkdir(os.path.join(low, 'a'))
        low_file = self.write_file(os.path.join(low, 'a', 'file'))
        medium_file = self.write_file(os.path.join(medium, 'file'))
        self.assertLess(Windows._mandatory_label_rid(low), 0x2000)
        self.assertEqual(Windows._mandatory_label_rid(medium), 0x2000)
        with self.assertRaises(FileNotFoundError):
            Windows._mandatory_label_rid(os.path.join(base, 'missing'))
        self.assertTrue(Windows._path_in_low_trust_folder(low_file))
        self.assertFalse(Windows._path_in_low_trust_folder(medium_file))
        self.assertFalse(Windows.reboot_delete_allowed(low_file))
        self.assertTrue(Windows.reboot_delete_allowed(medium_file))
        # Asked again, the same answers
        self.assertTrue(Windows._path_in_low_trust_folder(low_file))
        self.assertFalse(Windows._path_in_low_trust_folder(medium_file))
        # A folder that was missing is checked again once it exists
        late_file = os.path.join(base, 'late', 'file')
        self.assertFalse(Windows._path_in_low_trust_folder(late_file))
        late = self.mkdir(os.path.join(base, 'late'))
        subprocess.run(['icacls', late, '/setintegritylevel', 'Low'],
                       capture_output=True, check=True)
        self.write_file(late_file)
        self.assertTrue(Windows._path_in_low_trust_folder(late_file))

    def test_low_trust_by_label_preserves_parent_spelling(self):
        """The label check must distinguish two literal NTFS names"""
        base = self.mkdtemp(prefix='bleachbit-label-spelling')
        if not Windows._path_in_user_profile(base):
            self.skipTest('temporary directory outside the profile')
        medium = self.mkdir(os.path.join(base, 'folder'))
        low = extended_path(self.mkdir(os.path.join(base, 'folder.')))
        self.addCleanup(os.rmdir, low)
        rc = subprocess.run(['icacls', low, '/setintegritylevel', 'Low'],
                            capture_output=True, check=False).returncode
        if rc:
            self.skipTest('icacls could not set the literal directory label')
        self.assertLess(Windows._mandatory_label_rid(low), 0x2000)
        self.assertEqual(Windows._mandatory_label_rid(medium), 0x2000)
        self.assertTrue(Windows.reboot_delete_allowed(
            os.path.join(medium, 'file')))
        self.assertTrue(Windows._delete_parent_lock_needed(
            os.path.join(low, 'file')))
        self.assertFalse(Windows.reboot_delete_allowed(
            os.path.join(low, 'file')))

    def test_path_in_user_profile_short_names(self):
        """A path spelled with 8.3 names is still inside the user profile"""
        profile = self.mkdtemp(prefix='bleachbit-profile-long-name')
        filename = os.path.join(profile, 'AppData', 'Local', 'Temp', 'file')
        os.makedirs(os.path.dirname(filename))
        common.touch_file(filename)
        buf = ctypes.create_unicode_buffer(32768)
        kernel32 = ctypes.windll.kernel32
        if not kernel32.GetShortPathNameW(profile, buf, len(buf)) \
                or buf.value == profile:
            self.skipTest('no 8.3 names on this volume')
        short_profile = buf.value
        short_file = os.path.join(
            short_profile, 'AppData', 'Local', 'Temp', 'file')
        outside = os.path.join(self.tempdir, 'outside-profile')
        for userprofile in (profile, short_profile):
            with self.subTest(userprofile=userprofile), \
                    mock.patch.dict(os.environ, {'USERPROFILE': userprofile}):
                self.assertTrue(Windows._path_in_user_profile(filename))
                self.assertTrue(Windows._path_in_user_profile(short_file))
                self.assertFalse(Windows._path_in_user_profile(outside))

    def test_path_for_comparison_past_max_path(self):
        """8.3 names past MAX_PATH are looked up through \\\\?\\"""
        parent = 'C:\\' + 'x' * 300
        with mock.patch('bleachbit.Windows.win32file.GetLongPathName',
                        return_value='\\\\?\\' + parent + '\\LongName') as get:
            self.assertEqual(os.path.normcase(parent + '\\LongName'),
                             Windows._path_for_comparison(parent + '\\LONGNA~1'))
        get.assert_called_once_with('\\\\?\\' + parent + '\\LONGNA~1')

    def test_delete_with_parent_lock_reuses_handle(self):
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        handle = mock.sentinel.handle
        delete_func = mock.Mock(return_value=mock.sentinel.deleted)
        with mock.patch('bleachbit.Windows._delete_parent_lock_needed', return_value=True), \
                mock.patch('bleachbit.Windows._delete_parent_directory', return_value=r'\\?\C:\Windows\Temp'), \
                mock.patch('bleachbit.Windows._check_delete_parent_path'), \
                mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle) as create_file, \
                mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandleEx',
                           return_value=self._DIRECTORY_TAG_INFO) as get_info, \
                mock.patch('bleachbit.Windows.win32file.CloseHandle') as close_handle:
            self.assertEqual(Windows.with_parent_lock(
                r'C:\Windows\Temp\one.tmp', delete_func, r'C:\Windows\Temp\one.tmp'), mock.sentinel.deleted)
            self.assertEqual(Windows.with_parent_lock(
                r'C:\Windows\Temp\two.tmp', delete_func, r'C:\Windows\Temp\two.tmp'), mock.sentinel.deleted)
            self.assertEqual(create_file.call_count, 1)
            # The reused handle is checked again
            self.assertEqual(get_info.call_count, 2)
            self.assertEqual(delete_func.call_count, 2)
            Windows._close_delete_parent_lock()
            close_handle.assert_called_once_with(handle)

    def test_lock_delete_parent_rechecks_changed_top(self):
        """A reused handle is checked against each new anchor or pin."""
        parent = r'C:\Temp\test'
        path = os.path.join(parent, 'file.tmp')
        first = FileUtilities.WalkTop(parent)
        first.ident = mock.sentinel.first_pin
        second = FileUtilities.WalkTop(parent)
        second.ident = mock.sentinel.second_pin
        handle = mock.sentinel.handle
        with mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle) as create_file, \
                mock.patch('bleachbit.Windows.win32file.CloseHandle'), \
                mock.patch('bleachbit.Windows._check_delete_parent'), \
                mock.patch('bleachbit.Windows._check_delete_parent_path') as check_path:
            try:
                Windows._lock_delete_parent(path)
                Windows._lock_delete_parent(path, first)
                Windows._lock_delete_parent(path, first)
                Windows._lock_delete_parent(path, second)
                self.assertEqual(create_file.call_count, 1)
                self.assertEqual(check_path.call_count, 3)
                for call, top in zip(check_path.call_args_list, (None, first, second)):
                    self.assertIs(call.args[2], top)
            finally:
                Windows._close_delete_parent_lock()

    def test_delete_with_parent_lock_closes_handle_on_delete_error(self):
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        handle = mock.sentinel.handle
        delete_func = mock.Mock(side_effect=RuntimeError('delete failed'))
        with mock.patch('bleachbit.Windows._delete_parent_lock_needed', return_value=True), \
                mock.patch('bleachbit.Windows._delete_parent_directory', return_value=r'\\?\C:\Windows\Temp'), \
                mock.patch('bleachbit.Windows._check_delete_parent_path'), \
                mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle), \
                mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandleEx',
                           return_value=self._DIRECTORY_TAG_INFO), \
                mock.patch('bleachbit.Windows.win32file.CloseHandle') as close_handle:
            with self.assertRaises(RuntimeError):
                Windows.with_parent_lock(
                    r'C:\Windows\Temp\one.tmp', delete_func, r'C:\Windows\Temp\one.tmp')
            close_handle.assert_called_once_with(handle)
            self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_close_delete_parent_lock_forgets_bad_handle(self):
        """A handle that fails to close does not make later closes fail"""
        handle = mock.sentinel.handle
        Windows._delete_parent_lock_handle = handle
        Windows._delete_parent_lock_key = r'\\?\c:\windows\temp'
        # pylint: disable-next=possibly-used-before-assignment
        error = pywintypes.error(6, 'CloseHandle', 'The handle is invalid.')
        with mock.patch('bleachbit.Windows.win32file.CloseHandle',
                        side_effect=error) as close_handle:
            with self.assertRaises(pywintypes.error):
                Windows._close_delete_parent_lock()
            self.assertIsNone(Windows._delete_parent_lock_handle)
            self.assertIsNone(Windows._delete_parent_lock_key)
            Windows._close_delete_parent_lock()
        close_handle.assert_called_once_with(handle)

    def test_lock_delete_parent_rejects_reparse_point(self):
        """The parent lock uses its handle to refuse a symlink or junction"""
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        handle = mock.sentinel.handle
        for tag in (0xA0000003, 0xA000000C):  # junction, symlink
            info = {'FileAttributes': 0x10 | Windows.FILE_ATTRIBUTE_REPARSE_POINT,
                    'ReparseTag': tag}
            with self.subTest(tag=hex(tag)), \
                    mock.patch('bleachbit.Windows._delete_parent_directory', return_value=r'\\?\C:\Windows\Temp'), \
                    mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle), \
                    mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandleEx',
                               return_value=info) as get_info, \
                    mock.patch('bleachbit.Windows.win32file.CloseHandle') as close_handle:
                with self.assertRaises(OSError):
                    Windows._lock_delete_parent(r'C:\Windows\Temp\one.tmp')
                self.assertIs(get_info.call_args.args[0], handle)
                close_handle.assert_called_once_with(handle)
                self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_lock_delete_parent_allows_cloud_placeholder(self):
        """A reparse point that is not a link, like OneDrive's, is locked"""
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        handle = mock.sentinel.handle
        info = {'FileAttributes': 0x10 | Windows.FILE_ATTRIBUTE_REPARSE_POINT,
                'ReparseTag': 0x9000601A}
        with mock.patch('bleachbit.Windows._delete_parent_directory', return_value=r'\\?\D:\OneDrive\Docs'), \
                mock.patch('bleachbit.Windows._check_delete_parent_path'), \
                mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle), \
                mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandleEx',
                           return_value=info), \
                mock.patch('bleachbit.Windows.win32file.CloseHandle') as close_handle:
            Windows._lock_delete_parent(r'D:\OneDrive\Docs\one.txt')
            self.assertIs(Windows._delete_parent_lock_handle, handle)
            Windows._close_delete_parent_lock()
            close_handle.assert_called_once_with(handle)

    def test_lock_delete_parent_tag_unsupported(self):
        """Without a tag, any reparse point is refused, other errors raise"""
        handle = mock.sentinel.handle
        reparse_dir = 0x10 | Windows.FILE_ATTRIBUTE_REPARSE_POINT
        for winerror, attrs, expected in ((50, 0x10, 'locked'),
                                          (50, reparse_dir, 'refused'),
                                          (5, 0x10, 'error')):
            Windows._delete_parent_lock_handle = None
            Windows._delete_parent_lock_key = None
            # pylint: disable-next=possibly-used-before-assignment
            error = pywintypes.error(
                winerror, 'GetFileInformationByHandleEx', 'error')
            # GetFileInformationByHandle() returns the attributes first
            basic_info = (attrs,) + (0,) * 9
            with self.subTest(winerror=winerror, attrs=hex(attrs)), \
                    mock.patch('bleachbit.Windows._delete_parent_directory', return_value=r'\\?\C:\Windows\Temp'), \
                    mock.patch('bleachbit.Windows._check_delete_parent_path'), \
                    mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle), \
                    mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandleEx',
                               side_effect=error), \
                    mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandle',
                               return_value=basic_info) as get_basic_info, \
                    mock.patch('bleachbit.Windows.win32file.CloseHandle'):
                if expected == 'locked':
                    Windows._lock_delete_parent(r'C:\Windows\Temp\one.tmp')
                    get_basic_info.assert_called_once_with(handle)
                    self.assertIs(Windows._delete_parent_lock_handle, handle)
                    Windows._close_delete_parent_lock()
                elif expected == 'refused':
                    with self.assertRaises(OSError) as cm:
                        Windows._lock_delete_parent(r'C:\Windows\Temp\one.tmp')
                    self.assertEqual(cm.exception.errno, errno.EACCES)
                    self.assertIsNone(Windows._delete_parent_lock_handle)
                else:
                    with self.assertRaises(pywintypes.error):
                        Windows._lock_delete_parent(r'C:\Windows\Temp\one.tmp')
                    get_basic_info.assert_not_called()
                    self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_lock_delete_parent_refuses_unlistable_parent(self):
        """A parent that cannot be listed is refused, not locked

        Opening it for its attributes alone would not take part in
        sharing checks, so the rename the lock exists to block would
        still work.
        """
        dirname = self.mkdtemp(prefix='bleachbit-lock-nolist')
        filename = self.write_file(os.path.join(dirname, 'f'))
        real_create = Windows.win32file.CreateFile
        calls = []

        def deny_listing(path, access, *args):
            calls.append(access)
            if access & 0x1:  # FILE_LIST_DIRECTORY
                # pylint: disable-next=possibly-used-before-assignment
                raise pywintypes.error(5, 'CreateFile', 'Access is denied.')
            return real_create(path, access, *args)
        Windows._close_delete_parent_lock()
        with mock.patch('bleachbit.Windows.win32file.CreateFile',
                        side_effect=deny_listing):
            with self.assertRaises(OSError):
                Windows._lock_delete_parent(filename)
        self.assertEqual(calls, [0x81])
        self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_lock_delete_parent_final_path_unsupported(self):
        """A file system without final paths is locked, not refused"""
        dirname = self.mkdtemp(prefix='bleachbit-lock-nofinal')
        filename = self.write_file(os.path.join(dirname, 'f'))
        Windows._close_delete_parent_lock()
        unsupported = Windows._FinalPathUnsupported(
            errno.EACCES, 'Cannot resolve: not supported here', filename)
        with mock.patch('bleachbit.Windows._final_path_by_handle',
                        side_effect=unsupported):
            Windows.with_parent_lock(filename, Windows.remove_file, filename)
        self.assertNotExists(filename)
        self.assertIsNone(Windows._delete_parent_lock_final)
        Windows._close_delete_parent_lock()

    def test_lock_delete_parent_blocks_rename(self):
        """The parent lock takes part in sharing and does not share delete"""
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        handle = mock.sentinel.handle
        with mock.patch('bleachbit.Windows._delete_parent_directory', return_value=r'\\?\C:\Windows\Temp'), \
                mock.patch('bleachbit.Windows._check_delete_parent_path'), \
                mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle) as create_file, \
                mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandleEx',
                           return_value=self._DIRECTORY_TAG_INFO), \
                mock.patch('bleachbit.Windows.win32file.CloseHandle'):
            Windows._lock_delete_parent(r'C:\Windows\Temp\one.tmp')
            Windows._close_delete_parent_lock()
        access, share = create_file.call_args.args[1:3]
        self.assertTrue(access & 0x1)  # FILE_LIST_DIRECTORY
        self.assertEqual(share, Windows.win32con.FILE_SHARE_READ |
                         Windows.win32con.FILE_SHARE_WRITE)

    def test_lock_delete_parent_blocks_rename_real(self):
        """The parent lock blocks renaming the parent but not entries in it"""
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        dirname = self.mkdtemp(prefix='bleachbit-parent-lock')
        filename = os.path.join(dirname, 'file')
        common.touch_file(filename)
        Windows._lock_delete_parent(filename)
        try:
            with self.assertRaises(PermissionError) as cm:
                os.rename(dirname, dirname + '.renamed')
            self.assertEqual(cm.exception.winerror, 32)
            os.rename(filename, filename + '.renamed')
            self.assertExists(filename + '.renamed')
        finally:
            Windows._close_delete_parent_lock()
        os.rename(dirname, dirname + '.renamed')
        self.assertExists(dirname + '.renamed')

    def test_lock_delete_parent_rechecks_reused_handle(self):
        """A reused parent lock is refused once the parent became a junction"""
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        handle = mock.sentinel.handle
        junction = {'FileAttributes': 0x10 | Windows.FILE_ATTRIBUTE_REPARSE_POINT,
                    'ReparseTag': 0xA0000003}
        delete_func = mock.Mock()
        with mock.patch('bleachbit.Windows._delete_parent_lock_needed', return_value=True), \
                mock.patch('bleachbit.Windows._delete_parent_directory', return_value=r'\\?\C:\Windows\Temp'), \
                mock.patch('bleachbit.Windows.win32file.CreateFile', return_value=handle), \
                mock.patch('bleachbit.Windows._check_delete_parent_path'), \
                mock.patch('bleachbit.Windows.win32file.GetFileInformationByHandleEx',
                           side_effect=[self._DIRECTORY_TAG_INFO, junction]), \
                mock.patch('bleachbit.Windows.win32file.CloseHandle') as close_handle:
            Windows.with_parent_lock(r'C:\Windows\Temp\one.tmp', delete_func)
            with self.assertRaises(OSError):
                Windows.with_parent_lock(
                    r'C:\Windows\Temp\two.tmp', delete_func)
            delete_func.assert_called_once_with()
            close_handle.assert_called_once_with(handle)
            self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_lock_delete_parent_refuses_ancestor_junction(self):
        """The parent lock refuses a parent behind a junction above it"""
        Windows._delete_parent_lock_handle = None
        Windows._delete_parent_lock_key = None
        base = self.mkdtemp(prefix='bleachbit-ancestor')
        target = os.path.join(base, 'target')
        os.makedirs(os.path.join(target, 'sub'))
        filename = os.path.join(target, 'sub', 'file')
        common.touch_file(filename)
        junction = os.path.join(base, 'a')
        self._create_win_junction(target, junction)
        through = os.path.join(junction, 'sub', 'file')
        allowed = ((filename, None), (filename, base), (filename, target),
                   (through, junction),
                   (through, os.path.join(junction, 'sub')))
        for pathname, top in allowed:
            with self.subTest(pathname=pathname, top=top):
                Windows._lock_delete_parent(pathname, top)
                self.assertIsNotNone(Windows._delete_parent_lock_handle)
                Windows._close_delete_parent_lock()
        refused = ((through, None), (through, base), (through, target))
        for pathname, top in refused:
            with self.subTest(pathname=pathname, top=top):
                with self.assertRaises(OSError) as cm:
                    Windows._lock_delete_parent(pathname, top)
                self.assertEqual(cm.exception.errno, errno.EACCES)
                self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_parent_check_distinguishes_case_only_names(self):
        """A case-only difference is accepted only if Windows resolves it as an alias."""
        expected = r'\\?\C:\base\Parent\sub'
        final = r'\\?\C:\base\parent\sub'
        path = r'C:\base\Parent\sub\file'
        handle = mock.sentinel.handle
        with mock.patch.object(Windows, '_expected_parent_path', return_value=expected), \
                mock.patch.object(Windows, '_final_path_by_handle', return_value=final), \
                mock.patch.object(Windows, '_final_path_at_path',
                                  return_value=r'\\?\C:\base\Parent') as resolve:
            with self.assertRaises(OSError) as cm:
                Windows._check_delete_parent_path(handle, path)
        self.assertEqual(cm.exception.errno, errno.EACCES)
        resolve.assert_called_once_with(
            r'\\?\C:\base\Parent', path, follow=False)

    def test_checked_paths_accept_case_aliases(self):
        """A case alias works only after locking the parent by that spelling."""
        base = self.mkdtemp()
        parent = self.mkdir(os.path.join(base, 'StoredParent'))
        original = self.write_file(os.path.join(parent, 'StoredFile'))
        alias = os.path.join(base, 'storedparent', 'storedfile')
        if not os.path.isfile(alias):
            self.skipTest('temporary directory does not support case aliases')
        Windows._lock_delete_parent(original, base)
        self.addCleanup(Windows._close_delete_parent_lock)
        original_lock = Windows._delete_parent_lock_handle
        with self.assertRaises(Windows.UnsafeDeletePathError) as cm:
            handle = Windows._open_leaf(alias, 0x80)
            Windows._kernel32_api().CloseHandle(handle)
        self.assertEqual(cm.exception.errno, errno.EACCES)
        Windows._lock_delete_parent(alias, base)
        self.assertIsNot(Windows._delete_parent_lock_handle, original_lock)
        handle = Windows._open_leaf(alias, 0x80)
        Windows._kernel32_api().CloseHandle(handle)

    def test_expected_parent_does_not_fold_case_when_selecting_top(self):
        """Only an exact path prefix can select the walk anchor."""
        path = r'C:\base\parent\sub\file'
        top = FileUtilities.WalkTop(r'C:\base\Parent')
        top.ident = r'\\?\D:\pinned'
        with mock.patch.object(Windows, 'untrusted_chain', return_value=False), \
                mock.patch.object(Windows, '_long_path', side_effect=lambda p, _: p), \
                mock.patch.object(Windows, '_final_path_at_path', return_value='\\\\?\\C:\\'):
            self.assertEqual(Windows._expected_parent_path(path, top),
                             r'\\?\C:\base\parent\sub')

    def test_expected_parent_path(self):
        """The expected parent has long names below the drive's final path"""
        dirname = self.mkdtemp(prefix='bleachbit-expected-parent')
        filename = os.path.join(dirname, 'file')
        common.touch_file(filename)
        # realpath() also resolves through GetFinalPathNameByHandle()
        expected = os.path.normcase(extended_path(os.path.realpath(dirname)))
        for top in (None, dirname, self.tempdir):
            with self.subTest(top=top):
                self.assertEqual(os.path.normcase(
                    Windows._expected_parent_path(filename, top)), expected)
        # 8.3 names, where the volume makes them
        buf = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetShortPathNameW(dirname, buf, len(buf)) \
                and buf.value != dirname:
            short = os.path.join(buf.value, 'file')
            self.assertEqual(os.path.normcase(
                Windows._expected_parent_path(short)), expected)

    def test_with_parent_lock_passes_top(self):
        """with_parent_lock() hands top to the lock"""
        with mock.patch('bleachbit.Windows._delete_parent_lock_needed',
                        return_value=True), \
                mock.patch('bleachbit.Windows._lock_delete_parent') as lock:
            Windows.with_parent_lock(r'C:\Windows\Temp\one.tmp', mock.Mock(),
                                     top=r'C:\Windows\Temp')
        lock.assert_called_once_with(r'C:\Windows\Temp\one.tmp',
                                     r'C:\Windows\Temp')

    def test_delete_passes_top_to_parent_lock(self):
        """delete() hands top to the parent lock"""
        dirname = self.mkdtemp(prefix='bleachbit-delete-top')
        filename = os.path.join(dirname, 'file')
        common.touch_file(filename)
        real_with_parent_lock = Windows.with_parent_lock
        tops = []

        def spy(pathname, func, *args, top=None, **kwargs):
            tops.append(top)
            return real_with_parent_lock(pathname, func, *args, top=top,
                                         **kwargs)
        with mock.patch('bleachbit.Windows.with_parent_lock', side_effect=spy):
            FileUtilities.delete(filename, top=dirname)
        self.assertNotExists(filename)
        self.assertEqual(tops, [dirname])

    def test_lock_parent_spelled_with_trailing_dot(self):
        """The lock takes the parent as spelled, not the sibling that Win32
        normalizes a trailing dot to"""
        import _winapi  # pylint: disable=import-outside-toplevel
        base = self.mkdtemp(prefix='bleachbit-dotted-parent')
        sibling = os.path.join(base, 'a')
        os.makedirs(sibling)
        victim = os.path.join(sibling, 'f')
        common.touch_file(victim)
        dotted = '\\\\?\\' + os.path.join(base, 'a.')
        try:
            _winapi.CreateJunction(sibling, dotted)
        except OSError as e:
            self.skipTest(f'cannot create a junction named a.: {e}')
        self.addCleanup(os.rmdir, dotted)
        pathname = os.path.join(base, 'a.', 'f')
        self.assertEqual(
            os.path.normcase(Windows._delete_parent_directory(pathname)),
            os.path.normcase(dotted))
        with self.assertRaises(OSError) as cm:
            Windows._lock_delete_parent(pathname)
        self.assertEqual(cm.exception.errno, errno.EACCES)
        self.assertIsNone(Windows._delete_parent_lock_handle)
        self.assertExists(victim)

    def test_open_for_overwrite_refuses_link(self):
        """open_for_overwrite() goes through the checked handle here too"""
        path = self.write_file('overwrite-target', b'keep')
        link = os.path.join(self.tempdir, 'overwrite-link')
        self._create_win_file_symlink(path, link)
        with self.assertRaises(OSError):
            FileUtilities.open_for_overwrite(link).close()
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), b'keep')
        with FileUtilities.open_for_overwrite(path) as f:
            f.write('new')
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), b'new')

    def test_open_nofollow_fd(self):
        """open_nofollow_fd() opens a file but never a link"""
        path = self.write_file('nofollow', b'hello')
        fd = Windows.open_nofollow_fd(path, os.O_RDWR)
        try:
            os.ftruncate(fd, 0)
        finally:
            os.close(fd)
        self.assertEqual(os.path.getsize(path), 0)
        for data in (b'ab', b'cd'):
            fd = Windows.open_nofollow_fd(path, os.O_WRONLY | os.O_APPEND)
            os.write(fd, data)
            os.close(fd)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), b'abcd')
        new = os.path.join(self.tempdir, 'nofollow-new')
        os.close(Windows.open_nofollow_fd(
            new, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        self.assertExists(new)
        with self.assertRaises(FileExistsError):
            Windows.open_nofollow_fd(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with self.assertRaises(FileNotFoundError):
            Windows.open_nofollow_fd(
                os.path.join(self.tempdir, 'nofollow-missing'), os.O_RDWR)
        link = os.path.join(self.tempdir, 'nofollow-link')
        self._create_win_file_symlink(path, link)
        with self.assertRaises(OSError) as cm:
            Windows.open_nofollow_fd(link, os.O_RDWR | os.O_TRUNC)
        self.assertEqual(cm.exception.errno, errno.EACCES)
        self.assertFalse(FileUtilities._truncate_locked_file(link))
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), b'abcd')

    def test_directory_final_path(self):
        """directory_final_path() names a directory, not a junction"""
        target = self.mkdtemp(prefix='bleachbit-final-target')
        expected = os.path.normcase(extended_path(os.path.realpath(target)))
        self.assertEqual(os.path.normcase(
            Windows.directory_final_path(target)), expected)
        filename = os.path.join(target, 'file')
        common.touch_file(filename)
        self.assertIsNone(Windows.directory_final_path(filename))
        self.assertIsNone(Windows.directory_final_path(
            os.path.join(target, 'missing')))
        junction = os.path.join(self.tempdir, 'final-junction')
        self._create_win_junction(target, junction)
        self.assertIsNone(Windows.directory_final_path(junction))
        self.assertEqual(os.path.normcase(
            Windows.directory_final_path(junction, follow=True)), expected)
        self.assertIsNone(FileUtilities.pin_top(junction))
        pinned = FileUtilities.pin_top(target)
        self.assertEqual(pinned, target)
        self.assertEqual(os.path.normcase(pinned.ident), expected)

    def test_lock_delete_parent_refuses_replaced_top(self):
        """A pinned top swapped for a junction fails the parent path check"""
        base = self.mkdtemp(prefix='bleachbit-replaced-top')
        top = os.path.join(base, 'top')
        os.makedirs(os.path.join(top, 'sub'))
        target = os.path.join(base, 'target')
        os.makedirs(os.path.join(target, 'sub'))
        common.touch_file(os.path.join(target, 'sub', 'file'))
        pathname = os.path.join(top, 'sub', 'file')
        pinned = FileUtilities.pin_top(top)
        common.touch_file(pathname)
        Windows._lock_delete_parent(pathname, pinned)
        self.assertIsNotNone(Windows._delete_parent_lock_handle)
        Windows._close_delete_parent_lock()
        os.rename(top, os.path.join(base, 'moved'))
        self._create_win_junction(target, top)
        with self.assertRaises(OSError) as cm:
            Windows._lock_delete_parent(pathname, pinned)
        self.assertEqual(cm.exception.errno, errno.EACCES)
        self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_untrusted_chain_pins(self):
        """Where another process may plant a junction, a pinned directory
        is not followed and the lock anchors at the drive"""
        base = self.mkdtemp(prefix='bleachbit-untrusted-chain')
        target = os.path.join(base, 'target')
        os.makedirs(os.path.join(target, 'sub'))
        common.touch_file(os.path.join(target, 'sub', 'file'))
        junction = os.path.join(base, 'junction')
        self._create_win_junction(target, junction)
        pathname = os.path.join(junction, 'sub', 'file')
        with mock.patch('bleachbit.Windows.untrusted_chain',
                        return_value=False):
            pinned = FileUtilities.pin_home_top(junction)
            self.assertIsNotNone(pinned)
            # The user's own junction: the lock agrees with where it leads
            self.assertEqual(
                os.path.normcase(
                    Windows._expected_parent_path(pathname, pinned)),
                os.path.normcase(extended_path(
                    os.path.realpath(os.path.dirname(pathname)))))
        with mock.patch('bleachbit.Windows.untrusted_chain',
                        return_value=True):
            self.assertIsNone(FileUtilities.pin_home_top(junction))
            self.assertIsNone(FileUtilities.pin_system_top(junction))
            self.assertIsNotNone(FileUtilities.pin_home_top(target))
            # A pin taken before: the path as spelled from the drive
            literal = Windows._long_path(
                extended_path(os.path.dirname(pathname)), pathname)
            self.assertEqual(
                os.path.normcase(
                    Windows._expected_parent_path(pathname, pinned)),
                os.path.normcase(literal))
            with self.assertRaises(OSError) as cm:
                Windows._lock_delete_parent(pathname, pinned)
            self.assertEqual(cm.exception.errno, errno.EACCES)
            self.assertIsNone(Windows._delete_parent_lock_handle)

    def test_check_below_replaced_top(self):
        """check_below() refuses a pinned top swapped for a junction"""
        base = self.mkdtemp(prefix='bleachbit-check-below-top')
        top = os.path.join(base, 'top')
        os.makedirs(top)
        pinned = FileUtilities.pin_top(top)
        FileUtilities.check_below(pinned, os.path.join(top, 'file'))
        os.rename(top, os.path.join(base, 'moved'))
        target = os.path.join(base, 'target')
        os.makedirs(target)
        self._create_win_junction(target, top)
        with self.assertRaises(OSError) as cm:
            FileUtilities.check_below(pinned, os.path.join(top, 'file'))
        self.assertEqual(cm.exception.errno, errno.EACCES)

    def test_directory_final_path_unsupported(self):
        """Without a final path the directory is pinned by its spelling"""
        dirname = self.mkdtemp(prefix='bleachbit-final-unsupported')
        unsupported = Windows._FinalPathUnsupported(
            errno.EINVAL, 'unsupported', dirname)
        with mock.patch('bleachbit.Windows._final_path_by_handle',
                        side_effect=unsupported):
            self.assertEqual(
                os.path.normcase(Windows.directory_final_path(dirname)),
                os.path.normcase(extended_path(dirname)))

    def test_clear_readonly_only_attribute(self):
        """Read-only as the only attribute is cleared too"""
        filename = self.write_file(os.path.join(self.mkdtemp(), 'ro'))
        # pylint: disable-next=possibly-used-before-assignment
        win32api.SetFileAttributes(filename, win32con.FILE_ATTRIBUTE_READONLY)
        # pylint: disable-next=protected-access
        handle = Windows._open_leaf(filename, 0x100)  # FILE_WRITE_ATTRIBUTES
        try:
            self.assertTrue(Windows.clear_readonly(handle, filename))
            self.assertFalse(Windows.clear_readonly(handle, filename))
        finally:
            # pylint: disable-next=protected-access
            Windows._kernel32_api().CloseHandle(handle)
        self.assertEqual(win32api.GetFileAttributes(filename),
                         win32con.FILE_ATTRIBUTE_NORMAL)

    def test_remove_readonly_refuses_unchecked_retry(self):
        """Do not clear read-only if the retry handle fails validation"""
        filename = self.write_file('readonly')
        os.chmod(filename, stat.S_IREAD)
        self.addCleanup(os.chmod, filename, stat.S_IREAD | stat.S_IWRITE)
        refused = OSError(errno.EACCES, 'Refusing unchecked leaf', filename)
        self.addCleanup(Windows._close_delete_parent_lock)
        Windows._lock_delete_parent(filename)
        with mock.patch.object(Windows, 'check_leaf_handle',
                               side_effect=[None, refused]) as check:
            with self.assertRaises(OSError) as cm:
                Windows.remove_file(filename)
        self.assertIs(cm.exception, refused)
        self.assertEqual(check.call_count, 2)
        self.assertTrue(win32api.GetFileAttributes(filename) &
                        win32con.FILE_ATTRIBUTE_READONLY)

    def test_remove_file(self):
        """remove_file() deletes files, links and empty directories"""
        dirname = self.mkdtemp(prefix='bleachbit-remove-file')
        filename = self.write_file(os.path.join(dirname, 'f'))
        Windows.remove_file(filename)
        self.assertNotExists(filename)
        sub = os.path.join(dirname, 'sub')
        os.mkdir(sub)
        inside = os.path.join(sub, 'x')
        common.touch_file(inside)
        with self.assertRaises(OSError) as cm:
            Windows.remove_file(sub)
        self.assertEqual(cm.exception.winerror, 145)
        Windows.remove_file(inside)
        Windows.remove_file(sub)
        self.assertNotExists(sub)
        target = self.mkdtemp(prefix='bleachbit-remove-target')
        keep = os.path.join(target, 'keep')
        common.touch_file(keep)
        junction = os.path.join(dirname, 'j')
        self._create_win_junction(target, junction)
        Windows.remove_file(junction)
        self.assertNotLExists(junction)
        self.assertExists(keep)
        # A handle with delete sharing keeps the file, not its name
        shared = self.write_file(os.path.join(dirname, 'shared'))
        shared_dir = os.path.dirname(shared)
        handle = Windows.win32file.CreateFile(
            shared, Windows.win32con.GENERIC_READ,
            Windows.win32con.FILE_SHARE_READ |
            Windows.win32con.FILE_SHARE_WRITE |
            Windows.win32con.FILE_SHARE_DELETE, None,
            Windows.win32con.OPEN_EXISTING, 0, None)
        try:
            Windows.remove_file(shared)
            self.assertNotExists(shared)
            self.assertEqual(
                [n for n in os.listdir(shared_dir) if n == 'shared'], [])
        finally:
            handle.Close()
        held = self.write_file(os.path.join(dirname, 'held'))
        with open(held, 'rb'):
            with self.assertRaises(PermissionError) as cm:
                Windows.remove_file(held)
        self.assertEqual(cm.exception.winerror, 32)
        renamed = os.path.join(dirname, 'renamed')
        Windows.rename_in_place(held, renamed)
        self.assertNotExists(held)
        self.assertExists(renamed)

    def test_rename_in_place_utf16_path(self):
        """Checked renames support supplementary characters in the path"""
        parent = os.path.join(self.mkdtemp(), '\U0001f642\U0001f642')
        os.mkdir(parent)
        src = self.write_file(os.path.join(parent, 'before'))
        dst = os.path.join(parent, 'after')
        Windows._lock_delete_parent(src)
        self.addCleanup(Windows._close_delete_parent_lock)
        Windows.rename_in_place(src, dst)
        self.assertNotExists(src)
        self.assertExists(dst)

    def test_leaf_check_short_name(self):
        """Under the lock a leaf named by its 8.3 name is still itself

        Only the leaf is spelled short: a short parent would not match
        the lock key, and the check would not run at all.
        """
        dirname = self.mkdtemp(prefix='bleachbit-leaf-short')
        filename = self.write_file(os.path.join(dirname, 'longleafname.txt'))
        buf = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetShortPathNameW(
                filename, buf, len(buf)) or buf.value == filename:
            self.skipTest('no 8.3 names on this volume')
        short_leaf = os.path.join(dirname, os.path.basename(buf.value))
        Windows._lock_delete_parent(filename)
        try:
            handle = Windows._open_leaf(short_leaf, 0x80)
            Windows._kernel32_api().CloseHandle(handle)
        finally:
            Windows._close_delete_parent_lock()

    def test_checked_handles_refuse_replaced_parent(self):
        """Under the lock a parent turned into a junction is refused"""
        base = self.mkdtemp(prefix='bleachbit-lock-swap')
        parent = os.path.join(base, 'parent')
        os.mkdir(parent)
        target = os.path.join(base, 'target')
        os.mkdir(target)
        victim = self.write_file(os.path.join(target, 'victim'), b'victim')
        pathname = os.path.join(parent, 'victim')
        common.touch_file(pathname)
        Windows._lock_delete_parent(pathname, base)
        try:
            Windows.remove_file(pathname)
            self.assertNotExists(pathname)
            # the lock stops a rename of the parent, not this
            self._set_mount_point(parent, target)
            self.assertExists(pathname)
            calls = (lambda: Windows.remove_file(pathname),
                     lambda: Windows.rename_in_place(
                         pathname, os.path.join(parent, 'moved')),
                     lambda: Windows.open_nofollow_fd(
                         pathname, os.O_RDWR | os.O_TRUNC))
            for call in calls:
                with self.assertRaises(OSError) as cm:
                    call()
                self.assertEqual(cm.exception.errno, errno.EACCES)
            with open(victim, 'rb') as f:
                self.assertEqual(f.read(), b'victim')
        finally:
            Windows._close_delete_parent_lock()

    def test_delete_registry_key(self):
        """Unit test for delete_registry_key"""
        # (return value, key, really_delete)
        tests = ((False, 'HKCU\\Software\\BleachBit\\DoesNotExist', False, ),
                 (False, 'HKCU\\Software\\BleachBit\\DoesNotExist', True, ),
                 (True, 'HKCU\\Software\\BleachBit\\DeleteThisKey', False, ),
                 (True, 'HKCU\\Software\\BleachBit\\DeleteThisKey', True, ), )

        # create a nested key
        key = 'Software\\BleachBit\\DeleteThisKey'
        subkey = key + '\\AndThisKey'
        # pylint: disable-next=possibly-used-before-assignment
        hkey = winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey)
        hkey.Close()

        # test
        for test in tests:
            rc = test[0]
            key = test[1]
            really_delete = test[2]
            return_value = delete_registry_key(key, really_delete)
            self.assertEqual(rc, return_value)
            if really_delete:
                self.assertFalse(detect_registry_key(key))

        # Test Unicode key.  In BleachBit 0.7.3 this scenario would lead to
        # the error (bug 537109)
        # UnicodeDecodeError: 'ascii' codec can't decode byte 0xc3 in position
        # 11: ordinal not in range(128)
        key = r'Software\\BleachBit\\DeleteThisKey'
        hkey = winreg.CreateKey(
            winreg.HKEY_CURRENT_USER, key + r'\\AndThisKey-Ö')
        hkey.Close()
        return_value = delete_registry_key('HKCU\\' + key, True)
        self.assertTrue(return_value)
        return_value = delete_registry_key('HKCU\\' + key, True)
        self.assertFalse(return_value)

    def test_delete_registry_key_access_denied(self):
        """Access denied opening the key is reported in preview and clean"""
        denied = PermissionError(13, 'Access is denied', None, 5)
        with mock.patch('bleachbit.Windows.winreg.OpenKey', side_effect=denied):
            for really_delete in (False, True):
                with self.subTest(really_delete=really_delete):
                    with self.assertRaises(OSError) as cm:
                        delete_registry_key(
                            'HKCU\\Software\\BleachBit\\Denied', really_delete)
                    self.assertEqual('Access denied in delete_registry_key()',
                                     cm.exception.strerror)

    def test_delete_updates(self):
        """Unit test for delete_updates

        As a preview, this does not modify services or delete files.
        """
        if not shell.IsUserAnAdmin():
            # It should return None without doing any work.
            for _ in delete_updates():
                pass
            return

        counter = 0
        for cmd in delete_updates():
            counter += 1
            self.assertIsInstance(cmd, (Delete, Function))
        logger.debug('delete_updates() returned %s commands', f'{counter:,}')

    def test_delete_updates_closed_between_stops(self):
        """Closing between the stops restarts the cascaded dependents"""
        sdist_dir = os.path.expandvars(r'%windir%\SoftwareDistribution')
        sdist_file = os.path.join(sdist_dir, 'foo')

        def children_in_directory(top, _list_directories):
            return iter([sdist_file] if top == sdist_dir else [])

        with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin', return_value=True), \
                mock.patch('bleachbit.Windows.is_service_running', return_value=True), \
                mock.patch('bleachbit.Windows.get_running_dependent_services',
                           side_effect=lambda s: ['appidsvc'] if s == 'cryptsvc' else []), \
                mock.patch('bleachbit.Windows.os.path.exists', return_value=True), \
                mock.patch('bleachbit.FileUtilities.children_in_directory',
                           side_effect=children_in_directory), \
                mock.patch('bleachbit.Windows.run_net_service_command',
                           return_value=0) as mock_net:
            commands = delete_updates()
            for cmd in commands:
                if isinstance(cmd, Function):
                    list(cmd.execute(True))
                # stopping cryptsvc took appidsvc down before its own stop
                if mock.call('cryptsvc', False) in mock_net.call_args_list:
                    break
            commands.close()
        started = [call.args[0] for call in mock_net.call_args_list
                   if call.args[1]]
        self.assertEqual(
            ['wuauserv', 'cryptsvc', 'bits', 'msiserver', 'appidsvc'], started)

    def test_delete_updates_closed_early(self):
        """Closing delete_updates() early restarts the services it stopped"""
        sdist_dir = os.path.expandvars(r'%windir%\SoftwareDistribution')
        sdist_file = os.path.join(sdist_dir, 'foo')

        def children_in_directory(top, _list_directories):
            return iter([sdist_file] if top == sdist_dir else [])

        with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin', return_value=True), \
                mock.patch('bleachbit.Windows.is_service_running', return_value=True), \
                mock.patch('bleachbit.Windows.get_running_dependent_services',
                           side_effect=lambda s: ['appidsvc'] if s == 'cryptsvc' else []), \
                mock.patch('bleachbit.Windows.os.path.exists', return_value=True), \
                mock.patch('bleachbit.FileUtilities.children_in_directory',
                           side_effect=children_in_directory), \
                mock.patch('bleachbit.Windows.run_net_service_command',
                           return_value=0) as mock_net:
            commands = delete_updates()
            for cmd in commands:
                if isinstance(cmd, Function):
                    # the mocked stop
                    list(cmd.execute(True))
                elif cmd.path == sdist_file:
                    break
            commands.close()
        started = [call.args[0] for call in mock_net.call_args_list
                   if call.args[1]]
        self.assertEqual(
            ['wuauserv', 'cryptsvc', 'bits', 'msiserver', 'appidsvc'], started)

    def test_delete_updates_pending_service(self):
        """A pending service skips SoftwareDistribution instead of raising"""
        stop_pending = (0x20, 3, 0, 0, 0, 0, 0)
        with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin', return_value=True), \
                mock.patch('win32serviceutil.QueryServiceStatus',
                           return_value=stop_pending), \
                mock.patch('bleachbit.Windows.run_net_service_command') as mock_net:
            with self.assertLogs('bleachbit.Windows', level='WARNING'):
                commands = list(delete_updates())
        mock_net.assert_not_called()
        self.assertFalse(any(isinstance(cmd, Function) for cmd in commands))

    def test_get_running_dependent_services(self):
        """Unit test for get_running_dependent_services()"""
        # SERVICE_ENUMERATE_DEPENDENTS on RpcSs needs an elevated token
        self.skipUnlessAdmin()
        # Many services depend on RPC, which is always running
        dependents = get_running_dependent_services('rpcss')
        self.assertGreater(len(dependents), 0)
        for dependent in dependents:
            self.assertIsInstance(dependent, str)

    def test_is_service_running(self):
        """Unit test for is_service_running()"""
        # RPC is always running.
        self.assertTrue(is_service_running('rpcss'))
        # Windows Update is sometimes running.
        self.assertIsInstance(is_service_running('wuauserv'), bool)
        # Non-existent service should raise an error.
        # pylint: disable-next=possibly-used-before-assignment
        with self.assertRaises(pywintypes.error):
            is_service_running('does_not_exist')
        # None should raise an error.
        with self.assertRaises(AssertionError):
            is_service_running(None)

    def test_is_ots_elevation_without_flag_returns_false(self):
        """Without --uac-sid-token, is_ots_elevation() returns False"""
        argv = ['bleachbit.exe', '--gui']
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            self.assertFalse(is_ots_elevation())

    def test_is_ots_elevation_false_when_tokens_match(self):
        """If current token matches parent token, there is no elevation"""
        parent_token = 'ABCDEFGH'
        argv = ['bleachbit.exe', '--gui', '--uac-sid-token', parent_token]
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            with mock.patch('bleachbit.Windows.get_sid_token_48', return_value=parent_token):
                self.assertFalse(is_ots_elevation())

    def test_is_ots_elevation_true_when_tokens_differ(self):
        """If current token differs from parent token, elevation is detected"""
        parent_token = 'ABCDEFGH'
        argv = ['bleachbit.exe', '--gui', '--uac-sid-token', parent_token]
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            with mock.patch('bleachbit.Windows.get_sid_token_48', return_value='DIFFERNT'):
                self.assertTrue(is_ots_elevation())

    def test_is_ots_elevation_ignores_flag_without_value(self):
        """A trailing --uac-sid-token without value should not crash and returns False"""
        argv = ['bleachbit.exe', '--gui', '--uac-sid-token']
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            self.assertFalse(is_ots_elevation())

    def test_is_ots_elevation_returns_false_on_get_sid_error(self):
        """If get_sid_token_48() raises, is_ots_elevation() falls back to False"""
        parent_token = 'ABCDEFGH'
        argv = ['bleachbit.exe', '--gui', '--uac-sid-token', parent_token]
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            with mock.patch('bleachbit.Windows.get_sid_token_48', side_effect=RuntimeError('error')):
                self.assertFalse(is_ots_elevation())

    def test_add_command_line_parameters_omits_duplicate_gui(self):
        """UAC parameters already include --gui, so do not append it again."""
        argv = ['bleachbit.exe', '--gui', '--exit']
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            self.assertEqual(
                '--gui --no-uac --exit',
                _add_command_line_parameters(['--gui', '--no-uac']))

    def test_add_command_line_parameters_context_menu_omits_duplicate_gui(self):
        """Context-menu UAC parameters keep the quoted path but skip --gui."""
        file_to_shred = r'C:\Users\test user\AppData\Local\Temp\delete me.txt'
        argv = [
            'bleachbit.exe',
            '--gui',
            '--no-delete-confirmation',
            '--context-menu',
            file_to_shred,
        ]
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            self.assertEqual(
                '--gui --no-uac --no-delete-confirmation --context-menu '
                f'"{file_to_shred}"',
                _add_command_line_parameters(['--gui', '--no-uac']))

    def test_elevate_privileges_omits_duplicate_gui(self):
        """The elevated UAC command line should contain --gui only once."""
        argv = ['bleachbit.exe', '--gui', '--exit']
        with mock.patch('bleachbit.Windows.sys.argv', argv):
            with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin', return_value=False):
                with mock.patch('bleachbit.Windows.path_on_network', return_value=False):
                    with mock.patch('bleachbit.Windows.get_sid_token_48', return_value='ABCDEFGH'):
                        with mock.patch(
                                'bleachbit.Windows.shell.ShellExecuteEx',
                                return_value={'hProcess': object()}) as shell_exec:
                            self.assertTrue(elevate_privileges(True))

        parameters = shell_exec.call_args.kwargs['lpParameters']
        self.assertEqual(1, parameters.split().count('--gui'))
        self.assertIn('--exit', parameters)

    def test_elevate_privileges_error(self):
        """A failed UAC elevation continues without elevation"""
        for winerror in (1223, 5, 1062):
            error = pywintypes.error(winerror, 'ShellExecuteEx', 'error')
            with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin', return_value=False), \
                    mock.patch('bleachbit.Windows.path_on_network', return_value=False), \
                    mock.patch('bleachbit.Windows.get_sid_token_48', return_value='ABCDEFGH'), \
                    mock.patch('bleachbit.Windows.shell.ShellExecuteEx', side_effect=error):
                self.assertFalse(elevate_privileges(True), winerror)

    def test_instance_checkout_identity(self):
        """A shared interpreter must not merge independent source trees."""
        suffix = Windows._checkout_suffix()
        self.assertTrue(suffix)
        self.assertTrue(Windows.INSTANCE_PROP.endswith(suffix))
        mutex = Windows._instance_mutex_name(self.tempdir, 0x2000)
        self.assertTrue(mutex.endswith(suffix))
        package = bleachbit.bleachbit_package_path
        with mock.patch.object(bleachbit, 'bleachbit_package_path',
                               os.path.join(package, '.').swapcase()):
            self.assertEqual(Windows._checkout_suffix(), suffix)
        with mock.patch.object(bleachbit, 'bleachbit_package_path', self.tempdir):
            self.assertNotEqual(Windows._checkout_suffix(), suffix)
        with mock.patch.object(Windows.sys, 'frozen', True, create=True):
            self.assertEqual(Windows._checkout_suffix(), '')

    def test_find_instance_window(self):
        """Only a visible, marked GDK window of the same kind of instance counts"""
        own_pid = os.getpid()
        gdk = Windows.GDK_TOPLEVEL_CLASS
        windows = {
            1: ('Other', True, True, 200),
            2: (gdk, False, True, 200),
            3: (gdk, True, False, 200),
            4: (gdk, True, True, own_pid),
            5: (gdk, True, True, 100),
            6: (gdk, True, True, 100),
            7: None,
            8: (gdk, True, True, 200),
        }

        def get_class_name(hwnd):
            if windows[hwnd] is None:
                raise pywintypes.error(1400, 'GetClassName', 'closed')
            return windows[hwnd][0]

        def get_prop(hwnd, name):
            return 1 if name == Windows.INSTANCE_PROP and windows[hwnd][2] \
                else None

        def enum_windows(callback, extra):
            for hwnd in windows:
                callback(hwnd, extra)

        with mock.patch('bleachbit.Windows.win32gui.EnumWindows', enum_windows), \
                mock.patch('bleachbit.Windows.win32gui.GetClassName', get_class_name), \
                mock.patch('bleachbit.Windows.win32gui.IsWindowVisible',
                           lambda hwnd: windows[hwnd][1]), \
                mock.patch.object(Windows._user32, 'GetPropW', get_prop), \
                mock.patch('bleachbit.Windows.win32process.GetWindowThreadProcessId',
                           lambda hwnd: (0, windows[hwnd][3])), \
                mock.patch('bleachbit.Windows._is_same_instance',
                           side_effect=lambda pid, *_args: pid == 200) as check:
            self.assertEqual(Windows.find_instance_window(), 8)
            self.assertEqual([c.args[0] for c in check.call_args_list],
                             [100, 200])
            self.assertEqual(
                check.call_args.args[3], Windows._instance_level())
            windows.pop(8)
            self.assertIsNone(Windows.find_instance_window())
        error = pywintypes.error(5, 'OpenProcessToken', 'Access is denied.')
        with mock.patch('bleachbit.Windows._current_user_sid',
                        side_effect=error):
            self.assertIsNone(Windows.find_instance_window())

    def test_mark_instance_window(self):
        """The mark goes on the window and comes off when it unrealizes"""
        window = mock.Mock()
        with mock.patch('bleachbit.Windows._get_window_handle',
                        return_value=1234), \
                mock.patch.object(Windows._user32, 'SetPropW',
                                  return_value=1) as set_prop, \
                mock.patch.object(Windows._user32, 'RemovePropW') as remove_prop:
            Windows.mark_instance_window(window)
            set_prop.assert_called_once_with(1234, Windows.INSTANCE_PROP, 1)
            signal, handler = window.connect.call_args.args
            self.assertEqual(signal, 'unrealize')
            remove_prop.assert_not_called()
            handler(window)
            remove_prop.assert_called_once_with(1234, Windows.INSTANCE_PROP)
        window.reset_mock()
        with mock.patch('bleachbit.Windows._get_window_handle',
                        return_value=None), \
                mock.patch.object(Windows._user32, 'SetPropW') as set_prop:
            Windows.mark_instance_window(window)
        set_prop.assert_not_called()
        window.connect.assert_not_called()

    def test_process_folder(self):
        """The normal and the console exe are one instance, another copy is not"""
        folders = []
        for path in (r'C:\Program Files\BleachBit\bleachbit.exe',
                     r'c:\program files\bleachbit\bleachbit_console.exe',
                     r'C:\BleachBit-Portable\bleachbit.exe'):
            def query(_process, _flags, buf, _size, path=path):
                buf.value = path
                return 1
            with mock.patch.object(Windows._kernel32,
                                   'QueryFullProcessImageNameW', query):
                folders.append(Windows._process_folder(0))
        self.assertEqual(folders[0], folders[1])
        self.assertNotEqual(folders[0], folders[2])

    def test_is_same_instance(self):
        """The current process counts only with its own folder, user and level"""
        import win32security  # pylint: disable=import-outside-toplevel
        folder = Windows._process_folder(win32api.GetCurrentProcess())
        self.assertTrue(os.path.isabs(folder))
        sid = Windows._current_user_sid()
        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
        try:
            level = Windows._integrity_level(token)
        finally:
            win32api.CloseHandle(token)
        pid = os.getpid()
        self.assertTrue(Windows._is_same_instance(pid, folder, sid, level))
        for other in (level - 0x1000, level + 0x1000):
            self.assertFalse(
                Windows._is_same_instance(pid, folder, sid, other))
        self.assertFalse(Windows._is_same_instance(
            pid, folder + 'x', sid, level))
        system = win32security.CreateWellKnownSid(
            win32security.WinLocalSystemSid)
        self.assertFalse(
            Windows._is_same_instance(pid, folder, system, level))
        # PID 0 is the idle process
        self.assertFalse(Windows._is_same_instance(0, folder, sid, level))

    def test_instance_level(self):
        """An administrator hands over to no window below High"""
        for level, admin, expected in ((0x1000, False, 0x1000),
                                       (0x2000, False, 0x2000),
                                       (0x2000, True, 0x3000),
                                       (0x3000, True, 0x3000)):
            with mock.patch('bleachbit.Windows._integrity_level',
                            return_value=level), \
                    mock.patch('bleachbit.Windows.shell.IsUserAnAdmin',
                               return_value=admin):
                self.assertEqual(Windows._instance_level(), expected)

    def test_activate_window(self):
        """Only a minimized window is restored, a closed one is reported"""
        for iconic in (True, False):
            with mock.patch('bleachbit.Windows.win32gui.IsIconic',
                            return_value=iconic), \
                    mock.patch('bleachbit.Windows.win32gui.IsWindow',
                               return_value=iconic), \
                    mock.patch.object(Windows._user32, 'ShowWindowAsync') as show, \
                    mock.patch.object(Windows._user32, 'SetForegroundWindow',
                                      return_value=0) as focus:
                self.assertEqual(Windows.activate_window(1234), iconic)
            if iconic:
                show.assert_called_once_with(
                    1234, Windows.win32con.SW_RESTORE)
            else:
                show.assert_not_called()
            focus.assert_called_once_with(1234)

    @staticmethod
    def _create_mutex(name, sddl):
        """Create a mutex with this security and return its handle or None"""
        import win32security  # pylint: disable=import-outside-toplevel
        descriptor = ctypes.create_string_buffer(bytes(
            win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                sddl, win32security.SDDL_REVISION_1)))
        attributes = Windows._SecurityAttributes(
            ctypes.sizeof(Windows._SecurityAttributes),
            ctypes.addressof(descriptor), False)
        return Windows._instance_api().CreateMutexW(
            ctypes.byref(attributes), False, name)

    def test_claim_instance(self):
        """The claim outlives its creator while another launch holds it"""
        folder = f'claim-test-{os.getpid()}'
        wait = Windows._instance_api().WaitForSingleObject
        claimed = threading.Event()
        release = threading.Event()
        first = []

        def hold():
            first.append(Windows._claim_instance(folder))
            claimed.set()
            release.wait(10)

        thread = threading.Thread(target=hold)
        thread.start()
        handles = []
        try:
            self.assertTrue(claimed.wait(10))
            self.assertIsNotNone(first[0])
            handles.append(first[0][0])
            self.assertTrue(first[0][1])
            second = Windows._claim_instance(folder)
            self.assertIsNotNone(second)
            handles.append(second[0])
            self.assertFalse(second[1])
            self.assertEqual(wait(second[0], 0), Windows._WAIT_TIMEOUT)
            # The first instance exits, the second one takes over
            release.set()
            thread.join(10)
            win32api.CloseHandle(handles.pop(0))
            # WAIT_ABANDONED
            self.assertEqual(wait(second[0], 10000), 0x80)
            # A third launch must reach the same mutex
            third = Windows._claim_instance(folder)
            self.assertIsNotNone(third)
            handles.append(third[0])
            self.assertFalse(third[1])
            result = []
            thread = threading.Thread(
                target=lambda: result.append(wait(third[0], 0)))
            thread.start()
            thread.join(10)
            self.assertEqual(result, [Windows._WAIT_TIMEOUT])
        finally:
            release.set()
            thread.join(10)
            for handle in handles:
                win32api.CloseHandle(handle)

    def test_claim_instance_squatted(self):
        """A mutex without the owner or label of a claim is not one"""
        import win32security  # pylint: disable=import-outside-toplevel
        folder = f'claim-squat-{os.getpid()}'
        level = Windows._instance_level()
        user = win32security.ConvertSidToStringSid(Windows._current_user_sid())
        # The second is what a process of a lower level creates
        squats = [f'O:{user}D:(A;;GA;;;WD)',
                  f'O:{user}D:(A;;GA;;;WD)S:(ML;;NW;;;S-1-16-{level - 1})']
        if shell.IsUserAnAdmin():
            squats += ['O:BAD:(A;;GA;;;WD)',
                       Windows._INSTANCE_SDDL.format(user, level)]
        for sddl in squats:
            squat = self._create_mutex(
                Windows._instance_mutex_name(folder, level), sddl)
            self.assertTrue(squat, sddl)
            try:
                self.assertIsNone(Windows._claim_instance(folder), sddl)
            finally:
                win32api.CloseHandle(squat)

    def test_claim_instance_redirected(self):
        """A name linked to another name or directory is not a claim"""
        folder = f'claim-link-{os.getpid()}'
        ntdll = ctypes.WinDLL('ntdll')
        # Not redirected, the claim works
        claim = Windows._claim_instance(folder)
        self.assertIsNotNone(claim)
        path = Windows._object_name(claim[0])
        win32api.CloseHandle(claim[0])
        directory, _sep, leaf = path.rpartition('\\')

        def nt_name(text):
            size = len(text) * 2
            return Windows._UNICODE_STRING(size, size + 2, text)

        def create(function, access, name, *args):
            attributes = Windows._OBJECT_ATTRIBUTES(
                ctypes.sizeof(Windows._OBJECT_ATTRIBUTES), None,
                ctypes.pointer(nt_name(name)), 0x40, None, None)
            handle = Windows.wintypes.HANDLE()
            self.assertEqual(function(ctypes.byref(handle), access,
                                      ctypes.byref(attributes), *args), 0)
            return handle.value

        other = f'{directory}\\claim-other-{os.getpid()}'
        # 0xF000F is DIRECTORY_ALL_ACCESS
        self.addCleanup(win32api.CloseHandle, create(
            ntdll.NtCreateDirectoryObject, 0xF000F, other))
        for target in (f'{other}-mutex', f'{other}\\{leaf}'):
            # 0xF0001 is SYMBOLIC_LINK_ALL_ACCESS
            link = create(ntdll.NtCreateSymbolicLinkObject, 0xF0001, path,
                          ctypes.byref(nt_name(target)))
            try:
                opened = Windows._instance_api().CreateMutexW(
                    None, False, Windows._instance_mutex_name(
                        folder, Windows._instance_level()))
                self.assertEqual(Windows._object_name(opened), target)
                win32api.CloseHandle(opened)
                # The claim creates the target itself, with its own owner
                # and label, so only the name can refuse it
                self.assertIsNone(Windows._claim_instance(folder), target)
            finally:
                win32api.CloseHandle(link)

    def test_claim_instance_refused_unelevated(self):
        """An unelevated process cannot create the claim of an elevated one"""
        if shell.IsUserAnAdmin():
            self.skipTest('requires an unelevated token')
        folder = f'claim-test-{os.getpid()}'
        name = Windows._instance_mutex_name(folder, 0x3000)
        # The name itself is available, so only the security can refuse
        mutex = self._create_mutex(name, 'D:(A;;GA;;;WD)')
        self.assertTrue(mutex)
        win32api.CloseHandle(mutex)
        # The owner and the label each do
        for sddl in ('O:BAD:(A;;GA;;;WD)',
                     'D:(A;;GA;;;WD)S:(ML;;NW;;;HI)'):
            self.assertFalse(self._create_mutex(name, sddl), sddl)
        with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin',
                        return_value=True):
            self.assertIsNone(Windows._claim_instance(folder))
        # Its own claim is another one
        self.assertNotEqual(Windows._instance_mutex_name(
            folder, Windows._instance_level()), name)

    def test_claim_or_find_instance(self):
        """Only a claim held elsewhere waits, every other case looks once"""
        error = pywintypes.error(5, 'CreateMutexW', 'Access is denied.')
        for result, waits in ((None, False), (error, False),
                              ((2, True), False),
                              ((2, False), True)):
            with mock.patch.object(Windows, '_instance_claim', None), \
                    mock.patch.object(Windows, '_instance_owned', False), \
                    mock.patch('bleachbit.Windows._claim_instance',
                               side_effect=[result]) as claim, \
                    mock.patch('bleachbit.Windows._wait_for_instance_window',
                               return_value=7) as wait, \
                    mock.patch('bleachbit.Windows.find_instance_window',
                               return_value=8) as find:
                self.assertEqual(Windows.claim_or_find_instance(),
                                 7 if waits else 8, result)
                if waits:
                    wait.assert_called_once_with(2)
                    find.assert_not_called()
                else:
                    wait.assert_not_called()
                    find.assert_called_once_with()
                if isinstance(result, tuple):
                    self.assertEqual(Windows._instance_owned, result[1])
                    # The claim stays, a second app only looks
                    self.assertEqual(Windows.claim_or_find_instance(), 8)
                    claim.assert_called_once()

    def test_wait_for_instance_window(self):
        """The wait ends at a window or the claim, and asks at the deadline"""
        kernel32 = Windows._instance_api()
        with mock.patch.object(Windows, '_instance_owned', False), \
                mock.patch('bleachbit.Windows.find_instance_window',
                           side_effect=[None, None, 9]), \
                mock.patch.object(kernel32, 'WaitForSingleObject',
                                  return_value=Windows._WAIT_TIMEOUT) as wait:
            self.assertEqual(Windows._wait_for_instance_window(5), 9)
            self.assertFalse(Windows._instance_owned)
        self.assertEqual(wait.call_count, 2)
        # WAIT_ABANDONED, WAIT_FAILED
        for result, owned in ((0x80, True), (0xFFFFFFFF, False)):
            for last in (None, 9):
                with mock.patch.object(Windows, '_instance_owned', False), \
                        mock.patch('bleachbit.Windows.find_instance_window',
                                   side_effect=[None, last]), \
                        mock.patch.object(kernel32, 'WaitForSingleObject',
                                          return_value=result):
                    self.assertEqual(Windows._wait_for_instance_window(5),
                                     last)
                    self.assertEqual(Windows._instance_owned, owned)
        # Asks only without a window, and never starts next to the holder
        for windows, answers in (([9], []), ([None, 9], [True]),
                                 ([None, None], [True, False])):
            with mock.patch.object(Windows, 'INSTANCE_WAIT_SECONDS', 0), \
                    mock.patch.object(Windows, '_instance_owned', False), \
                    mock.patch('bleachbit.Windows.find_instance_window',
                               side_effect=windows), \
                    mock.patch.object(kernel32, 'WaitForSingleObject',
                                      return_value=Windows._WAIT_TIMEOUT), \
                    mock.patch('bleachbit.Windows._ask_to_keep_waiting',
                               side_effect=answers) as ask:
                if windows[-1]:
                    self.assertEqual(Windows._wait_for_instance_window(5), 9)
                else:
                    with self.assertRaises(Windows._StopWaiting):
                        Windows._wait_for_instance_window(5)
                self.assertFalse(Windows._instance_owned)
            self.assertEqual(ask.call_count, len(answers))

    def test_ask_to_keep_waiting(self):
        """Only Retry keeps waiting"""
        for button, expected in ((Windows.win32con.IDRETRY, True),
                                 (Windows.win32con.IDCANCEL, False)):
            with mock.patch('bleachbit.Windows.win32gui.MessageBox',
                            return_value=button):
                self.assertEqual(Windows._ask_to_keep_waiting(), expected)

    def test_hand_over_to_instance(self):
        """A closed target sends a waiter back to waiting, an owner looks once"""
        for first, activations, owned, again, expected in (
                (None, [], False, None, False),
                (1, [True], False, None, True),
                (1, [False, True], False, 3, True),
                (1, [False], False, None, False),
                (1, [False], True, None, False),
                (1, [False, True], True, 3, True)):
            with mock.patch.object(Windows, '_instance_claim', 2), \
                    mock.patch.object(Windows, '_instance_owned', owned), \
                    mock.patch('bleachbit.Windows.claim_or_find_instance',
                               return_value=first), \
                    mock.patch('bleachbit.Windows.activate_window',
                               side_effect=activations) as activate, \
                    mock.patch('bleachbit.Windows._wait_for_instance_window',
                               return_value=again) as wait, \
                    mock.patch('bleachbit.Windows.find_instance_window',
                               return_value=again) as find:
                self.assertEqual(Windows.hand_over_to_instance(),
                                 expected)
            self.assertEqual(activate.call_count, len(activations))
            retried = len(activations) > 1 or activations == [False]
            self.assertEqual(wait.called, retried and not owned)
            self.assertEqual(find.called, retried and owned)
            if wait.called:
                wait.assert_called_once_with(2)
        # The user stopped waiting, so exit without a second window
        with mock.patch('bleachbit.Windows.claim_or_find_instance',
                        side_effect=Windows._StopWaiting):
            self.assertTrue(Windows.hand_over_to_instance())

    def test_unmark_instance_window(self):
        """Unmarking reports whether the window was marked"""
        window = mock.Mock()
        for removed in (1, None):
            with mock.patch('bleachbit.Windows._get_window_handle',
                            return_value=1234), \
                    mock.patch.object(Windows._user32, 'RemovePropW',
                                      return_value=removed) as remove_prop:
                self.assertEqual(Windows.unmark_instance_window(window),
                                 bool(removed))
            remove_prop.assert_called_once_with(1234, Windows.INSTANCE_PROP)
        with mock.patch('bleachbit.Windows._get_window_handle',
                        return_value=None), \
                mock.patch.object(Windows._user32, 'RemovePropW') as remove_prop:
            self.assertFalse(Windows.unmark_instance_window(window))
        remove_prop.assert_not_called()

    def test_splash_thread_reuses_cached_class_atom(self):
        """_register_window_class skips RegisterClass when cached."""
        splash = SplashThread()
        # Restore rather than clear: the class stays registered in this
        # process, so a later real splash needs its atom back.
        previous = SplashThread._class_atom
        self.addCleanup(lambda: setattr(SplashThread, '_class_atom', previous))
        SplashThread._class_atom = 9876
        with mock.patch('bleachbit.Windows.win32gui.RegisterClass') as mock_register:
            atom = splash._register_window_class(mock.Mock())
        self.assertEqual(atom, 9876)
        mock_register.assert_not_called()

    def test_splash_thread_recovers_when_class_exists(self):
        """_register_window_class handles ERROR_CLASS_ALREADY_EXISTS."""
        splash = SplashThread()
        previous = SplashThread._class_atom
        self.addCleanup(lambda: setattr(SplashThread, '_class_atom', previous))
        SplashThread._class_atom = None
        wnd_class = mock.Mock()
        wnd_class.hInstance = mock.sentinel.instance
        wnd_class.lpszClassName = 'SimpleWin32'
        register_error = pywintypes.error(
            1410, 'RegisterClass', 'Class already exists.')
        with mock.patch('bleachbit.Windows.win32gui.RegisterClass', side_effect=register_error) as mock_register, \
                mock.patch('bleachbit.Windows.win32gui.GetClassInfo', return_value=(4321,)) as mock_get_class_info:
            atom = splash._register_window_class(wnd_class)
        self.assertEqual(atom, 4321)
        self.assertEqual(SplashThread._class_atom, 4321)
        mock_register.assert_called_once_with(wnd_class)
        mock_get_class_info.assert_called_once_with(
            wnd_class.hInstance, wnd_class.lpszClassName)

    def test_splash_thread_suppresses_startup_error(self):
        """start() does not fail the GUI if splash initialization fails."""
        splash = SplashThread()
        with mock.patch.object(splash, '_show_splash_screen', side_effect=RuntimeError('boom')):
            splash.start()
        self.assertIsNotNone(splash._startup_error)

    def test_splash_thread_join_handles_missing_window(self):
        """join() succeeds even when window handle was never created."""
        splash = SplashThread()
        splash._startup_error = RuntimeError('boom')
        splash._splash_screen_started.set()
        splash.start = lambda: None  # prevent thread start
        # Directly call join; should not raise even though handle is None
        splash.join(timeout=0)

    def test_splash_thread_join_uses_send_message_timeout(self):
        """join() closes the splash synchronously with a timeout."""
        splash = SplashThread()
        splash._splash_screen_handle = 1234
        with mock.patch.object(splash, 'is_alive', return_value=True), \
                mock.patch.object(splash, '_hide_window') as mock_hide, \
                mock.patch('bleachbit.Windows.win32gui.IsWindow', return_value=True), \
                mock.patch.object(
                    Windows._user32, 'SendMessageTimeoutW',
                    return_value=1) as mock_send, \
                mock.patch('bleachbit.Windows.win32gui.PostMessage') as mock_post, \
                mock.patch('bleachbit.Windows.Thread.join') as mock_thread_join:
            splash.join(timeout=0)

        mock_send.assert_called_once()
        mock_hide.assert_called_once_with(1234)
        mock_post.assert_not_called()
        mock_thread_join.assert_called_once_with(splash, timeout=0)

    def test_splash_thread_join_falls_back_after_send_failure(self):
        """join() falls back to PostMessage if synchronous close fails."""
        splash = SplashThread()
        splash._splash_screen_handle = 1234
        with mock.patch.object(splash, 'is_alive', return_value=True), \
                mock.patch.object(splash, '_hide_window'), \
                mock.patch('bleachbit.Windows.win32gui.IsWindow', return_value=True), \
                mock.patch.object(
                    Windows._user32, 'SendMessageTimeoutW',
                    side_effect=RuntimeError('boom')), \
                mock.patch('bleachbit.Windows.win32gui.PostMessage') as mock_post, \
                mock.patch('bleachbit.Windows.Thread.join'):
            splash.join(timeout=0)

        mock_post.assert_called_once_with(
            1234, Windows.win32con.WM_CLOSE, 0, 0)

    def test_get_icon_path_ignores_relative_argv0(self):
        """Frozen splash icon resolves by the exe, not the cwd"""
        splash = SplashThread()
        with mock.patch('bleachbit.Windows.sys.argv', ['bleachbit.exe']), \
                mock.patch('bleachbit.Windows.sys.executable',
                           r'C:\bb\bleachbit.exe'), \
                mock.patch('bleachbit.Windows.sys.frozen', True, create=True):
            self.assertEqual(splash.get_icon_path(),
                             Path(r'C:\bb\share\bleachbit.ico'))

    def test_get_splash_screen_delay_seconds_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('BLEACHBIT_SPLASH_SCREEN_DELAY', None)
            self.assertEqual(get_splash_screen_delay_seconds(), 0.0)

    def test_get_splash_screen_delay_seconds_valid(self):
        with mock.patch.dict(os.environ, {'BLEACHBIT_SPLASH_SCREEN_DELAY': '3.5'}, clear=False):
            self.assertEqual(get_splash_screen_delay_seconds(), 3.5)

    def test_get_splash_screen_delay_seconds_invalid(self):
        with mock.patch.dict(os.environ, {'BLEACHBIT_SPLASH_SCREEN_DELAY': 'abc'}, clear=False):
            self.assertEqual(get_splash_screen_delay_seconds(), 0.0)

    def test_get_splash_screen_delay_seconds_negative(self):
        with mock.patch.dict(os.environ, {'BLEACHBIT_SPLASH_SCREEN_DELAY': '-1'}, clear=False):
            self.assertEqual(get_splash_screen_delay_seconds(), 0.0)

    @common.skipUnlessDestructive
    def test_run_net_service_command(self):
        """Integration test for run_net_service_command().

        Actually stop/start Windows Update service.

        spooler (Print Spooler) is often on by default and has no dependencies.

        Windows Audio Endpoint Builder (AudioEndpointBuilder) is often on
        by default and depends on audiosrv (Windows Audio).

        Requires admin.
        """
        if not shell.IsUserAnAdmin():
            self.skipTest('requires administrator privileges')

        def _service_exists_and_enabled(svc):
            # pylint: disable-next=possibly-used-before-assignment
            scm = win32service.OpenSCManager(
                None, None, win32service.SC_MANAGER_CONNECT)
            try:
                hs = win32service.OpenService(
                    scm, svc, win32service.SERVICE_QUERY_STATUS | win32service.SERVICE_QUERY_CONFIG)
                try:
                    cfg = win32service.QueryServiceConfig(hs)
                    return cfg[1] != win32service.SERVICE_DISABLED
                finally:
                    win32service.CloseServiceHandle(hs)
            except pywintypes.error:
                return False
            finally:
                win32service.CloseServiceHandle(scm)

        def _can_open_all_access(svc):
            scm = win32service.OpenSCManager(
                None, None, win32service.SC_MANAGER_CONNECT)
            try:
                try:
                    hs = win32service.OpenService(
                        scm, svc, win32service.SERVICE_ALL_ACCESS)
                except pywintypes.error:
                    return False
                win32service.CloseServiceHandle(hs)
                return True
            finally:
                win32service.CloseServiceHandle(scm)

        is_ci = 'GITHUB_ACTIONS' in os.environ
        if is_ci:
            candidates = ('bits', 'wuauserv',
                          'AudioEndpointBuilder', 'spooler')
            service = None
            # Prefer already-running to avoid state changes
            for s in candidates:
                if _service_exists_and_enabled(s) and _can_open_all_access(s) and is_service_running(s):
                    service = s
                    break
            # If none are running, pick any we can open with required access
            if not service:
                for s in candidates:
                    if _service_exists_and_enabled(s) and _can_open_all_access(s):
                        service = s
                        break
        else:
            candidates = ('AudioEndpointBuilder',
                          'spooler', 'bits', 'wuauserv')
            service = None
            for s in candidates:
                if _service_exists_and_enabled(s):
                    service = s
                    break
        if not service:
            self.skipTest('no suitable startable service on this machine')

        initial_running = is_service_running(service)

        try:
            if is_ci:
                ret = run_net_service_command(service, True)
                self.assertEqual(ret, 0)
                ret = run_net_service_command(service, True)
                self.assertEqual(ret, 0)
            else:
                ret = run_net_service_command(service, False)
                self.assertEqual(ret, 0)
                self.assertFalse(is_service_running(service))
                if service == 'AudioEndpointBuilder':
                    self.assertFalse(is_service_running('audiosrv'))
                ret = run_net_service_command(service, False)
                self.assertEqual(ret, 0)
                self.assertFalse(is_service_running(service))
                ret = run_net_service_command(service, True)
                self.assertEqual(ret, 0)
                self.assertTrue(is_service_running(service))
                ret = run_net_service_command(service, True)
                self.assertEqual(ret, 0)
                self.assertTrue(is_service_running(service))
        finally:
            if not is_ci:
                run_net_service_command(service, initial_running)
                self.assertEqual(initial_running, is_service_running(service))

    def test_run_net_service_command_not_admin(self):
        """Test as run_net_service_command() as not admin user"""
        if shell.IsUserAnAdmin():
            self.skipTest('requires non-admin user')
        service = 'wuauserv'
        initial_running = is_service_running(service)
        for start in (True, False):
            with self.assertRaises(RuntimeError):
                run_net_service_command(service, start)
            self.assertEqual(is_service_running(service), initial_running)

    def test_run_net_service_command_invalid_service(self):
        """Test as run_net_service_command() with invalid service"""
        for service in ('does_not_exist', None):
            for start in (True, False):
                with self.subTest(service=service, start=start):
                    with self.assertRaises((AssertionError, RuntimeError)):
                        run_net_service_command(service, start)

    def test_delete_registry_value(self):
        """Unit test for delete_registry_value"""

        #
        # test: value does exist
        #

        # create a name-value pair
        key = 'Software\\BleachBit'
        hkey = winreg.CreateKey(winreg.HKEY_CURRENT_USER, key)

        value_name = 'delete_this_value_name'
        winreg.SetValueEx(
            hkey, value_name, 0, winreg.REG_SZ, 'delete this value')
        hkey.Close()

        # delete and confirm
        self.assertTrue(
            delete_registry_value('HKCU\\' + key, value_name, False))
        self.assertTrue(
            delete_registry_value('HKCU\\' + key, value_name, True))
        self.assertFalse(
            delete_registry_value('HKCU\\' + key, value_name, False))
        self.assertFalse(
            delete_registry_value('HKCU\\' + key, value_name, True))

        #
        # test: value does not exist
        #
        self.assertFalse(delete_registry_value(
            'HKCU\\' + key, 'doesnotexist', False))
        self.assertFalse(delete_registry_value(
            'HKCU\\' + key, 'doesnotexist', True))
        self.assertFalse(delete_registry_value(
            'HKCU\\doesnotexist', value_name, False))
        self.assertFalse(delete_registry_value(
            'HKCU\\doesnotexist', value_name, True))

    def test_detect_registry_key(self):
        """Test for detect_registry_key()"""
        self.assertTrue(detect_registry_key('HKCU\\Software\\Microsoft\\'))
        self.assertTrue(not detect_registry_key(
            'HKCU\\Software\\DoesNotExist'))

    def test_registry_helpers_use_64_bit_view(self):
        """Registry keys open in the 64-bit view, even from 32-bit Python"""
        key = 'HKLM\\Software\\BleachBitTestWow64'
        not_found = FileNotFoundError(2, 'not found', None, 2)
        with mock.patch('bleachbit.Windows.winreg.OpenKey',
                        side_effect=not_found) as open_key:
            self.assertFalse(detect_registry_key(key))
            self.assertFalse(delete_registry_key(key, False))
            self.assertFalse(delete_registry_value(key, 'value', False))
            self.assertIsNone(read_registry_key(key, 'value'))
        views = [call.args[3] & (winreg.KEY_WOW64_64KEY | winreg.KEY_WOW64_32KEY)
                 for call in open_key.call_args_list]
        # detection also looks in the 32-bit view
        self.assertEqual([winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY] +
                         [winreg.KEY_WOW64_64KEY] * 3, views)

        with mock.patch('bleachbit.Windows.winreg.OpenKey',
                        side_effect=[not_found, mock.MagicMock()]):
            self.assertTrue(detect_registry_key(key))

    @pytest.mark.xdist_group('gui')
    def test_get_clipboard_paths(self):
        """Unit test for get_clipboard_paths"""
        self.addCleanup(clear_clipboard)
        # The clipboard is an unknown state, so check the function does
        # not crash and that it returns the right data type.
        paths = get_clipboard_paths()
        self.assertIsInstance(paths, (type(None), tuple))

        # Set the clipboard to an unsupported type (text), so expect no
        # files are returned
        import win32clipboard
        win32clipboard.OpenClipboard()
        win32clipboard.EmptyClipboard()
        fname = r'c:\windows\notepad.exe'
        win32clipboard.SetClipboardText(fname, win32clipboard.CF_TEXT)
        win32clipboard.SetClipboardText(fname, win32clipboard.CF_UNICODETEXT)
        self.assertEqual(win32clipboard.GetClipboardData(
            win32clipboard.CF_TEXT), fname.encode('ascii'))
        self.assertEqual(win32clipboard.GetClipboardData(
            win32clipboard.CF_UNICODETEXT), fname)
        win32clipboard.CloseClipboard()

        paths = get_clipboard_paths()
        self.assertIsInstance(paths, (type(None), tuple))
        self.assertEqual(paths, ())

        # Put files in the clipboard in supported format
        args = ('powershell.exe', '-NoProfile', '-NonInteractive',
                'Set-Clipboard', '-Path', r'c:\windows\*.exe')
        (ext_rc, _stdout, _stderr) = General.run_external(args)
        # It may print "Requested Clipboard operation did not succeed" to stderr.
        self.assertEqual(
            ext_rc, 0, f"powershell.exe failed with return code {ext_rc}: {_stderr}")
        paths = get_clipboard_paths()
        self.assertIsInstance(paths, (type(None), tuple))
        self.assertGreater(len(paths), 1)
        for path in paths:
            self.assertExists(path)

    def test_get_font_conf_file(self):
        """Unit test for get_font_conf_file"""
        # This tests only one of three situations.
        from bleachbit.GtkShim import gtk_may_be_available
        if not gtk_may_be_available():
            self.skipTest("GTK is not available")
        font_fn = get_font_conf_file()
        self.assertExists(font_fn)

    def test_has_fontconfig_cache(self):
        """Unit test for has_fontconfig_cache()"""
        font_conf = self.write_file(
            'fonts.conf',
            text='<?xml version="1.0"?>\n'
            '<fontconfig>\n'
            '  <cachedir>~/.fontconfig</cachedir>\n'
            '</fontconfig>\n')
        self.assertFalse(has_fontconfig_cache(font_conf))

    def test_has_fontconfig_cache_any_version(self):
        """A cache file of any fontconfig cache version is found"""
        cache_dir = self.mkdir('fc_cache')
        font_conf = self.write_file(
            'fonts_cache_dir.conf',
            text='<?xml version="1.0"?>\n'
            f'<fontconfig><cachedir>{cache_dir}</cachedir></fontconfig>\n')
        self.assertFalse(has_fontconfig_cache(font_conf))
        self.write_file(os.path.join(cache_dir, 'x-le32d8.cache-9'))
        self.assertTrue(has_fontconfig_cache(font_conf))

    def test_has_fontconfig_cache_install_relative(self):
        """A cachedir starting with / is under the folder holding etc/fonts"""
        fonts_dir = self.mkdir(os.path.join('fc_prefix', 'etc', 'fonts'))
        font_conf = self.write_file(
            os.path.join(fonts_dir, 'fonts.conf'),
            text='<?xml version="1.0"?>\n'
            '<fontconfig><cachedir>/var/cache/fontconfig</cachedir>'
            '</fontconfig>\n')
        self.assertFalse(has_fontconfig_cache(font_conf))
        cache_dir = self.mkdir(
            os.path.join('fc_prefix', 'var', 'cache', 'fontconfig'))
        self.write_file(os.path.join(cache_dir, 'x-le32d8.cache-9'))
        self.assertTrue(has_fontconfig_cache(font_conf))

    def test_has_fontconfig_cache_rejects_dtd(self):
        """A fonts.conf with a DTD is rejected (entity-expansion defense)"""
        font_conf = self.write_file(
            'fonts_dtd.conf',
            text='<?xml version="1.0"?>\n'
            '<!DOCTYPE fontconfig [ <!ENTITY x "y"> ]>\n'
            '<fontconfig><cachedir>~/.fontconfig</cachedir></fontconfig>\n')
        self.assertRaises(ValueError, has_fontconfig_cache, font_conf)

    def test_has_fontconfig_cache_allows_external_doctype(self):
        """A real fonts.conf, which declares an external-only DOCTYPE, must not be rejected"""
        font_conf = self.write_file(
            'fonts_external_dtd.conf',
            text='<?xml version="1.0"?>\n'
            '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n'
            '<fontconfig><cachedir>~/.fontconfig</cachedir></fontconfig>\n')
        self.assertFalse(has_fontconfig_cache(font_conf))

    def test_open_unelevated(self):
        """An elevated instance opens a link as a child of the shell"""
        url = 'https://example.com/a,b?c=d&e=f'
        with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin',
                        return_value=False), \
                mock.patch('os.startfile') as startfile, \
                mock.patch('bleachbit.Windows._start_as_shell_child') as child:
            Windows.open_unelevated(url)
        startfile.assert_called_once_with(url)
        child.assert_not_called()
        with mock.patch('bleachbit.Windows.shell.IsUserAnAdmin',
                        return_value=True), \
                mock.patch('os.startfile') as startfile, \
                mock.patch('bleachbit.Windows._start_as_shell_child') as child:
            Windows.open_unelevated(url)
        startfile.assert_not_called()
        application, command_line = child.call_args.args
        system32 = Windows.win32api.GetSystemDirectory()
        self.assertEqual(application, os.path.join(system32, 'rundll32.exe'))
        self.assertTrue(command_line.endswith(
            'url.dll",FileProtocolHandler ' + url), command_line)

    def test_start_as_shell_child(self):
        """A program started through the shell is the shell's child"""
        # pylint: disable-next=protected-access
        if not Windows._user32.GetShellWindow():
            self.skipTest('no desktop shell in this session')
        marker = os.path.join(self.mkdtemp(), 'started')
        code = ('import sys, time; open(sys.argv[1], "w").close(); '
                'time.sleep(3)')
        command_line = subprocess.list2cmdline(
            [sys.executable, '-I', '-c', code, marker])
        # CREATE_NO_WINDOW
        # pylint: disable-next=protected-access
        pid = Windows._start_as_shell_child(
            sys.executable, command_line, 0x08000000)
        shell_pid = Windows.win32process.GetWindowThreadProcessId(
            # pylint: disable-next=protected-access
            Windows._user32.GetShellWindow())[1]
        self.assertEqual(psutil.Process(pid).ppid(), shell_pid)
        deadline = time.monotonic() + 30
        while not os.path.exists(marker) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertExists(marker)

    def test_browse_dialogs_owned_by_parent(self):
        """The native file and folder dialogs are owned by the parent window"""
        parent = object()
        hwnd = 0x1234
        with mock.patch('bleachbit.Windows._get_window_handle',
                        return_value=hwnd) as get_handle, \
                mock.patch('bleachbit.Windows.shell') as mock_shell, \
                mock.patch('bleachbit.Windows.win32gui') as mock_win32gui:
            mock_shell.SHBrowseForFolder.return_value = (None, '', 0)
            mock_win32gui.GetOpenFileNameW.return_value = (r'C:\x', None, 0)
            Windows.browse_folder(parent, 'title')
            Windows.browse_file(parent, 'title')
            Windows.browse_files(parent, 'title')
            Windows.browse_file(parent, 'title', dereference=True)
        self.assertEqual(get_handle.call_args_list, [mock.call(parent)] * 4)
        self.assertEqual(mock_shell.SHBrowseForFolder.call_args.args[0], hwnd)
        calls = mock_win32gui.GetOpenFileNameW.call_args_list
        self.assertEqual([call.args[0] for call in calls], [hwnd] * 3)
        flags = [call.kwargs['Flags'] for call in calls]
        self.assertTrue(all(
            flag & Windows.win32con.OFN_DONTADDTORECENT for flag in flags))
        # A shortcut gives the file it points to only with dereference
        self.assertEqual(
            [bool(flag & Windows.win32con.OFN_NODEREFERENCELINKS)
             for flag in flags], [True, True, False])

    def test_browse_file_restores_cwd(self):
        """The file dialogs leave the working directory as it was"""
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        picked = self.mkdtemp()

        def pick(*_args, **_kwargs):
            os.chdir(picked)
            return (os.path.join(picked, 'x'), None, 0)

        with mock.patch('bleachbit.Windows.win32gui.GetOpenFileNameW',
                        side_effect=pick):
            for browse in (Windows.browse_file, Windows.browse_files):
                browse(None, 'title')
                self.assertEqual(cwd, os.getcwd())

    def test_browse_file_deleted_cwd(self):
        """The picked file is returned when the working directory is gone"""
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        picked = self.write_file(os.path.join(self.mkdtemp(), 'x'))

        def pick(*_args, **_kwargs):
            old = os.getcwd()
            os.chdir(os.path.dirname(picked))
            os.rmdir(old)
            return (picked, None, 0)

        with mock.patch('bleachbit.Windows.win32gui.GetOpenFileNameW',
                        side_effect=pick):
            for browse, expected in ((Windows.browse_file, picked),
                                     (Windows.browse_files, [picked])):
                os.chdir(self.mkdtemp())
                self.assertEqual(expected, browse(None, 'title'))

    def test_get_window_handle_none(self):
        """_get_window_handle() returns None when there is no handle to get"""
        # pylint: disable=protected-access
        self.assertIsNone(Windows._get_window_handle(None))
        window = mock.Mock()
        window.get_window.return_value = None
        self.assertIsNone(Windows._get_window_handle(window))

        window.get_window.return_value = object()
        error = pywintypes.error(126, 'GetModuleHandle', 'not found')
        with mock.patch('bleachbit.Windows.win32api.GetModuleHandle',
                        side_effect=error):
            self.assertIsNone(Windows._get_window_handle(window))

        # A loaded DLL without the GDK export
        # pylint: disable-next=possibly-used-before-assignment
        kernel32 = win32api.GetModuleHandle('kernel32.dll')
        with mock.patch('bleachbit.Windows.win32api.GetModuleHandle',
                        return_value=kernel32):
            self.assertIsNone(Windows._get_window_handle(window))

    def test_browse_folder_not_file_system(self):
        """browse_folder() returns None for a folder without a file system path"""
        e_fail = -2147467259
        # pylint: disable-next=possibly-used-before-assignment
        error = pywintypes.com_error(e_fail, 'Unspecified error', None, None)
        with mock.patch('bleachbit.Windows.shell') as mock_shell:
            pidl = object()
            mock_shell.SHBrowseForFolder.return_value = (pidl, 'This PC', 0)
            mock_shell.SHGetPathFromIDListW.side_effect = error
            # pylint: disable-next=possibly-used-before-assignment
            self.assertIsNone(Windows.browse_folder(None, 'title'))
        flags = mock_shell.SHBrowseForFolder.call_args.args[3]
        # pylint: disable-next=possibly-used-before-assignment
        expected_flags = shellcon.BIF_RETURNONLYFSDIRS | shellcon.BIF_EDITBOX
        self.assertEqual(flags, expected_flags)

    def test_prototypes_stay_off_shared_windll(self):
        """Prototype setup leaves the shared ctypes.windll handles alone"""
        # Other modules (plyer) may set prototypes on windll, so compare identity
        shared = (ctypes.windll.shell32.SHGetKnownFolderPath,
                  ctypes.windll.ole32.CoTaskMemFree)
        before = [func.argtypes for func in shared]
        get_known_folder_path('Fonts')
        for func, argtypes in zip(shared, before):
            self.assertIs(argtypes, func.argtypes)
        self.assertEqual(5, len(Windows._peek_message.argtypes))
        self.assertIsNot(ctypes.windll.user32.PeekMessageW,
                         Windows._peek_message)
        self.assertIsNot(ctypes.windll.user32.PeekMessageW.argtypes,
                         Windows._peek_message.argtypes)

    def test_get_known_folder_path(self):
        """Unit test for get_known_folder_path"""
        ret = get_known_folder_path('LocalAppDataLow')
        self.assertNotEqual(ret, '')
        self.assertNotEqual(ret, None)
        self.assertExists(ret)

    def test_get_fixed_drives(self):
        """Unit test for get_fixed_drives"""
        drives = []
        for drive in get_fixed_drives():
            drives.append(drive)
            self.assertEqual(drive, drive.upper())
        self.assertIn("C:\\", drives)

    def test_get_sid_token_48_basic_properties(self):
        """get_sid_token_48() returns an 8-char, URL-safe ASCII string"""
        token = get_sid_token_48()
        self.assertIsString(token)
        # 6 bytes (48 bits) become 8 base64-url characters without padding
        self.assertEqual(len(token), 8)
        for ch in token:
            self.assertLess(ord(ch), 128)
        # urlsafe_b64encode must not use '+', '/', or '='
        self.assertNotIn('+', token)
        self.assertNotIn('/', token)
        self.assertNotIn('=', token)

    def test_get_sid_token_48_is_deterministic_for_current_process(self):
        """Multiple calls for the same process should yield the same token"""
        t1 = get_sid_token_48()
        t2 = get_sid_token_48()
        self.assertEqual(t1, t2)

    def test_get_windows_version(self):
        """Unit test for get_windows_version"""
        v = get_windows_version()
        self.assertGreaterEqual(v, 5.1)
        self.assertGreater(v, 5)
        self.assertIsInstance(v, Decimal)
        # platform asks WMI or "ver", neither of which goes through the manifest
        self.assertEqual(v, parse_windows_build(platform.version()))

    def test_get_windows_version_failure(self):
        """get_windows_version raises when RtlGetVersion fails"""
        get_windows_version.cache_clear()
        self.addCleanup(get_windows_version.cache_clear)
        ntdll = mock.Mock()
        ntdll.RtlGetVersion.return_value = -0x3fffffff  # STATUS_UNSUCCESSFUL
        with mock.patch('bleachbit.Windows._ntdll', ntdll):
            with self.assertRaisesRegex(OSError, '0xc0000001'):
                get_windows_version()

    @pytest.mark.xdist_group('recycle-bin')
    def test_empty_recycle_bin(self):
        """Unit test for empty_recycle_bin"""
        # check the function basically works
        for drive in get_fixed_drives():
            ret = empty_recycle_bin(drive, really_delete=False)
            self.assertIsInteger(ret)

    @pytest.mark.no_xdist
    @pytest.mark.xdist_group('recycle-bin')
    @common.skipUnlessDestructive
    def test_empty_recycle_bin_per_drive_destructive(self):
        """Empty recycle bin in each drive individually"""
        put_objects_into_recycle_bin()
        for drive in get_fixed_drives():
            with self.subTest(drive=drive):
                try:
                    ret = empty_recycle_bin(drive, really_delete=True)
                except pywintypes.com_error as e:
                    if e.args[0] == -2147024893 and 'GITHUB_ACTIONS' in os.environ:
                        self.skipTest(
                            'reproducible only in CI and does not '
                            'test a scenario used outside the tests')
                    raise
                self.assertIsInteger(ret)

    @pytest.mark.no_xdist
    @pytest.mark.xdist_group('recycle-bin')
    @common.skipUnlessDestructive
    def test_empty_recycle_bin_all_drives_destructive(self):
        """Empty recycle bin in all drives at once"""
        put_objects_into_recycle_bin()
        ret = empty_recycle_bin(None, really_delete=True)
        self.assertIsInteger(ret)

        # Verify that there are no objects in the bin.
        for _f in get_recycle_bin():
            self.fail('recycle bin should be empty, but it is not')

        # Repeat the call to empty for two reasons.
        # 1. Trying to empty an empty recycling bin can cause
        #    a 'catastrophic failure' error (handled in the function)
        # 2. It should show zero bytes were deleted
        for drive in get_fixed_drives():
            ret = empty_recycle_bin(drive, really_delete=True)
            self.assertEqual(ret, 0)

    def test_file_wipe(self):
        """Unit test for file_wipe

        There are more tests in testwipe.py
        """

        from bleachbit.WindowsWipe import file_wipe, open_file, close_file, file_make_sparse
        from win32con import GENERIC_WRITE, WRITE_DAC

        dirname = self.mkdtemp()

        filenames = ('short', 'long' + 'x' * 250, 'utf8-ɡælɪk')
        for filename in filenames:
            longname = os.path.join(dirname, filename)
            logger.debug('file_wipe(%s)', longname)

            def _write_file(longname, contents):
                self.write_file(longname, contents)
                shortname = extended_path_undo(
                    # win32api is imported on Windows, where this test runs.
                    # pylint: disable-next=possibly-used-before-assignment
                    win32api.GetShortPathName(extended_path(longname)))
                self.assertExists(shortname)
                return shortname

            def _deny_access(fh):
                import win32security
                import ntsecuritycon as con

                user, _, _ = win32security.LookupAccountName(
                    # pylint: disable-next=possibly-used-before-assignment
                    "", win32api.GetUserName())
                dacl = win32security.ACL()
                dacl.AddAccessDeniedAce(
                    win32security.ACL_REVISION, con.FILE_GENERIC_READ | con.FILE_GENERIC_WRITE, user)
                win32security.SetSecurityInfo(fh, win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION,
                                              None, None, dacl, None)

            def _test_wipe(contents, deny_access=False, is_sparse=False):
                # The closure runs inside the iteration that defines these names.
                # pylint: disable=cell-var-from-loop
                shortname = _write_file(longname, contents)
                if deny_access or is_sparse:
                    fh = open_file(extended_path(longname),
                                   mode=GENERIC_WRITE | WRITE_DAC)
                    if is_sparse:
                        file_make_sparse(fh)
                    if deny_access:
                        _deny_access(fh)
                    close_file(fh)
                logger.debug(
                    'test_file_wipe(): filename length=%d, '
                    'shortname length =%d, contents length=%d, is_sparse=%s',
                    len(longname), len(shortname), len(contents), is_sparse)
                if shell.IsUserAnAdmin():
                    # wiping requires admin privileges
                    file_wipe(shortname)
                    file_wipe(longname)
                else:
                    with self.assertRaises(pywintypes.error):
                        file_wipe(shortname)
                        file_wipe(longname)
                self.assertExists(shortname)
                os.remove(extended_path(shortname))
                self.assertNotExists(shortname)

            # A small file that fits in MFT
            _test_wipe(b'')

            # requires wiping of extents
            _test_wipe(b'secret' * 100000)

            # requires wiping of extents: special file case
            elevate_privileges(False)
            _test_wipe(b'secret' * 100000, deny_access=True, is_sparse=True)

        shutil.rmtree(dirname, True)

        if shell.IsUserAnAdmin():
            logger.warning(
                'You should also run test_file_wipe() without admin privileges.')
        else:
            logger.warning(
                'You should also run test_file_wipe() with admin privileges.')

    def test_setup_environment(self):
        """Unit test for setup_environment"""
        setup_environment()
        envs = ['commonappdata', 'documents', 'music', 'pictures', 'video',
                'localappdata', 'localappdatalow', 'locallowappdata']
        for env in envs:
            self.assertExists(os.environ[env])

    def test_setup_environment_ignores_cwd(self):
        """XDG_DATA_DIRS is not taken from the working directory"""
        cwd = self.mkdtemp(prefix='bleachbit-cwd-share')
        schemas = os.path.join(cwd, 'share', 'glib-2.0', 'schemas')
        os.makedirs(schemas)
        common.touch_file(os.path.join(schemas, 'gschemas.compiled'))
        with mock.patch.dict(os.environ), \
                mock.patch('os.getcwd', return_value=cwd):
            os.environ.pop('XDG_DATA_DIRS', None)
            setup_environment()
            self.assertNotEqual(os.environ.get('XDG_DATA_DIRS'),
                                cwd + '\\share')

    def test_split_registry_key(self):
        """Unit test for split_registry_key"""
        tests = (('HKCU\\Software', winreg.HKEY_CURRENT_USER, 'Software'),
                 ('HKLM\\SOFTWARE', winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE'),
                 ('HKU\\.DEFAULT', winreg.HKEY_USERS, '.DEFAULT'))
        for (input_key, expected_hive, expected_key) in tests:
            (hive, key) = split_registry_key(input_key)
            self.assertEqual(expected_hive, hive)
            self.assertEqual(expected_key, key)

    def test_read_registry_key(self):
        """Unit test for read_registry_key"""
        tests = (('HKCR\\.bmp', 'PerceivedType', 'image'),
                 ('HKCU\\Software\\BleachBit\\DoesNotExist', 'DoesNotExist', None))
        for (input_key, input_value, expected_value) in tests:
            value = read_registry_key(input_key, input_value)
            if value is not None:
                value = value.lower()  # casing varies by Windows version: image vs Image
            self.assertEqual(expected_value, value)

    def test_parse_windows_build(self):
        """Unit test for parse_windows_build"""
        tests = (('5.1.2600', Decimal('5.1')),
                 ('5.1', Decimal('5.1')),
                 ('10.0.10240', 10),
                 ('10.0', 10))
        for test in tests:
            self.assertEqual(parse_windows_build(test[0]), test[1])

        # test for crash
        parse_windows_build()
        parse_windows_build(platform.version())
        parse_windows_build(platform.uname()[3])

    def test_path_on_network(self):
        """Unit test for path_on_network"""
        self.assertFalse(path_on_network('c:\\bleachbit.exe'))
        self.assertFalse(path_on_network('a:\\bleachbit.exe'))
        self.assertTrue(path_on_network('\\\\Server\\Folder\\bleachbit.exe'))

    def test_shell_change_notify(self):
        """Unit test for shell_change_notify"""
        ret = shell_change_notify()
        self.assertEqual(ret, 0)

    def test_splash_screen(self):
        """Unit test for splash screen"""
        splash_thread = SplashThread()
        icon_path = splash_thread.get_icon_path()
        self.assertTrue(icon_path.is_absolute())
        self.assertExists(icon_path)
        splash_thread.start()
        timeout = 5.0  # seconds
        start_time = time.time()
        time.sleep(1)
        while not splash_thread.is_alive() and (time.time() - start_time) < timeout:
            time.sleep(0.1)
        self.assertTrue(splash_thread.is_alive(),
                        'Splash thread did not start within timeout')
        splash_thread.join()

        # Originally, running twice in same process caused indefinite hang,
        # so run it twice.
        repeat = SplashThread()
        repeat.start()
        repeat.join()

    def test_splash_thread_start_runs_sent_messages(self):
        """start() runs messages sent to its thread while it waits"""
        received = []

        def wnd_proc(hwnd, msg, wparam, lparam):
            # pylint: disable-next=possibly-used-before-assignment
            if msg == win32con.WM_USER:
                received.append(wparam)
                return 0
            # pylint: disable-next=possibly-used-before-assignment
            return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

        wnd_class = win32gui.WNDCLASS()
        wnd_class.lpszClassName = 'BleachBitSplashWaitTest'
        wnd_class.lpfnWndProc = wnd_proc
        wnd_class.hInstance = win32api.GetModuleHandle(None)
        atom = win32gui.RegisterClass(wnd_class)
        hwnd = win32gui.CreateWindowEx(
            0, atom, '', 0, 0, 0, 0, 0, win32con.HWND_MESSAGE, 0,
            wnd_class.hInstance, None)

        def send_from_splash_thread(_self, _splash_hwnd):
            # Stands in for GDK's keyboard hook, which the splash's ALT keys
            # wait on. A sent message, unlike keys, needs no input desktop.
            win32gui.SendMessageTimeout(hwnd, win32con.WM_USER, 1, 0,
                                        win32con.SMTO_NORMAL, 2000)
            return True

        splash_thread = SplashThread()
        try:
            with mock.patch.object(SplashThread, '_force_set_foreground_window',
                                   send_from_splash_thread):
                splash_thread.start()
            received_during_start = list(received)
        finally:
            splash_thread.join()
            win32gui.DestroyWindow(hwnd)
            win32gui.UnregisterClass(atom, wnd_class.hInstance)
        self.assertEqual(received_during_start, [1])

    def test_splash_screen_window_pos(self):
        """Unit test for calculate_window_position()"""
        splash_thread = SplashThread()

        # Test with a typical 1080p display
        display_width = 1920
        display_height = 1080
        x, y, width, height = splash_thread.calculate_window_position(
            display_width, display_height)

        # The window should have positive dimensions
        self.assertGreater(width, 0)
        self.assertGreater(height, 0)

        # The window position should be positive (on screen)
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)

        # The window should fit within the display
        self.assertLessEqual(x + width, display_width)
        self.assertLessEqual(y + height, display_height)

        # The window should be roughly centered
        # x should be approximately (display_width - width) / 2
        expected_x = (display_width - width) // 2
        self.assertEqual(x, expected_x)
        # y should be approximately (display_height - height) / 2
        expected_y = (display_height - height) // 2
        self.assertEqual(y, expected_y)

        # Splash screen is the square logo.
        self.assertEqual(width, 256)
        self.assertEqual(height, 256)

    def test_set_environ(self):
        for folder in ['folderäö', 'folder']:
            test_dir = os.path.join(self.tempdir, folder)
            os.mkdir(test_dir)
            self.assertExists(test_dir)
            set_environ('cd_test', test_dir)
            self.assertEqual(os.environ['cd_test'], test_dir)
            os.environ.pop('cd_test')

    @staticmethod
    def _parse_windows_command_line(cmd):
        """Parse a command line the same way Windows does (CommandLineToArgvW)."""
        fn = ctypes.windll.shell32.CommandLineToArgvW
        fn.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
        fn.restype = ctypes.POINTER(ctypes.c_wchar_p)
        argc = ctypes.c_int()
        argv_p = fn(cmd, ctypes.byref(argc))
        try:
            return [argv_p[i] for i in range(argc.value)]
        finally:
            ctypes.windll.kernel32.LocalFree(argv_p)

    def _assert_roundtrips(self, base, extra_argv):
        """cmd has no exe name, so prepend one before parsing it back."""
        with mock.patch('bleachbit.Windows.sys.argv', ['bleachbit.exe'] + extra_argv):
            cmd = _add_command_line_parameters(base)
        argv = self._parse_windows_command_line(f'"dummy.exe" {cmd}')
        self.assertEqual(argv[1:], base + extra_argv)

    def test_add_command_line_parameters_quoting(self):
        """Args must round-trip unchanged through the Windows argv parser."""
        base = [r'C:\Program Files\BleachBit\bleachbit.py', '--gui', '--no-uac']

        # simple argument
        self._assert_roundtrips(base, ['--debug-log'])

        # argument with spaces
        self._assert_roundtrips(base, ['--debug-log', r'C:\temp\my log.txt'])

        # embedded quotes and ampersands attempting to break out of the argument
        malicious = r'C:\test" & calc.exe & "'
        self._assert_roundtrips(base, ['--context-menu', malicious])

        # embedded quote attempting to inject a whole extra argument
        injection = 'foo" --no-uac "bar'
        self._assert_roundtrips(base, ['--context-menu', injection])

        # multiple arguments, one with spaces, in a realistic combination
        self._assert_roundtrips(
            base, ['--context-menu', r'C:\path with spaces\file.txt', '--debug-log'])

    def test_appdata_acl_check_and_fix(self):
        """Detect and fix a broken 0o700 ACL on %APPDATA%\\BleachBit"""
        # Simulate the elevated first run: the folder is owned by the current
        # user here, so pretend the current user is someone else.
        import win32security  # pylint: disable=import-outside-toplevel
        other_sid = win32security.ConvertStringSidToSid('S-1-5-32-545')
        parent = os.path.join(self.tempdir, 'appdata_roaming')
        os.mkdir(parent)
        self.assertFalse(has_broken_appdata_acl(parent))
        self.assertFalse(has_broken_appdata_acl(parent, other_sid))

        broken_dir = os.path.join(parent, 'BleachBit')
        os.mkdir(broken_dir, 0o700)
        cleaners_dir = os.path.join(broken_dir, 'cleaners')
        os.mkdir(cleaners_dir, 0o700)
        ini_file = os.path.join(broken_dir, 'bleachbit.ini')
        self.write_file(ini_file, b'[bleachbit]\n')
        # An unprotected child directory outside the repair scope must not
        # receive an ACL update indirectly when its parent is repaired.
        unrelated_dir = os.path.join(broken_dir, 'unrelated')
        os.mkdir(unrelated_dir)
        dacl_info = win32security.DACL_SECURITY_INFORMATION

        def unrelated_dacl():
            sd = win32security.GetFileSecurity(unrelated_dir, dacl_info)
            return win32security.ConvertSecurityDescriptorToStringSecurityDescriptor(
                sd, win32security.SDDL_REVISION_1, dacl_info)

        dacl_before = unrelated_dacl()

        # A 0o700 folder owned by the current user works, so it is not flagged.
        # When elevated the owner is Administrators, so read it from the file.
        owner_sid = win32security.GetFileSecurity(
            broken_dir, win32security.OWNER_SECURITY_INFORMATION).GetSecurityDescriptorOwner()
        self.assertFalse(has_broken_appdata_acl(broken_dir, owner_sid))
        self.assertTrue(has_broken_appdata_acl(broken_dir, other_sid))

        fix_appdata_acl(broken_dir)
        self.assertFalse(has_broken_appdata_acl(broken_dir, other_sid))
        self.assertFalse(has_broken_appdata_acl(cleaners_dir, other_sid))
        self.assertEqual(dacl_before, unrelated_dacl())

        # Child-only broken DACL is also detected and repaired
        os.rmdir(cleaners_dir)
        os.mkdir(cleaners_dir, 0o700)
        self.assertTrue(has_broken_appdata_acl(broken_dir, other_sid))
        fix_appdata_acl(broken_dir)
        self.assertFalse(has_broken_appdata_acl(broken_dir, other_sid))

        # Hard-linked files are neither checked nor repaired
        outside_dir = os.path.join(self.tempdir, 'outside_options')
        os.mkdir(outside_dir, 0o700)
        outside_file = os.path.join(outside_dir, 'victim.txt')
        self.write_file(outside_file, b'x')
        os.link(outside_file, os.path.join(broken_dir, 'link.txt'))
        self.assertFalse(has_broken_appdata_acl(broken_dir, other_sid))
        fix_appdata_acl(broken_dir)
        self.assertTrue(bleachbit.Windows._is_path_acl_broken(  # pylint: disable=protected-access
            outside_file, other_sid))

        # Non-existent path and portable mode
        self.assertFalse(
            has_broken_appdata_acl(os.path.join(parent, 'does_not_exist')))
        with mock.patch('bleachbit.portable_mode', True):
            self.assertFalse(has_broken_appdata_acl())

    def test_fix_appdata_acl_with_open_debug_log(self):
        """Repair the log's inherited ACL while BleachBit has it open."""
        other_sid = Windows.win32security.ConvertStringSidToSid('S-1-5-32-545')
        options_dir = os.path.join(self.tempdir, 'appdata_open_log')
        os.mkdir(options_dir, 0o700)
        log_path = os.path.join(options_dir, 'debug.log')

        with closing(NoFollowFileHandler(log_path, encoding='utf-8')):
            self.assertTrue(Windows._is_path_acl_broken(log_path, other_sid))
            fix_appdata_acl(options_dir)
            self.assertFalse(Windows._is_path_acl_broken(log_path, other_sid))

    def test_fix_appdata_acl_continues_after_failure(self):
        """A failure on one path does not prevent repairing the others"""
        import win32file  # pylint: disable=import-outside-toplevel
        import win32security  # pylint: disable=import-outside-toplevel
        other_sid = win32security.ConvertStringSidToSid('S-1-5-32-545')
        parent = os.path.join(self.tempdir, 'appdata_partial')
        os.mkdir(parent)
        broken_dir = os.path.join(parent, 'BleachBit')
        os.mkdir(broken_dir, 0o700)
        cleaners_dir = os.path.join(broken_dir, 'cleaners')
        os.mkdir(cleaners_dir, 0o700)
        # Repair visits cleaners/ before its children.
        child_dir = os.path.join(cleaners_dir, 'child')
        os.mkdir(child_dir, 0o700)
        failing_id = os.stat(cleaners_dir).st_ino

        real_set = win32security.SetSecurityInfo

        def flaky_set(handle, *args):
            high, low = win32file.GetFileInformationByHandle(handle)[-2:]
            if (high << 32 | low) == failing_id:
                raise OSError('simulated failure')
            return real_set(handle, *args)

        with mock.patch.object(win32security, 'SetSecurityInfo',
                               side_effect=flaky_set) as setter:
            with self.assertRaisesRegex(OSError, 'cleaners'):
                fix_appdata_acl(broken_dir)
        self.assertEqual(3, setter.call_count)  # options, cleaners, child
        protected = win32security.SE_DACL_PROTECTED
        sd = win32security.GetFileSecurity(
            child_dir, win32security.DACL_SECURITY_INFORMATION)
        self.assertFalse(sd.GetSecurityDescriptorControl()[0] & protected)
        self.assertTrue(has_broken_appdata_acl(cleaners_dir, other_sid))

    def test_fix_appdata_acl_skips_stale_directory_entry(self):
        """Repair must verify the opened object matches the enumerated entry."""
        import win32security  # pylint: disable=import-outside-toplevel
        other_sid = win32security.ConvertStringSidToSid('S-1-5-32-545')
        options_dir = os.path.join(self.tempdir, 'appdata_stale')
        stale_dir = os.path.join(options_dir, 'cleaners', 'stale')
        os.makedirs(stale_dir, mode=0o700)
        self.assertTrue(has_broken_appdata_acl(stale_dir, other_sid))

        # pylint: disable-next=protected-access
        real_entries = Windows._appdata_acl_entries

        def stale_entries(handle, root):
            for entry in real_entries(handle, root):
                if entry['FileName'] == 'stale':
                    entry = {**entry, 'FileId': entry['FileId'] ^ 1}
                yield entry

        with mock.patch.object(Windows, '_appdata_acl_entries', stale_entries):
            fix_appdata_acl(options_dir)
        self.assertTrue(has_broken_appdata_acl(stale_dir, other_sid))

    def test_appdata_acl_targets_skip_junction(self):
        """Neither detection nor repair follows a junction under cleaners/."""
        import win32security  # pylint: disable=import-outside-toplevel
        other_sid = win32security.ConvertStringSidToSid('S-1-5-32-545')
        options_dir = os.path.join(self.tempdir, 'appdata_junction')
        cleaners_dir = os.path.join(options_dir, 'cleaners')
        real_dir = os.path.join(cleaners_dir, 'real')
        os.makedirs(real_dir, mode=0o700)
        real_file = self.write_file(os.path.join(real_dir, 'a.xml'), b'<x/>')
        outside_dir = os.path.join(self.tempdir, 'outside_junction')
        outside_subdir = os.path.join(outside_dir, 'sub')
        os.makedirs(outside_subdir, mode=0o700)
        self.write_file(os.path.join(outside_subdir, 'victim.txt'), b'x')
        junction = os.path.join(cleaners_dir, 'j')
        self._create_win_junction(outside_dir, junction)
        # pylint: disable-next=protected-access
        targets = list(bleachbit.Windows._appdata_acl_targets(options_dir))
        self.assertIn(real_file, targets)
        self.assertNotIn(junction, targets)
        for target in targets:
            self.assertFalse(target.startswith(junction + os.sep), target)
        # Parents come before their children
        self.assertLess(targets.index(cleaners_dir), targets.index(real_dir))
        self.assertLess(targets.index(real_dir), targets.index(real_file))

        self.assertTrue(has_broken_appdata_acl(real_dir, other_sid))
        self.assertTrue(has_broken_appdata_acl(outside_subdir, other_sid))
        fix_appdata_acl(options_dir)
        self.assertFalse(has_broken_appdata_acl(real_dir, other_sid))
        self.assertTrue(has_broken_appdata_acl(outside_subdir, other_sid))

    def test_fix_appdata_acl_skips_junction_in_ancestor(self):
        """A repair must not open the options directory through a junction."""
        import win32security  # pylint: disable=import-outside-toplevel
        other_sid = win32security.ConvertStringSidToSid('S-1-5-32-545')
        actual_parent = os.path.join(self.tempdir, 'actual_appdata')
        actual_options = os.path.join(actual_parent, 'BleachBit')
        os.makedirs(actual_options, mode=0o700)
        junction = os.path.join(self.tempdir, 'aliased_appdata')
        self._create_win_junction(actual_parent, junction)

        self.assertTrue(has_broken_appdata_acl(actual_options, other_sid))
        fix_appdata_acl(os.path.join(junction, 'BleachBit'))
        self.assertTrue(has_broken_appdata_acl(actual_options, other_sid))
