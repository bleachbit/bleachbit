# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test case for module Wipe
"""

import errno
import itertools
import os
import stat
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

import psutil

import bleachbit
from bleachbit.FileUtilities import FilesystemInfo, get_filesystem_type
from bleachbit.Options import options
from bleachbit import IS_MAC, IS_WINDOWS, Wipe
from bleachbit.Wipe import (
    detect_orphaned_wipe_files,
    sync,
    is_wipe_path_readonly,
    wipe_contents,
    wipe_path,
    wipe_name,
    wipe_write
)
from tests import common

if bleachbit.IS_WINDOWS:
    import pywintypes
else:
    # WindowsError is a builtin only on Windows
    # pylint: disable-next=redefined-builtin, ungrouped-imports
    from bleachbit.General import WindowsError


class _CountingWrite:
    """write() stub that only counts calls

    A Mock records every call, which is slow for a wipe loop that writes
    until a size limit.
    """

    def __init__(self, return_value):
        self.call_count = 0
        self.return_value = return_value

    def __call__(self, _data):
        self.call_count += 1
        return self.return_value


class WipeTestCase(common.BleachbitTestCase):

    def test_detect_orphaned_wipe_files(self):
        """Unit test for detect_orphaned_wipe_files()"""
        # Save original shred_drives
        original_drives = options.get_list('shred_drives')

        # Set shred_drives to include our temp directory
        options.set_list('shred_drives', [self.tempdir])

        try:
            # Test 1: No orphaned files initially
            orphaned = detect_orphaned_wipe_files()
            self.assertEqual(orphaned, [])

            # Test 2: Create a file that matches criteria
            # Must start with 'empty_', >100 chars, contain null bytes
            long_suffix = 'a' * 120
            orphan_name = 'empty_' + long_suffix
            orphan_path = os.path.join(self.tempdir, orphan_name)
            with open(orphan_path, 'wb') as f:
                f.write(b'\x00' * 1000)

            orphaned = detect_orphaned_wipe_files()
            self.assertEqual(len(orphaned), 1)
            self.assertEqual(orphaned[0], orphan_path)

            # Test 3: A dot is allowed, since the random suffix of a real
            # wipe file usually contains one
            with_dot_path = os.path.join(
                self.tempdir, 'empty_' + 'a' * 60 + '.' + 'a' * 60)
            with open(with_dot_path, 'wb') as f:
                f.write(b'\x00' * 1000)

            orphaned = detect_orphaned_wipe_files()
            self.assertEqual(sorted(orphaned),
                             sorted([orphan_path, with_dot_path]))

            # Test 4: Short filename should NOT be detected
            short_name = 'empty_short'
            short_path = os.path.join(self.tempdir, short_name)
            with open(short_path, 'wb') as f:
                f.write(b'\x00' * 1000)

            orphaned = detect_orphaned_wipe_files()
            self.assertEqual(len(orphaned), 2)  # Still just the two above

            # Test 5: File without null bytes should NOT be detected
            no_null_path = os.path.join(self.tempdir, 'empty_' + 'b' * 120)
            with open(no_null_path, 'wb') as f:
                f.write(b'x' * 1000)

            orphaned = detect_orphaned_wipe_files()
            self.assertEqual(len(orphaned), 2)  # Still just the two above

        finally:
            # Restore original shred_drives
            if original_drives:
                options.set_list('shred_drives', original_drives)

    def test_sync(self):
        """Unit test for sync()"""
        sync()

    def test_wipe_write(self):
        """Unit test for wipe_write()"""

        original = b'abcdefghij' * 12345

        # overwrites the contents with zeros without truncating
        filename = self.write_file('wipe_write', original)
        wipe_write(filename).close()
        with open(filename, 'rb') as f:
            contents = f.read()
        self.assertEqual(contents, b'\x00' * len(contents))
        self.assertGreaterEqual(len(contents), len(original))

    def test_wipe_write_keeps_size_at_open(self):
        """wipe_write() must not truncate the file before overwriting it"""
        original = b'abcdefghij' * 12345
        filename = self.write_file('wipe_write_in_place', original)
        sizes = []
        real_fdopen = os.fdopen

        def fdopen_spy(fd, *args, **kwargs):
            sizes.append(os.fstat(fd).st_size)
            return real_fdopen(fd, *args, **kwargs)
        with mock.patch('bleachbit.Wipe.os.fdopen', side_effect=fdopen_spy):
            wipe_write(filename).close()
        self.assertEqual(sizes, [len(original)])

    def test_wipe_write_block_device(self):
        """wipe_write() fills a block device, for which getsize() is 0"""
        size = 1024 * 1024 + 1234
        filename = self.write_file('fake_block_device', b'\xaa' * size)
        blockdev = mock.Mock(st_mode=stat.S_IFBLK | 0o660)
        with mock.patch('bleachbit.FileUtilities.getsize', return_value=0), \
                mock.patch('bleachbit.Wipe.os.fstat', return_value=blockdev):
            # Only for swap, not when shredding what looked like a file
            with self.assertRaises(OSError):
                wipe_write(filename)
            with open(filename, 'rb') as f:
                self.assertEqual(f.read(), b'\xaa' * size)
            wipe_write(filename, whole=True).close()
        with open(filename, 'rb') as f:
            self.assertEqual(f.read(), b'\x00' * size)

    @common.skipIfWindows
    def test_wipe_write_refuses_symlink(self):
        """wipe_write() must not follow a symlink to overwrite its target"""
        target = self.write_file('wipe_target', b'keepme' * 100)
        link = os.path.join(self.tempdir, 'wipe_link')
        os.symlink(target, link)
        with self.assertRaises(OSError):
            wipe_write(link)
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), b'keepme' * 100)

    def test_wipe_write_refuses_hard_link(self):
        """wipe_write() judges the opened file, so a hard link is refused"""
        target = self.write_file('wipe_hard_target', b'keepme' * 100)
        link = os.path.join(self.tempdir, 'wipe_hard_link')
        os.link(target, link)
        with self.assertRaises(OSError):
            wipe_write(link)
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), b'keepme' * 100)

    @common.skipIfWindows
    def test_wipe_write_hard_link_removed_after_open(self):
        """A hard link removed right after the open is refused as well"""
        target = self.write_file('wipe_race_target', b'keepme' * 100)
        link = os.path.join(self.mkdtemp(), 'wipe_race_link')
        os.link(target, link)
        real_fstat = os.fstat

        def unlink_then_fstat(fd):
            if os.path.lexists(link):
                os.unlink(link)
            return real_fstat(fd)
        with mock.patch('bleachbit.Wipe.os.fstat',
                        side_effect=unlink_then_fstat), \
                self.assertRaises(OSError):
            wipe_write(link)
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), b'keepme' * 100)

    @common.skipIfWindows
    def test_wipe_write_chmod_refuses_hard_link(self):
        """The chmod retry must not strip a hard-linked file's mode bits"""
        target = self.write_file('wipe_chmod_target', b'keepme' * 100)
        link = os.path.join(self.tempdir, 'wipe_chmod_link')
        os.link(target, link)
        # Unwritable forces the _make_writable() path, which would chmod
        # the inode shared with target
        os.chmod(link, 0o400)
        with self.assertRaises(OSError):
            wipe_write(link)
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o400)
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), b'keepme' * 100)

    @common.skipIfWindows
    def test_wipe_write_refuses_fifo(self):
        """wipe_write() does not block on a FIFO swapped in"""
        fifo = os.path.join(self.tempdir, 'wipe_fifo')
        os.mkfifo(fifo)
        with self.assertRaises(OSError):
            wipe_write(fifo)

    @common.skipIfWindows
    def test_wipe_write_unwritable_fifo(self):
        """wipe_write() does not block on an unwritable FIFO either"""
        fifo = os.path.join(self.tempdir, 'wipe_fifo_ro')
        os.mkfifo(fifo, 0o444)
        with self.assertRaises(OSError):
            wipe_write(fifo)

    @common.skipIfWindows
    def test_wipe_write_sparse(self):
        """wipe_write() does not allocate the holes of a sparse file"""
        filename = os.path.join(self.tempdir, 'wipe_sparse')
        with open(filename, 'wb') as f:
            f.truncate(64 * 1024 * 1024)
        if os.stat(filename).st_blocks * 512 >= 64 * 1024 * 1024:
            self.skipTest('no sparse files on this file system')
        self._skip_without_seek_data(filename)
        wipe_write(filename).close()
        st = os.stat(filename)
        self.assertEqual(st.st_size, 64 * 1024 * 1024)
        self.assertLess(st.st_blocks * 512, 1024 * 1024)

    def _skip_without_seek_data(self, filename):
        """Skip where lseek() cannot find the data in a file"""
        fd = os.open(filename, os.O_RDONLY)
        try:
            os.lseek(fd, 0, os.SEEK_HOLE)
        except (AttributeError, OSError):
            self.skipTest('no SEEK_HOLE on this file system')
        finally:
            os.close(fd)

    @common.skipIfWindows
    def test_wipe_write_data_after_hole(self):
        """wipe_write() overwrites data that sits past a hole"""
        filename = os.path.join(self.tempdir, 'wipe_hole_data')
        with open(filename, 'wb') as f:
            f.seek(4 * 1024 * 1024)
            f.write(b'SECRET' * 100)
        wipe_write(filename).close()
        with open(filename, 'rb') as f:
            f.seek(4 * 1024 * 1024)
            self.assertEqual(f.read(), b'\x00' * 600)
        self.assertEqual(os.path.getsize(filename), 4 * 1024 * 1024 + 600)

    def test_wipe_write_whole(self):
        """wipe_write() can overwrite what the file system calls a hole"""
        original = b'SECRET' * 100
        for whole in (False, True):
            with self.subTest(whole=whole), \
                    mock.patch('bleachbit.Wipe._data_extents', return_value=[]):
                filename = os.path.join(self.mkdtemp(), 'swapfile')
                self.write_file(filename, original)
                wipe_write(filename, whole=whole).close()
                with open(filename, 'rb') as f:
                    self.assertEqual(
                        f.read(), b'\0' * len(original) if whole else original)

    @common.skipUnlessWindows
    def test_wipe_write_read_only_windows(self):
        """wipe_write() clears the read-only attribute and overwrites"""
        filename = self.write_file('wipe_write_read_only_win',
                                   b'abcdefghij' * 100)
        os.chmod(filename, stat.S_IREAD)
        try:
            wipe_write(filename).close()
        finally:
            os.chmod(filename, stat.S_IREAD | stat.S_IWRITE)
        with open(filename, 'rb') as f:
            contents = f.read()
        self.assertEqual(contents, b'\x00' * 1000)

    @common.skipIfWindows
    def test_wipe_write_dir_fd_read_only(self):
        """wipe_write() with dir_fd changes the mode through a descriptor"""
        name = 'wipe_write_read_only'
        filename = self.write_file(name, b'abcdefghij' * 100)
        os.chmod(filename, 0o400)
        dir_fd = os.open(self.tempdir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with mock.patch('os.chmod', wraps=os.chmod) as mock_chmod:
                wipe_write(name, dir_fd).close()
        finally:
            os.close(dir_fd)
        if not common.have_root():
            mock_chmod.assert_called_once()
        for call in mock_chmod.call_args_list:
            self.assertIsInstance(call.args[0], int)
        os.chmod(filename, 0o600)
        with open(filename, 'rb') as f:
            contents = f.read()
        self.assertEqual(contents, b'\x00' * len(contents))
        self.assertGreaterEqual(len(contents), 1000)

    @common.skipIfWindows
    def test_wipe_write_dir_fd_unreadable(self):
        """wipe_write() with dir_fd changes the mode of an unreadable file"""
        if common.have_root():
            self.skipTest('root can open any file')
        name = 'wipe_write_unreadable'
        original = b'abcdefghij' * 100
        filename = self.write_file(name, original)
        os.chmod(filename, 0)
        dir_fd = os.open(self.tempdir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                os.chmod(name, 0, dir_fd=dir_fd, follow_symlinks=False)
            except (NotImplementedError, ValueError):
                # No fchmodat() that skips links, as before glibc 2.32
                with self.assertRaises(PermissionError):
                    wipe_write(name, dir_fd)
                wiped = False
            else:
                wipe_write(name, dir_fd).close()
                wiped = True
        finally:
            os.close(dir_fd)
        self.assertEqual(os.stat(filename).st_mode & 0o777,
                         0o200 if wiped else 0)
        os.chmod(filename, 0o600)
        with open(filename, 'rb') as f:
            contents = f.read()
        if wiped:
            self.assertEqual(contents, b'\x00' * len(contents))
            self.assertGreaterEqual(len(contents), len(original))
        else:
            self.assertEqual(contents, original)

    def test_wipe_contents(self):
        """Unit test for wipe_contents()"""

        original = b'abcdefghij' * 12345

        # truncates the file to zero bytes
        filename = self.write_file('wipe_contents_truncate', original)
        wipe_contents(filename)
        self.assertEqual(os.path.getsize(filename), 0)

    @common.skipUnlessWindows
    def test_wipe_contents_windows_admin_truncates_on_checked_handle(self):
        """The advanced wipe truncates without reopening the file afterward."""
        filename = self.write_file('wipe_contents_checked_handle', b'abc')
        # The tiny file needs no extent movement. Do not open a raw volume.
        with mock.patch('bleachbit.Wipe.IsUserAnAdmin', return_value=True), \
                mock.patch('bleachbit.WindowsWipe.obtain_readwrite',
                           return_value=None), \
                mock.patch('bleachbit.FileUtilities._open_nofollow_fd') as reopen:
            wipe_contents(filename)
        reopen.assert_not_called()
        self.assertEqual(os.path.getsize(filename), 0)

    @common.skipUnlessWindows
    def test_wipe_contents_windows_admin_locked_fallback_refuses_symlink(self):
        """wipe_contents() must not truncate through a symlink in the locked-file fallback

        When file_wipe() fails because the file is locked (winerror 32/33),
        wipe_contents() falls back to a plain truncate. That fallback must
        not follow a symlink planted at the path in the meantime.
        """
        filename = self.write_file('wipe_contents_locked_fallback', b'abc')
        # pylint: disable-next=possibly-used-before-assignment
        locked_error = pywintypes.error(32, 'CreateFile', 'locked')
        with mock.patch('bleachbit.Wipe.IsUserAnAdmin', return_value=True), \
                mock.patch('bleachbit.WindowsWipe.file_wipe',
                           side_effect=locked_error), \
                mock.patch('bleachbit.Wipe.os.path.islink',
                           side_effect=lambda p: p == filename):
            # pylint: disable-next=possibly-used-before-assignment
            with self.assertRaises(WindowsError):
                wipe_contents(filename)
        self.assertEqual(os.path.getsize(filename), 3)

    @common.skipUnlessWindows
    def test_wipe_contents_windows_admin_locked_fallback_still_works(self):
        """The locked-file fallback still truncates a normal (non-symlink) file"""
        filename = self.write_file('wipe_contents_locked_fallback_ok', b'abc')
        locked_error = pywintypes.error(32, 'CreateFile', 'locked')
        with mock.patch('bleachbit.Wipe.IsUserAnAdmin', return_value=True), \
                mock.patch('bleachbit.WindowsWipe.file_wipe',
                           side_effect=locked_error):
            with self.assertRaises(WindowsError):
                wipe_contents(filename)
        self.assertEqual(os.path.getsize(filename), 0)

    @common.skipUnlessWindows
    def test_wipe_contents_windows_admin_unsupported_file_system(self):
        """On a file system file_wipe() refuses, wipe_contents() overwrites and truncates"""
        filename = self.write_file('wipe_contents_refs', b'abc')
        with mock.patch('bleachbit.Wipe.IsUserAnAdmin', return_value=True), \
                mock.patch('bleachbit.WindowsWipe.GetVolumeInformation',
                           return_value=('', 0, 255, 0, 'ReFS')), \
                mock.patch('bleachbit.Wipe.wipe_write',
                           wraps=Wipe.wipe_write) as mock_wipe_write:
            with self.assertWarns(UserWarning):
                wipe_contents(filename)
        mock_wipe_write.assert_called_once_with(filename)
        self.assertEqual(os.path.getsize(filename), 0)

    def wipe_name_helper(self, filename):
        """Helper for test_wipe_name()"""

        self.assertExists(filename)

        # test
        newname = wipe_name(filename)
        self.assertEqual(len(filename), len(newname))
        self.assertNotExists(filename)
        self.assertExists(newname)

        # clean
        os.remove(newname)
        self.assertNotExists(newname)

    def test_wipe_name(self):
        """Unit test for wipe_name()"""

        # create test file with moderately long name
        filename = self.write_file('bleachbit-test-wipe' + '0' * 50)
        self.wipe_name_helper(filename)

        # create file with short name in temporary directory with long name
        if bleachbit.IS_WINDOWS:
            # In Windows, the maximum path length is 260 characters
            # https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file#maximum-path-length-limitation
            dir0len = 100
            dir1len = 5
        else:
            dir0len = 210
            dir1len = 210
        filelen = 10

        dir0 = self.mkdtemp(prefix="0" * dir0len)
        self.assertExists(dir0)

        dir1 = self.mkdtemp(prefix="1" * dir1len, dir=dir0)
        self.assertExists(dir1)

        filename = self.write_file(os.path.join(dir1, '2' * filelen))
        self.wipe_name_helper(filename)
        self.assertExists(dir0)
        self.assertExists(dir1)

        # wipe a directory name
        dir1new = wipe_name(dir1)
        self.assertEqual(len(dir1), len(dir1new))
        self.assertNotExists(dir1)
        self.assertExists(dir1new)
        os.rmdir(dir1new)

        # wipe the directory
        os.rmdir(dir0)
        self.assertNotExists(dir0)

    def test_wipe_name_when_basic_characters_exist(self):
        """Unit test for wipe_name() when basic characters exist"""
        testdir = self.mkdtemp()
        filenames = []
        # This tests that FILENAME_CHARS characters are valid for filenames.
        for char in Wipe.FILENAME_CHARS:
            if char == '.':
                continue
            filename = os.path.join(testdir, char)
            self.write_file(filename)
            self.assertExists(filename)
            filenames.append(filename)

        # Verify that FILENAME_CHARS contains uppercase letters on case-sensitive
        # file systems, and that all test filenames are unique (case-insensitively)
        # on case-insensitive file systems to avoid collisions.
        if bleachbit.FS_CASE_SENSITIVE:
            self.assertTrue(any(char.isupper()
                            for char in Wipe.FILENAME_CHARS))
        else:
            basenames = [os.path.basename(filename) for filename in filenames]
            self.assertEqual(len(basenames), len(
                set(name.lower() for name in basenames)))

        filename = filenames[0]
        newname = wipe_name(filename)
        self.assertEqual(filename, newname)
        self.assertExists(newname)

    def test_wipe_name_rejects_windows_invalid_names(self):
        """Unit test for wipe_name() with Windows-invalid names"""
        filename = self.write_file('orig')
        expected = os.path.join(self.tempdir, 'good')

        bad_list = ['bad.', 'bad ', 'COM1', 'bad?']
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(Wipe, 'IS_WINDOWS', True))
            stack.enter_context(mock.patch.object(
                Wipe, '__random_string', side_effect=bad_list + ['good']))
            if not IS_WINDOWS:
                # The Windows rename goes through a handle
                stack.enter_context(mock.patch(
                    'bleachbit.Windows.rename_in_place',
                    side_effect=os.rename))
            newname = wipe_name(filename)

        self.assertEqual(expected, newname)
        self.assertNotExists(filename)
        for bad_item in bad_list:
            self.assertNotExists(os.path.join(self.tempdir, bad_item))
        self.assertExists(newname)

    @common.skipIfWindows
    def test_wipe_name_allows_windows_reserved_names_on_linux(self):
        """Unit test for wipe_name() with Windows-reserved names on Linux"""
        filename = self.write_file('abc')
        expected = os.path.join(self.tempdir, 'CON')

        with mock.patch.object(Wipe, '__random_string', return_value='CON'):
            newname = wipe_name(filename)

        self.assertEqual(expected, newname)
        self.assertNotExists(filename)
        self.assertExists(newname)

    def test_wipe_name_non_retryable_error(self):
        """Give up early when rename() fails with non-retryable error"""
        for errnum in (errno.EACCES, errno.EPERM, errno.EROFS):
            with self.subTest(errnum=errnum):
                filename = self.write_file(f'orig{errnum}')
                expected = os.path.join(self.tempdir, f'fail{errnum}')
                rename_error = OSError(errnum, os.strerror(errnum))
                if IS_WINDOWS:
                    rename_patch = mock.patch(
                        'bleachbit.Windows.rename_in_place',
                        side_effect=rename_error)
                else:
                    rename_patch = mock.patch.object(
                        Wipe.os, 'rename', side_effect=rename_error)

                self.assertNotExists(expected)
                with mock.patch.object(
                        Wipe, '__random_string',
                        return_value=f'fail{errnum}'), \
                        rename_patch as rename_mock:
                    newname = wipe_name(filename)

                self.assertEqual(filename, newname)
                self.assertExists(filename)
                self.assertNotExists(expected)
                self.assertEqual(1, rename_mock.call_count)

    @unittest.skipUnless(os.getenv('ALLTESTS') is not None,
                         'warning: skipping long test test_wipe_path() because'
                         ' environment variable ALLTESTS not set')
    def test_wipe_path(self):
        """Unit test for wipe_path()"""

        for _ret in wipe_path(self.tempdir):
            # no idle handler
            pass

    def test_wipe_path_fast(self):
        """Unit test for wipe_path() with fast mode

        This test runs three iterations of the generator and then
        aborts. The idle clock is mocked forward on every check so
        this doesn't depend on how fast the real disk/quota fills,
        which varies a lot between CI runners.
        """
        counter = 0
        with mock.patch('bleachbit.Wipe.time.time', side_effect=itertools.count(0, 3)):
            for _i in wipe_path(self.tempdir, True):
                counter += 1
                if counter >= 3:
                    break
        self.assertGreater(counter, 0)

    def test_wipe_path_world_writable_warns(self):
        """wipe_path() warns when the shred drive is world-writable

        The clock is mocked so the first yield comes after one block
        instead of after two seconds of filling the disk, which starves
        the other xdist workers.
        """
        with mock.patch('bleachbit.Wipe.IS_POSIX', True), \
                mock.patch('bleachbit.PathUtils.is_world_writable', return_value=True), \
                mock.patch('bleachbit.Wipe.time.time',
                           side_effect=itertools.count(0, 3)), \
                self.assertLogs('bleachbit.Wipe', level='WARNING') as cm:
            for _ret in wipe_path(self.tempdir, True):
                break
        self.assertTrue(any('unsafe' in m for m in cm.output))

    def _make_mock_file(self, name='/tmp/empty_abc123'):
        """Return a mock file object for wipe_path tests"""
        mock_file = mock.Mock()
        mock_file.name = name
        mock_file.tell.return_value = 0
        mock_file.fileno.return_value = -1
        mock_file.write.return_value = 65536
        mock_file.flush.return_value = None
        mock_file.close.return_value = None
        return mock_file

    def _wipe_path_common_mocks(self, fs_type='ntfs', read_only=False):
        """Return an ExitStack with the common wipe_path mocks applied.

        Each test can extend the returned stack with additional patches
        via ``stack.enter_context(...)``.
        """
        stack = ExitStack()
        stack.enter_context(mock.patch(
            'bleachbit.Wipe.os.path.isdir', return_value=True))
        stack.enter_context(mock.patch(
            'bleachbit.FileUtilities.get_filesystem_type',
            return_value=FilesystemInfo(fs_type, 'none', read_only)))
        stack.enter_context(mock.patch(
            'bleachbit.FileUtilities.free_space', return_value=0))
        stack.enter_context(mock.patch('bleachbit.Wipe.sync'))
        # There is no statvfs on Windows, so create it.
        stack.enter_context(mock.patch(
            'bleachbit.Wipe.os.statvfs', create=True))
        stack.enter_context(mock.patch('bleachbit.Wipe.os.fsync'))
        stack.delete_mock = stack.enter_context(
            mock.patch('bleachbit.FileUtilities.delete'))
        return stack

    def test_wipe_path_not_directory(self):
        """Non-directory path should return early"""
        with mock.patch('bleachbit.FileUtilities.get_filesystem_type',
                        return_value=FilesystemInfo('ntfs', 'none', False)), \
                mock.patch('bleachbit.Wipe.os.path.isdir', return_value=False):
            results = list(wipe_path('/not-a-directory'))
        self.assertEqual(results, [])

    def test_wipe_path_fitrim(self):
        """Test fitrim is called for ext4/btrfs but not other filesystems"""
        for fs_type, should_call_fitrim in [('ext4', True), ('btrfs', True), ('ntfs', False)]:
            with self.subTest(fs_type=fs_type):
                mock_file = self._make_mock_file()
                mock_file.write.side_effect = IOError(
                    errno.EFBIG, 'File too large')
                with self._wipe_path_common_mocks(fs_type=fs_type) as stack:
                    mock_fitrim = stack.enter_context(
                        mock.patch('bleachbit.Wipe.fitrim'))
                    stack.enter_context(mock.patch(
                        'bleachbit.Wipe.tempfile.NamedTemporaryFile', return_value=mock_file))
                    list(wipe_path(self.tempdir))
                if should_call_fitrim:
                    mock_fitrim.assert_called_once()
                else:
                    mock_fitrim.assert_not_called()

    def test_wipe_path_tempfile_enametoolong_retry(self):
        """Temporary file creation retries with shorter name on ENAMETOOLONG"""
        mock_file = self._make_mock_file()
        mock_file.write.side_effect = IOError(errno.EFBIG, 'File too large')
        ntf_mock = mock.Mock()
        ntf_mock.side_effect = [
            OSError(errno.ENAMETOOLONG, 'File name too long'),
            mock_file
        ]
        with self._wipe_path_common_mocks() as stack:
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', ntf_mock))
            list(wipe_path(self.tempdir))
        self.assertEqual(ntf_mock.call_count, 2)
        first_suffix = ntf_mock.call_args_list[0][1]['suffix']
        second_suffix = ntf_mock.call_args_list[1][1]['suffix']
        self.assertEqual(len(first_suffix), 185)
        self.assertEqual(len(second_suffix), 180)

    def test_wipe_path_suffix_without_trailing_dot_on_windows(self):
        """On Windows the temporary file name never ends in a dot

        Windows drops the dot from the name it creates, so deleting
        f.name afterwards would miss the file.
        """
        mock_file = self._make_mock_file()
        mock_file.write.side_effect = IOError(errno.EFBIG, 'File too large')
        ntf_mock = mock.Mock(return_value=mock_file)
        suffixes = iter(['a' * 184 + '.', 'b' * 185])
        with self._wipe_path_common_mocks() as stack:
            stack.enter_context(mock.patch('bleachbit.Wipe.IS_WINDOWS', True))
            stack.enter_context(mock.patch.object(
                Wipe, '__random_string',
                side_effect=lambda _length: next(suffixes)))
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', ntf_mock))
            list(wipe_path(self.tempdir))
        ntf_mock.assert_called_once()
        self.assertEqual(ntf_mock.call_args[1]['suffix'], 'b' * 185)

    def test_wipe_path_write_enospc(self):
        """Write loop handles ENOSPC by reducing block size"""
        mock_file = self._make_mock_file()
        call_count = 0

        def side_effect(data):
            nonlocal call_count
            call_count += 1
            if call_count == 1 and len(data) == 65536:
                raise IOError(errno.ENOSPC, 'No space left on device')
            if call_count == 2:
                return len(data)
            raise IOError(errno.EFBIG, 'File too large')
        mock_file.write.side_effect = side_effect
        with self._wipe_path_common_mocks(), \
                mock.patch('bleachbit.Wipe.tempfile.NamedTemporaryFile', return_value=mock_file):
            list(wipe_path(self.tempdir))
        self.assertGreaterEqual(mock_file.write.call_count, 2)
        first_call_len = len(mock_file.write.call_args_list[0][0][0])
        second_call_len = len(mock_file.write.call_args_list[1][0][0])
        self.assertEqual(first_call_len, 65536)
        self.assertEqual(second_call_len, 32768)

    def test_wipe_path_write_persistent_edquot(self):
        """Persistent EDQUOT (even at 1-byte blocks) stops the outer loop.

        When every write fails with EDQUOT (errno 122, "Disk quota
        exceeded"), the inner loop halves the block down to 1 byte and
        then sets ``disk_full`` so the outer loop breaks instead of
        spinning forever creating empty temp files.

        This reproduces a scenario seen on on Linux with /tmp on a small tmpfs
        using usrquota with a significant gap between available space and the
        quota. Other processes (like other tests running in parallel with
        pytest-xdist) failed when not being able to write to /tmp.

        In this test, ``NamedTemporaryFile`` is allowed to create one file and
        then raises EDQUOT. With the fix, ``disk_full`` breaks the outer loop
        after the first file, so ``NamedTemporaryFile`` is called exactly once.
        Without the fix, the outer loop would call it again.
        """
        mock_file = self._make_mock_file()
        mock_file.write.side_effect = IOError(
            errno.EDQUOT, 'Disk quota exceeded')
        mock_file.tell.return_value = 0
        ntf_calls = [0]

        # ntf=NamedTemporaryFile
        def ntf_side_effect(*_args, **_kwargs):
            ntf_calls[0] += 1
            if ntf_calls[0] == 1:
                return mock_file
            raise OSError(errno.EDQUOT, 'Disk quota exceeded')
        with self._wipe_path_common_mocks() as stack:
            # Simulate EDQUOT despite adequete free space
            stack.enter_context(mock.patch(
                'bleachbit.FileUtilities.free_space', return_value=196 * 1024 * 1024))
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', side_effect=ntf_side_effect))
            list(wipe_path(self.tempdir))
        # With the fix, disk_full breaks the outer loop after the first file.
        self.assertEqual(ntf_calls[0], 1)
        # Block was halved down to 1 byte before giving up.
        last_call_len = len(mock_file.write.call_args_list[-1][0][0])
        self.assertEqual(last_call_len, 1)

    def test_wipe_path_fsync_edquot(self):
        """EDQUOT from fsync stops the outer loop."""
        mock_file = self._make_mock_file()
        mock_file.write.side_effect = IOError(errno.EFBIG, 'File too large')
        ntf_mock = mock.Mock(side_effect=[
            mock_file,
            AssertionError('wipe_path created another temporary file')
        ])
        with self._wipe_path_common_mocks() as stack:
            stack.enter_context(mock.patch(
                'bleachbit.FileUtilities.free_space', return_value=196 * 1024 * 1024))
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', ntf_mock))
            fsync_mock = stack.enter_context(mock.patch(
                'bleachbit.Wipe.os.fsync', side_effect=[
                    OSError(errno.EDQUOT, 'Disk quota exceeded'), None]))
            list(wipe_path(self.tempdir))
        self.assertEqual(fsync_mock.call_count, 2)
        self.assertEqual(ntf_mock.call_count, 1)

    def test_wipe_path_fat32_file_size_limit(self):
        """FAT32 caps each wipe file below 4 GiB and starts another file

        psutil reports 'FAT32' (uppercase) on Windows and 'vfat' on Linux;
        both must trigger the 4 GiB limit. On Windows, writing past 4 GiB
        raises ENOSPC rather than EFBIG, which would otherwise be misread
        as a full disk and stop the wipe early.
        """
        for fs_type in ('vfat', 'FAT32'):
            with self.subTest(fs_type=fs_type):
                mock_file1 = self._make_mock_file()
                mock_file1.write = _CountingWrite(65536)
                mock_file2 = self._make_mock_file()
                mock_file2.write.side_effect = IOError(
                    errno.ENOSPC, 'No space left on device')
                ntf_mock = mock.Mock(side_effect=[mock_file1, mock_file2])
                with self._wipe_path_common_mocks(fs_type=fs_type) as stack:
                    stack.enter_context(mock.patch(
                        'bleachbit.FileUtilities.free_space',
                        return_value=8 * 1024 * 1024 * 1024))
                    stack.enter_context(mock.patch(
                        'bleachbit.Wipe.tempfile.NamedTemporaryFile', ntf_mock))
                    list(wipe_path(self.tempdir))
                # Each write adds 64 KiB until writtensize reaches
                # 4 GiB - 64 KiB, then the loop breaks for a new file.
                self.assertEqual(65535, mock_file1.write.call_count)
                # A second file was opened after the first hit the limit.
                self.assertEqual(2, ntf_mock.call_count)

    def test_wipe_path_write_efbig(self):
        """Write loop handles EFBIG by breaking"""
        mock_file = self._make_mock_file()
        mock_file.write.side_effect = IOError(errno.EFBIG, 'File too large')
        with self._wipe_path_common_mocks(), \
                mock.patch('bleachbit.Wipe.tempfile.NamedTemporaryFile', return_value=mock_file):
            list(wipe_path(self.tempdir))
        mock_file.write.assert_called_once()

    def test_wipe_path_flush_enospc(self):
        """Flush handles ENOSPC without error"""
        mock_file = self._make_mock_file()
        write_call_count = 0

        def write_side_effect(data):
            nonlocal write_call_count
            write_call_count += 1
            if write_call_count == 1:
                return len(data)
            raise IOError(errno.EFBIG, 'File too large')
        mock_file.write.side_effect = write_side_effect
        mock_file.flush.side_effect = IOError(
            errno.ENOSPC, 'No space left on device')
        with self._wipe_path_common_mocks(), \
                mock.patch('bleachbit.Wipe.tempfile.NamedTemporaryFile', return_value=mock_file):
            list(wipe_path(self.tempdir))
        self.assertGreaterEqual(mock_file.flush.call_count, 1)

    def test_wipe_path_idle_yields_eta(self):
        """idle=True yields estimate completion tuples"""
        mock_file = self._make_mock_file()
        write_call_count = 0

        def write_side_effect(data):
            nonlocal write_call_count
            write_call_count += 1
            if write_call_count == 1:
                return len(data)
            raise IOError(errno.EFBIG, 'File too large')
        mock_file.write.side_effect = write_side_effect

        def time_side_effect():
            if write_call_count == 0:
                return 0.0
            if write_call_count == 1:
                return 3.0
            return 4.0
        with self._wipe_path_common_mocks() as stack:
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', return_value=mock_file))
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.time.time', side_effect=time_side_effect))
            results = list(wipe_path(self.tempdir, idle=True))
        self.assertGreater(len(results), 0)
        for result in results:
            self.assertIsInstance(result, tuple)
            self.assertEqual(len(result), 3)

    @common.skipIfWindows
    def test_is_wipe_path_readonly_posix(self):
        """is_wipe_path_readonly on POSIX"""
        tests = [
            ('/', IS_MAC),
            ('/bin', IS_MAC),
            ('/dev', True),
            ('/etc', False),
            ('/var', False),
            ('/tmp', False),
            (os.path.expanduser('~'), False),
        ]
        # macOS does not have /proc
        # Linux has /dev/shm
        for path, expected in [('/proc', True), ('/dev/shm', True)]:
            if os.path.isdir(path):
                tests.append((path, expected))
        if IS_MAC:
            tests.extend([
                ('/System', True),
                ('/System/Library', True),
            ])
        if bleachbit.IS_LINUX:
            # squashfs for snap is a common read-only mount point.
            for part in psutil.disk_partitions(all=False):
                if get_filesystem_type(part.mountpoint).is_readonly:
                    tests.append((part.mountpoint, True))
                    break
        for (pathname, bool_expected) in tests:
            self.assertEqual(
                is_wipe_path_readonly(pathname), bool_expected, pathname)

    def test_wipe_path_readonly_drive(self):
        """wipe_path() returns early on a real read-only CD-ROM drive"""
        mounts = common.cdrom_mountpoints()
        if 'GITHUB_ACTIONS' in os.environ and (
                bleachbit.IS_LINUX or bleachbit.IS_WINDOWS):
            self.assertTrue(
                mounts, 'Expected a mounted CD-ROM drive in CI')
        if not mounts:
            self.skipTest('no CD-ROM drive present')
        for mountpoint in mounts:
            with self.subTest(mountpoint=mountpoint):
                self.assertTrue(is_wipe_path_readonly(mountpoint))
                with self.assertLogs('bleachbit.Wipe', level='WARNING') as cm:
                    results = list(wipe_path(mountpoint))
                self.assertEqual(results, [])
                self.assertTrue(any('read-only' in m for m in cm.output))

    def test_wipe_path_readonly_drive_detection_missed(self):
        """wipe_path() stops cleanly when a read-only drive is not detected

        Stubs get_filesystem_type() to report a real CD-ROM as an unknown,
        writable file system, so the real OS errors from creating a file on
        read-only media exercise the fallback path: on Windows, tempfile
        retries PermissionError up to the bounded TMP_MAX and then raises
        EEXIST; on POSIX, os.open fails immediately with EROFS.
        """
        if not (mounts := common.cdrom_mountpoints()):
            self.skipTest('no CD-ROM drive present')
        tmp_max_before = tempfile.TMP_MAX
        for mountpoint in mounts:
            with self.subTest(mountpoint=mountpoint):
                # Never write-test media that might actually be writable.
                self.assertTrue(get_filesystem_type(mountpoint).is_readonly)
                with mock.patch(
                        'bleachbit.FileUtilities.get_filesystem_type',
                        return_value=FilesystemInfo('unknown', 'none', False)), \
                        self.assertLogs('bleachbit.Wipe', level='WARNING') as cm:
                    results = list(wipe_path(mountpoint))
                self.assertEqual(results, [])
                self.assertTrue(any('read-only' in m for m in cm.output))
        self.assertEqual(tempfile.TMP_MAX, tmp_max_before)

    def test_wipe_path_tempfile_write_denied(self):
        """Write-denied errors creating the temp file stop wiping cleanly.

        On POSIX a read-only mount raises EROFS. On Windows, where a
        read-only mount is not always detected, tempfile turns EACCES or
        EPERM into EEXIST after its bounded retries. The real errors are
        exercised by test_wipe_path_readonly_drive_detection_missed().
        """
        denied = (errno.EACCES, errno.EPERM, errno.EEXIST) \
            if bleachbit.IS_WINDOWS else (errno.EROFS,)
        for errnum in denied:
            with self.subTest(errnum=errnum):
                ntf_mock = mock.Mock(side_effect=OSError(
                    errnum, os.strerror(errnum)))
                with self._wipe_path_common_mocks() as stack:
                    stack.enter_context(mock.patch(
                        'bleachbit.Wipe.tempfile.NamedTemporaryFile', ntf_mock))
                    with self.assertLogs('bleachbit.Wipe', level='WARNING'):
                        results = list(wipe_path(self.tempdir))
                self.assertEqual(results, [])
                ntf_mock.assert_called_once()

    @common.skipIfWindows
    def test_wipe_path_tempfile_permission_denied_raises(self):
        """On POSIX, EACCES/EPERM creating the temp file propagate.

        A read-only mount gives EROFS, not EACCES, so these errnos mean a
        genuine permission problem rather than a missed read-only mount.
        """
        for errnum in (errno.EACCES, errno.EPERM):
            with self.subTest(errnum=errnum):
                ntf_mock = mock.Mock(side_effect=OSError(
                    errnum, os.strerror(errnum)))
                with self._wipe_path_common_mocks() as stack:
                    stack.enter_context(mock.patch(
                        'bleachbit.Wipe.tempfile.NamedTemporaryFile', ntf_mock))
                    with self.assertRaises(OSError):
                        list(wipe_path(self.tempdir))
                ntf_mock.assert_called_once()

    def test_wipe_path_full_writable_fs_still_attempts(self):
        """A writable mount with 0 free space still tries to wipe.

        Guards the early-out from keying off 0 free space; the
        read-only flag decides whether to wipe.
        """
        ntf_mock = mock.Mock(side_effect=OSError(
            errno.EDQUOT, 'Disk quota exceeded'))
        with self._wipe_path_common_mocks(fs_type='ntfs', read_only=False) as stack:
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', ntf_mock))
            list(wipe_path(self.tempdir))
        ntf_mock.assert_called_once()

    def test_wipe_path_cleanup_finally(self):
        """Cleanup runs in finally even when truncate_f fails"""
        mock_file = self._make_mock_file()
        mock_file.write.side_effect = IOError(errno.EFBIG, 'File too large')
        with self._wipe_path_common_mocks() as stack:
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', return_value=mock_file))
            stack.enter_context(mock.patch(
                'bleachbit.FileUtilities.truncate_f', side_effect=RuntimeError('boom')))
            list(wipe_path(self.tempdir))
        mock_file.close.assert_called_once()
        stack.delete_mock.assert_called_once_with(
            mock_file.name, allow_shred=False, ignore_missing=True)

    def test_wipe_path_abort_does_not_shred(self):
        """An abort deletes the untruncated wipe file without shredding it"""
        mock_file = self._make_mock_file()
        with self._wipe_path_common_mocks() as stack:
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.tempfile.NamedTemporaryFile', return_value=mock_file))
            stack.enter_context(mock.patch(
                'bleachbit.Wipe.time.time', side_effect=itertools.count(0, 3)))
            truncate_mock = stack.enter_context(
                mock.patch('bleachbit.FileUtilities.truncate_f'))
            gen = wipe_path(self.tempdir, idle=True)
            next(gen)
            gen.close()
        truncate_mock.assert_not_called()
        stack.delete_mock.assert_called_once_with(
            mock_file.name, allow_shred=False, ignore_missing=True)
