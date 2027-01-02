# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
File wiping
"""

import atexit
import ctypes
import errno
import os
import stat
import string
import struct
import tempfile
import time
import warnings
import logging

import bleachbit
from bleachbit import IS_LINUX, IS_MAC, IS_POSIX, IS_WINDOWS
from bleachbit.Language import get_text as _

if IS_WINDOWS:
    # pylint: disable=import-error
    from win32com.shell.shell import IsUserAnAdmin

if IS_POSIX:
    import fcntl

logger = logging.getLogger(__name__)

# Same buffer size as WindowsWipe.py.
WRITE_BUF_SIZE = 512 * 1024     # 512 kilobytes
ZERO_FILL_BUFFER = bytes(WRITE_BUF_SIZE)

FILENAME_CHARS = string.ascii_lowercase + \
    string.digits + '_.-+~!@#$%^&()=[]{},'
if bleachbit.FS_CASE_SENSITIVE:
    FILENAME_CHARS += string.ascii_uppercase

WINDOWS_RESERVED_FILENAMES = {
    'CON',
    'PRN',
    'AUX',
    'NUL',
    'CONIN$',
    'CONOUT$',
}
WINDOWS_RESERVED_FILENAMES.update(
    {'COM%d' % number for number in range(1, 10)})
WINDOWS_RESERVED_FILENAMES.update(
    {'LPT%d' % number for number in range(1, 10)})


def __random_string(length):
    """Return random alphanumeric characters of given length"""
    # Keep secrets off the startup path: it drags in hmac and _hashlib
    import secrets  # pylint: disable=import-outside-toplevel
    return ''.join(secrets.choice(FILENAME_CHARS)
                   for i in range(length))


def __valid_random_filename(filename):
    """Check if a filename is valid for use as a temporary file.

    This function is intended for limited scope for use with
    __random_string(), so this function assumes

        - Input characters are limited to FILENAME_CHARS.
        - No null bytes, path separators, or low ASCII characters.
        - The argument is a filename (not a path).

    On Windows, this checks for invalid characters, reserved names, and other
    restrictions.
    """
    if not filename:
        return False
    if filename in ('.', '..'):
        return False
    if not IS_WINDOWS:
        return True
    if filename.endswith((' ', '.')):
        return False
    # After updating to Python 3.13, use os.path.isreserved() here.
    if filename.rstrip(' .').split('.', 1)[0].upper() in WINDOWS_RESERVED_FILENAMES:
        return False
    if set(filename) & set('<>:"/\\|?*'):
        return False
    return True


def detect_orphaned_wipe_files(shred_drives=None):
    """Detect orphaned temporary files from interrupted wipe_path operations.

    These files are created by wipe_path() to fill free disk space with zeros.

    Pass shred_drives from a worker thread: Options.get_list() is not locked.

    Detection criteria:
    - Located in directories from options shred_drives
    - Filename starts with 'empty_'
    - Filename has >100 characters (due to random suffix)
    - Contains only null bytes when sampled

    A dot does not rule a file out: the random suffix often contains one.

    Returns:
        list: Paths to detected orphaned wipe files
    """
    orphaned_files = []

    if shred_drives is None:
        from bleachbit.Options import options
        shred_drives = options.get_list('shred_drives')
    if not shred_drives:
        return orphaned_files

    for drive_path in shred_drives:
        if not os.path.isdir(drive_path):
            continue
        try:
            for entry in os.scandir(drive_path):
                if not entry.is_file():
                    continue
                filename = entry.name
                # Check criteria: starts with 'empty_', >100 chars
                if not filename.startswith('empty_'):
                    continue
                if len(filename) <= 100:
                    continue
                # Read a small sample to check for null bytes
                try:
                    with open(entry.path, 'rb') as f:
                        sample = f.read(4096)
                        if sample and not sample.strip(b'\0'):
                            orphaned_files.append(entry.path)
                except (IOError, OSError) as e:
                    logger.debug('Could not read file %s: %s', entry.path, e)
        except (IOError, OSError) as e:
            logger.debug('Could not scan directory %s: %s', drive_path, e)

    return orphaned_files


def fitrim(pathname):
    """Perform FITRIM (fstrim) to discard unused blocks on a supported filesystem

    pathname: path to directory
    """
    if not IS_POSIX:
        return False

    fitrim_id = 0xC0185879
    try:

        try:
            # Open the directory
            fd = os.open(pathname, os.O_RDONLY)
            # Get filesystem stats to determine range
            stats = os.statvfs(pathname)

            # struct fstrim_range {
            #     __u64 start;
            #     __u64 len;
            #     __u64 minlen;
            # };
            # Set range to the entire filesystem
            trim_range = struct.pack(
                'QQQ', 0, stats.f_blocks * stats.f_bsize, 0)
            # pylint: disable-next=possibly-used-before-assignment
            fcntl.ioctl(fd, fitrim_id, trim_range)
            logger.debug(
                "Successfully performed FITRIM on filesystem at %s", pathname)
            return True
        finally:
            os.close(fd)
    except Exception as e:
        if os.geteuid() == 0:
            logger.info("FITRIM failed: %s", e)
        else:
            logger.debug("FITRIM failed: %s", e)
        return False


def sync():
    """Flush file system buffers. sync() is different than fsync()"""
    if IS_LINUX or IS_MAC:
        # dlopen() of a bare name searches the working directory on macOS
        os.sync()
    elif IS_WINDOWS:
        # pylint: disable=protected-access
        ctypes.cdll.LoadLibrary('msvcrt.dll')._flushall()


def _make_writable(path, dir_fd, error):
    """chmod a shred target through a descriptor, so a link swapped in
    is not followed; error is what the open raised"""
    try:
        # O_NONBLOCK: a FIFO swapped in must not hang the open
        chmod_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW |
                           getattr(os, 'O_NONBLOCK', 0), dir_fd=dir_fd)
    except OSError:
        # Not readable either: fchmodat() without following a link
        try:
            os.chmod(path, 0o200, dir_fd=dir_fd, follow_symlinks=False)
        except (NotImplementedError, ValueError):
            raise error from None
        return
    try:
        st = os.fstat(chmod_fd)
        # A link swapped in shares its inode with another name: refuse
        # like wipe_write() does instead of stripping its read bits
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise error
        os.chmod(chmod_fd, 0o200)  # user write only
    finally:
        os.close(chmod_fd)


def _data_extents(fd, st):
    """Return the (start, end) ranges of a regular file that hold data

    Zeros into the holes of a sparse file could fill the disk. Where the
    file system cannot tell, or the data sits elsewhere (compressed on
    macOS), the whole file counts.
    """
    size = st.st_size
    if size == 0:
        return []
    if not hasattr(os, 'SEEK_DATA') or \
            getattr(st, 'st_flags', 0) & getattr(stat, 'UF_COMPRESSED', 0):
        return [(0, size)]
    extents = []
    offset = 0
    try:
        while offset < size:
            try:
                start = os.lseek(fd, offset, os.SEEK_DATA)
            except OSError as e:
                if e.errno == errno.ENXIO:
                    # Only a hole up to the end
                    break
                raise
            end = min(os.lseek(fd, start, os.SEEK_HOLE), size)
            extents.append((start, end))
            offset = end
    except OSError:
        # Not supported here, as on WSL 1
        return [(0, size)]
    return extents


def _only_name(fd, st, path, dir_fd=None):
    """Return whether path is the one name of the file opened as fd

    A hard link to somebody else's file that is removed right after the
    open leaves a link count of one, but then the name is gone too.
    """
    if st.st_nlink > 1:
        return False
    if not IS_POSIX:
        return True
    try:
        named = os.lstat(path, dir_fd=dir_fd)
    except OSError:
        return False
    return os.path.samestat(st, named) and os.fstat(fd).st_nlink == 1


def wipe_write(path, dir_fd=None, whole=False):
    """Overwrite a file's contents with zeros without truncating it.

    With whole, also write where the file system reports a hole, and
    fill a block device, as for swap.

    Return the open file handle; the caller must close it."""
    from bleachbit.FileUtilities import (
        getsize, _islink, _open_nofollow_fd, _remove_windows_readonly)
    size = getsize(path, dir_fd)
    # O_TRUNC would free the blocks before any zeros land on them, and
    # O_NONBLOCK keeps a FIFO swapped in from hanging the open
    flags = os.O_WRONLY | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = _open_nofollow_fd(path, flags, dir_fd=dir_fd)
    except OSError as e:
        if IS_WINDOWS:
            # A guard's refusal has no winerror. Only retry a Win32
            # access denial, clearing read-only through a checked handle.
            if getattr(e, 'winerror', None) != 5 or \
                    not _remove_windows_readonly(path):
                raise
        else:
            if e.errno != errno.EACCES or _islink(path, dir_fd):
                raise
            _make_writable(path, dir_fd, e)
        fd = _open_nofollow_fd(path, flags, dir_fd=dir_fd)
    st = os.fstat(fd)
    # Decide on what was opened, not on the name checked before. A device
    # found where a file was is never filled.
    if not (stat.S_ISREG(st.st_mode)
            or whole and stat.S_ISBLK(st.st_mode)) or \
            stat.S_ISREG(st.st_mode) and \
            not _only_name(fd, st, path, dir_fd):
        os.close(fd)
        raise OSError(errno.EACCES, 'refusing to overwrite', path)
    extents = None
    if stat.S_ISREG(st.st_mode):
        size = st.st_size
        if not whole:
            extents = _data_extents(fd, st)
    if IS_POSIX:
        fcntl.fcntl(fd, fcntl.F_SETFL,
                    fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
    f = os.fdopen(fd, 'wb')
    try:
        if stat.S_ISBLK(st.st_mode):
            # getsize() is 0 for a device node, such as a swap partition
            size = f.seek(0, os.SEEK_END)
            f.seek(0)
        if extents is None:
            extents = [(0, size)]
        blanks = memoryview(ZERO_FILL_BUFFER)
        for start, end in extents:
            f.seek(start)
            size = end - start
            while size > 0:
                f.write(blanks[:min(size, WRITE_BUF_SIZE)])
                size -= WRITE_BUF_SIZE
        f.flush()  # flush to OS buffer
        os.fsync(f.fileno())  # force write to disk
    except BaseException:
        f.close()
        raise
    return f


def wipe_contents(path, dir_fd=None):
    """Wipe files contents

    https://en.wikipedia.org/wiki/Data_remanence
    2006 NIST Special Publication 800-88 (p. 7): "Studies have
    shown that most of today's media can be effectively cleared
    by one overwrite"

    dir_fd is POSIX only.
    """
    from bleachbit.FileUtilities import truncate_f

    # pylint: disable-next=possibly-used-before-assignment
    if IS_WINDOWS and IsUserAnAdmin():
        # The import placement here avoids a circular import.
        from bleachbit.WindowsWipe import file_wipe, UnsupportedFileSystemError
        from bleachbit.FileUtilities import pywinerror
        try:
            file_wipe(path, truncate=True)
        except pywinerror as e:
            # 32=The process cannot access the file because it is being used by another process.
            # 33=The process cannot access the file because another process has
            # locked a portion of the file.
            if not e.winerror in (32, 33):
                # handle only locking errors
                raise
            # Try to truncate the file. This makes the behavior consistent
            # with Linux and with Windows when IsUserAdmin=False.
            from bleachbit.FileUtilities import _truncate_locked_file
            _truncate_locked_file(path)
            # translate exception to mark file to deletion in Command.py
            # WindowsError is a real builtin, reachable only under IS_WINDOWS.
            # pylint: disable-next=undefined-variable
            raise WindowsError(e.winerror, e.strerror) from e
        except UnsupportedFileSystemError:
            warnings.warn(
                _('There was at least one file on a file system that does not support advanced overwriting.'), UserWarning)
            f = wipe_write(path)
        else:
            return
    else:
        f = wipe_write(path, dir_fd)
    try:
        truncate_f(f)
    finally:
        f.close()


def wipe_name(pathname1, dir_fd=None):
    """Wipe the original filename and return the new pathname

    File systems vary in how they store a pathname and how they respond
    to renaming. In general, renaming to a longer name can cause more
    data remnance.

    This function tries to rename the file a single time to a random
    name with the identical length.

    With dir_fd, both names are relative to that directory.
    """
    from bleachbit.FileUtilities import _lexists
    (head, tail) = os.path.split(pathname1)
    target_length = len(tail)
    attempt_count = 0
    while True:
        attempt_count += 1
        if attempt_count > 100:
            logger.info('exhausted same-length rename: %s', pathname1)
            pathname2 = pathname1
            break
        new_tail = __random_string(target_length)
        if not __valid_random_filename(new_tail):
            continue
        pathname2 = os.path.join(head, new_tail)
        if _lexists(pathname2, dir_fd):
            continue
        try:
            if IS_WINDOWS:
                # Through a handle checked against the parent lock
                bleachbit.Windows.rename_in_place(pathname1, pathname2)
            else:
                os.rename(pathname1, pathname2,
                          src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            break
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                pathname2 = pathname1
                break
            continue

    return pathname2


def is_wipe_path_readonly(pathname, fs_info=None):
    """Quick check for some directories that should not be wiped

    Returns True for cases including:
        - CD-ROM and optical drives (including writable types)
        - read-only USB flash drive
        - special file systems like /dev, /proc, snap squashfs

    This function is not exhaustive: it may have false negatives,
    but it should not have false positives, which is why it is
    not named `is_wipe_path_writable`.
    """
    # pylint: disable=import-outside-toplevel
    from bleachbit.FileUtilities import get_filesystem_type
    if IS_POSIX:
        # /dev exists on FreeBSD, Linux, and macOS
        # /proc exists on Linux and FreeBSD
        real = os.path.realpath(pathname)
        if any(real == dirname or real.startswith(dirname + os.sep)
               for dirname in ('/dev', '/proc')):
            return True
    if fs_info is None:
        fs_info = get_filesystem_type(pathname)
    if fs_info.is_cdrom:
        return True
    if IS_WINDOWS:
        return fs_info.is_readonly
    if fs_info.fstype in ('devfs', 'devpts', 'devtmpfs', 'proc', 'procfs'):
        return True
    return fs_info.is_readonly


def wipe_path(pathname, idle=False):
    """Wipe the free space in the path
    This function uses an iterator to update the GUI."""
    from bleachbit.FileUtilities import delete, free_space, get_filesystem_type, truncate_f

    def temporaryfile():
        # reference
        # https://en.wikipedia.org/wiki/Comparison_of_file_systems#Limits
        maxlen = 185
        f = None
        tmp_max_orig = tempfile.TMP_MAX
        if IS_WINDOWS:
            # On Windows/Python 3.12, tempfile retries PermissionError up to
            # TMP_MAX (2^31-1) times when os.access() wrongly reports a
            # read-only mount as writable; bound it so wiping fails fast.
            # On POSIX, tempfile raises immediately instead of retrying.
            tempfile.TMP_MAX = min(tmp_max_orig, 20)
        try:
            while True:
                suffix = __random_string(maxlen)
                # Windows drops a trailing dot from the name it creates, so
                # f.name would not match the file and delete() would miss it
                if not __valid_random_filename(suffix):
                    continue
                try:
                    # The temporary file outlives the retry loop and is deleted at exit.
                    # pylint: disable-next=consider-using-with
                    f = tempfile.NamedTemporaryFile(
                        dir=pathname,
                        suffix=suffix,
                        delete=False,
                        prefix="empty_"
                    )
                    # In case the application closes prematurely, make sure this
                    # file is deleted
                    atexit.register(
                        delete, f.name, allow_shred=False, ignore_missing=True)
                    break
                except OSError as e:
                    if e.errno in (errno.ENAMETOOLONG, errno.ENOSPC, errno.ENOENT, errno.EINVAL):
                        # ext3 on Linux 3.5 returns ENOSPC if the full path is greater than 264.
                        # Shrinking the size helps.

                        # Microsoft Windows returns ENOENT "No such file or directory"
                        # or EINVAL "Invalid argument"
                        # when the path is too long such as %TEMP% but not in C:\
                        if maxlen > 5:
                            maxlen -= 5
                            continue
                    raise
        finally:
            tempfile.TMP_MAX = tmp_max_orig
        return f

    def estimate_completion():
        """Return (percent, seconds) to complete"""
        remaining_bytes = free_space(pathname)
        done_bytes = start_free_bytes - remaining_bytes
        # maybe user deleted large file after starting wipe
        done_bytes = max(done_bytes, 0)
        if 0 == start_free_bytes:
            done_percent = 0
        else:
            done_percent = 1.0 * done_bytes / (start_free_bytes + 1)
        done_time = time.time() - start_time
        rate = done_bytes / (done_time + 0.0001)  # bytes per second
        remaining_seconds = int(remaining_bytes / (rate + 0.0001))
        return 1, done_percent, remaining_seconds

    # Get the file system type from the given path
    fs_info = get_filesystem_type(pathname)
    # TRANSLATORS: Debug log message shown during file wiping. 'Wiping' is a
    # present participle (ongoing action) refering to secure overwrite.
    # %(pathname)s is the file/directory path; %(fstype)s is the file system type
    # (e.g., ext3, ntfs). Do not translate placeholders.
    logger.debug(_("Wiping path %(pathname)s with file system type %(fstype)s"),
                 {"pathname": pathname, "fstype": fs_info.fstype})
    if not os.path.isdir(pathname):
        logger.error(
            # TRANSLATORS: Error message in the log. %s is the path to wipe.
            _("Path to wipe must be an existing directory: %s"), pathname)
        return

    if is_wipe_path_readonly(pathname, fs_info):
        logger.warning(
            'Not wiping %s: the %s file system is read-only.',
            pathname, fs_info.fstype)
        return

    if IS_POSIX:
        # Another user could tamper with wipe files in a world-writable dir
        from bleachbit.PathUtils import is_world_writable
        if is_world_writable(pathname):
            logger.warning(
                # TRANSLATORS: Warning in the log. BleachBit wipes free space by
                # creating temporary files in the chosen folder. This folder can be
                # changed by any user on the computer, so another user could tamper
                # with those files. %s is the folder path.
                _("Wiping free space here is unsafe because any user can change this folder: %s"), pathname)

    if fs_info.fstype in ('ext4', 'btrfs'):
        fitrim(pathname)

    # FAT12/16/32 limit file size to 4 GB; exFAT does not. Linux reports
    # 'vfat', while Windows reports 'FAT' or 'FAT32'.
    is_fat = fs_info.fstype.lower() in ('vfat', 'fat', 'fat12', 'fat16', 'fat32')

    files = []
    total_bytes = 0
    start_free_bytes = free_space(pathname)
    start_time = time.time()
    done_wiping = False
    disk_full = False
    try:

        # Because FAT32 has a maximum file size of 4,294,967,295 bytes,
        # this loop is sometimes necessary to create multiple files.

        while True:
            try:
                logger.debug(
                    # TRANSLATORS: Status message while wiping a drive's empty space.
                    _('Creating new, temporary file for wiping empty space.'))
                f = temporaryfile()
            except OSError as e:
                # Linux gives errno 24
                # Windows gives errno 28 No space left on device
                # Linux gives errno 122 Disk quota exceeded (EDQUOT)
                if e.errno in (errno.EMFILE, errno.ENOSPC, errno.EDQUOT):
                    break
                if e.errno == errno.EROFS or \
                        (IS_WINDOWS and e.errno in (errno.EACCES, errno.EPERM, errno.EEXIST)):
                    # Read-only mount missed by the check above. POSIX always
                    # reports it as EROFS, so EACCES/EPERM there are genuine
                    # permission errors worth raising. On Windows, tempfile
                    # retries a denied write and finally raises EEXIST.
                    logger.warning(
                        'Cannot create a temporary file for wiping; '
                        'the file system may be read-only: %s', e)
                    break
                raise

            # Remember to delete
            files.append(f)
            last_idle = time.time()
            # Write large blocks to quickly fill the disk.
            blanks = b'\0' * 65536
            writtensize = 0

            while True:

                try:
                    if not is_fat:
                        f.write(blanks)
                    # On Ubuntu, the size of file should be less than
                    # 4GB. If not, there should be EFBIG error, so the
                    # maximum file size should be less than or equal to
                    # "4GB - 65536byte".
                    elif writtensize < 4 * 1024 * 1024 * 1024 - 65536:
                        writtensize += f.write(blanks)
                    else:
                        break

                except IOError as e:
                    # Windows 11 25H2 (10.0.26220.9472) raised ENOSPC (not EFBIG) on
                    # 4GB VFAT, but the `is_fat` guard above should prevent it.
                    if e.errno in (errno.ENOSPC, errno.EDQUOT):
                        if len(blanks) > 1:
                            # Try writing smaller blocks
                            blanks = blanks[0:len(blanks) // 2]
                        else:
                            disk_full = True
                            break
                    elif e.errno == errno.EFBIG:
                        # Normally the  `is_fat` guard stops first, so this
                        # is a fallback.
                        # Writes beyond a filesystem's s_maxbytes fail with
                        # EFBIG (generic_write_check_limits).
                        # VFAT sets s_maxbytes = 0xffffffff (4 GiB - 1).
                        # RLIMIT_FSIZE produces the same errno on any FS.
                        # EFBIG with VFAT verified with Linux 6.12.
                        break
                    else:
                        raise
                if idle and (time.time() - last_idle) > 2:
                    # Keep the GUI responding, and allow the user to abort.
                    # Also display the ETA.
                    yield estimate_completion()
                    last_idle = time.time()
            # Write to OS buffer
            try:
                f.flush()
            except IOError as e:
                # IOError: [Errno 28] No space left on device
                # seen on Microsoft Windows XP SP3 with ~30GB free space but
                # not on another XP SP3 with 64MB free space
                # [Errno 122] Disk quota exceeded (EDQUOT) is treated the same
                # way because the file is as full as the quota allows.
                if e.errno in (errno.ENOSPC, errno.EDQUOT):
                    disk_full = True
                else:
                    logger.error(
                        _("Error #%d when flushing the file buffer."), e.errno)

            try:
                os.fsync(f.fileno())  # write to disk
            except OSError as e:
                if e.errno in (errno.ENOSPC, errno.EDQUOT):
                    disk_full = True
                else:
                    raise
            # For statistics
            total_bytes += f.tell()
            # sync to disk
            sync()
            # statistics
            elapsed_sec = time.time() - start_time
            rate_mbs = (total_bytes / (1000 * 1000)) / \
                elapsed_sec if elapsed_sec else 0
            # TRANSLATORS: Debug message summarizing a write operation. All placeholders
            # are numeric: %(file_count)d = integer number of files written;
            # %(total_bytes)d = integer total bytes written; %(elapsed_sec)d = integer
            # elapsed seconds; %(rate_mbs).2f = decimal megabytes per second (e.g., 3.14).
            # Do not translate variables.
            logger.debug(_('Wrote %(file_count)d files and %(total_bytes)d bytes '
                         'in %(elapsed_sec)d seconds at %(rate_mbs).2f MB/s'),
                         {"file_count": len(files), "total_bytes": total_bytes,
                         "elapsed_sec": int(elapsed_sec), "rate_mbs": rate_mbs})
            # how much free space is left (should be near zero)
            if IS_POSIX:
                # pylint: disable=no-member
                stats = os.statvfs(pathname)
                # TRANSLATORS: Debug message showing disk space available to regular (non-root) users.
                # %(bytes)d is an integer count of bytes free; %(inodes)d is an integer count of inodes free.
                # Do not translate variables.
                logger.debug(_("%(bytes)d bytes and %(inodes)d inodes available to non-super-user"),
                             {"bytes": stats.f_bsize * stats.f_bavail, "inodes": stats.f_favail})
                # TRANSLATORS: Debug message showing disk space available to the root (admin) user.
                # %(bytes)d is an integer count of bytes free; %(inodes)d is an integer count of inodes free.
                # Do not translate variables.
                logger.debug(_("%(bytes)d bytes and %(inodes)d inodes available to super-user"),
                             {"bytes": stats.f_bsize * stats.f_bfree, "inodes": stats.f_ffree})
            # If no bytes were written to this file, then do not try to create another file.
            # Linux allows writing several 4K files when free_space() = 0,
            # so do not check free_space() < 1.
            # See
            #  * https://github.com/bleachbit/bleachbit/issues/502
            #    Replace `f.tell() < 2` with `len(blanks) < 2`
            #  * https://github.com/bleachbit/bleachbit/issues/1051
            #    Replace `len(blanks) < 2` with `estimated_free_space < 2`
            if disk_full:
                logger.debug('Disk full (ENOSPC/EDQUOT), stopping wipe')
                break
            estimated_free_space = start_free_bytes - total_bytes
            if estimated_free_space < 2:
                logger.debug(
                    'Estimated free space %s is less than 2 bytes, breaking', estimated_free_space)
                break
        done_wiping = True
    finally:
        # Ensure files are closed and deleted even if an exception
        # occurs or generator is not fully consumed.
        # Truncate and close files.
        for f in files:
            if done_wiping:
                try:
                    truncate_f(f)
                except Exception as e:
                    logger.error(
                        'After wiping, truncating file %s failed: %s', f.name, e)

            while True:
                try:
                    # Nikita: I noticed a bug that prevented file handles from
                    # being closed on FAT32. It sometimes takes two .close() calls
                    # to do actually close (and therefore delete) a temporary file
                    f.close()
                    break
                except IOError as e:
                    if e.errno == 0:
                        logger.debug(
                            _("Encountered unknown error #0 while truncating file."))
                    time.sleep(0.1)
            # Delete without shredding: the file holds only zeros, and after
            # an abort it was not truncated, so shredding would rewrite it all.
            try:
                delete(f.name, allow_shred=False, ignore_missing=True)
            except Exception as e:
                logger.error(
                    'After wiping, error deleting file %s: %s', f.name, e)
