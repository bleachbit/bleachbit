# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
File-related utilities
"""

# standard imports
import codecs
import collections
import configparser
import contextlib
import errno
import functools
import glob
import json
import locale
import logging
import ntpath
import os
import os.path
import re
import stat
import subprocess
import time
import unicodedata
import urllib.parse
from pathlib import Path

# local imports
import bleachbit
from bleachbit import IS_FREEBSD, IS_LINUX, IS_MAC, IS_POSIX, IS_WINDOWS
from bleachbit.Language import get_text as _
from bleachbit.PathUtils import path_equal, path_startswith
from bleachbit.Wipe import wipe_contents, wipe_name

if IS_POSIX:
    import fcntl


logger = logging.getLogger(__name__)

if IS_WINDOWS:
    # pylint: disable=import-error, no-name-in-module
    from pywintypes import error as pywinerror
    import win32file

    # pylint: disable=ungrouped-imports
    import bleachbit.Windows
    os_path_islink = os.path.islink
    os.path.islink = lambda path: os_path_islink(
        path) or bleachbit.Windows.is_junction(path)

else:
    # pylint: disable-next=redefined-builtin
    from bleachbit.General import WindowsError
    # pylint: disable-next=invalid-name
    pywinerror = WindowsError

# DirEntry.is_junction() was added in Python 3.12. Below that, fall back to
# bleachbit.Windows.is_junction(), which stats the path itself instead of
# reusing the DirEntry's cached data.
# TODO: drop this fallback once the minimum Python version is 3.12+
_DIRENTRY_HAS_IS_JUNCTION = hasattr(os.DirEntry, 'is_junction')

# IsReparseTagNameSurrogate(): set for symlinks and junctions
_IO_REPARSE_TAG_NAME_SURROGATE = 0x20000000
# AF_UNIX sockets and app execution aliases, which Win32 cannot open
_UNOPENABLE_REPARSE_TAGS = (0x80000023, 0x8000001B)

# A browser keeps its databases locked for as long as it runs, so waiting
# out sqlite3's default five seconds cannot succeed. Allow only enough for
# another process to finish a write it has already started.
SQLITE_BUSY_TIMEOUT = 0.2


def _remove_windows_readonly(path):
    """Clear Windows read-only attribute so wiping succeeds

    Returns True if file was read-only and was cleared. Otherwise, False.
    """
    return IS_WINDOWS and bleachbit.Windows.clear_path_readonly(path)


def _delete_path(path, delete_func, dir_fd=None, top=None):
    """
    Delete a path with parent lock if on Windows.
    """
    if IS_WINDOWS:
        # Through a handle checked against the lock, not a second lookup
        return bleachbit.Windows.with_parent_lock(
            path, bleachbit.Windows.remove_file, path, top=top)
    return delete_func(path, dir_fd=dir_fd)


def _remove(path, dir_fd=None):
    """os.remove(), through a checked handle under the Windows parent lock"""
    if IS_WINDOWS:
        return bleachbit.Windows.remove_file(path)
    return os.remove(path, dir_fd=dir_fd)


def _run_with_delete_lock(path, func, top=None):
    """Run a function with a lock on the parent directory of pathname.

    This prevents race conditions where the parent directory is deleted
    while the function is running.
    """
    if IS_WINDOWS:
        return bleachbit.Windows.with_parent_lock(path, func, top=top)
    return func()


def close_delete_parent_lock():
    """Close the delete parent lock if on Windows."""
    if IS_WINDOWS:
        # Private helper of our own package.
        # pylint: disable-next=protected-access
        bleachbit.Windows._close_delete_parent_lock()


def _unescape_octal(data):
    """Decode \\ooo octal escapes in a bytes path from /proc"""
    return os.fsdecode(re.sub(
        rb'\\([0-3][0-7]{2})', lambda m: bytes([int(m.group(1), 8)]), data))


def open_files_linux():
    """Return iterator of open and memory-mapped files on Linux"""
    yield from glob.iglob("/proc/*/fd/*")
    # A file can be closed after mmap(), as the JVM does with hsperfdata
    mapped = set()
    for maps in glob.iglob("/proc/*/maps"):
        try:
            with open(maps, 'rb') as f:
                for line in f:
                    # address perms offset dev inode pathname
                    fields = line.split(maxsplit=5)
                    if len(fields) == 6 and fields[4] != b'0' and \
                            fields[5].startswith(b'/'):
                        # maps escapes only a newline, unlike mountinfo
                        name = fields[5].rstrip(b'\n')
                        mapped.add(os.fsdecode(name.replace(b'\\012', b'\n')))
        except OSError:
            # The process exited, or it belongs to another user
            continue
    yield from mapped


FilesystemInfo = collections.namedtuple(
    'FilesystemInfo', ['fstype', 'device', 'is_readonly', 'is_cdrom'],
    defaults=[False])


def get_filesystem_type(path):
    """Get file system type from the given path

    path: directory path

    Return value:
    A FilesystemInfo named tuple of (fstype, device, is_readonly, is_cdrom)
        * fstype: vfat, ntfs, tmpfs, etc.
        * device: C:, /dev/sda1, etc.
        * is_readonly: True if the file system is mounted read-only.
          On POSIX, this is from os.statvfs(), which follows firmlinks
          and stacked mounts; on Windows, from the mount options
          reported by psutil
        * is_cdrom: CD-ROM or other optical disc

    File system types seen
    * On Linux: btrfs, ext4, squashfs, tmpfs, vfat
    * On macOS: apfs
    * On Windows: NTFS, FAT32, CDFS, unknown

    When checking remote file share on Linux server, psutils may return
        - fstype = 'unknown' for UNC path
        - fstype = 'NTFS' for same path mapped to drive letter
    """
    try:
        import psutil
    except ImportError:
        logger.warning(
            'To get the file system type from the given path, you need to install psutil package')
        return FilesystemInfo("unknown", "none", False)

    path_obj = Path(path)
    if IS_WINDOWS:
        if len(path) == 2 and path[1] == ':':
            path_obj = Path(path + '\\')

    # Get all partitions with Path objects as keys.
    partitions = {}
    for partition in psutil.disk_partitions(all=False):
        # all=True on Windows
        # "may spin up a removable drive or go over the wire for a network one"
        # https://github.com/giampaolo/psutil/blob/master/psutil/arch/windows/disk.c
        mount_path = Path(partition.mountpoint)
        mount_opts = [opt.strip().lower()
                      for opt in partition.opts.split(',')]
        # examples from Windows
        # sdiskpart(device='C:\\', mountpoint='C:\\', fstype='NTFS', opts='rw,fixed')
        # sdiskpart(device='D:\\', mountpoint='D:\\', fstype='CDFS', opts='ro,readonly,cdrom')
        is_readonly = 'ro' in mount_opts or 'readonly' in mount_opts
        # Windows reports 'cdrom' in opts; the fstype list covers POSIX.
        is_cdrom = 'cdrom' in mount_opts or partition.fstype.lower() in (
            'cdfs', 'cddafs', 'cd9660', 'iso9660', 'udf')
        partitions[mount_path] = FilesystemInfo(
            partition.fstype, partition.device, is_readonly, is_cdrom)

    # Exact match
    fs_info = None
    for mount_path, fs_info_iter in partitions.items():
        if path_obj == mount_path:
            fs_info = fs_info_iter
            break

    # Try parent paths
    if fs_info is None:
        current = path_obj
        while current.parent != current and fs_info is None:  # Stop at root
            current = current.parent
            for mount_path, fs_info_iter in partitions.items():
                if current == mount_path:
                    fs_info = fs_info_iter
                    break

    if fs_info is None:
        fs_info = FilesystemInfo("unknown", "none", False)

    if IS_POSIX:
        # On macOS, firmlinks redirect most user paths from the sealed,
        # read-only system volume to the read-write data volume, so the
        # matched ancestor's mount options are wrong. os.statvfs() asks
        # the kernel, which resolves firmlinks and stacked mounts.
        try:
            is_readonly = bool(os.statvfs(path).f_flag & os.ST_RDONLY)
        except OSError:
            # The path may not exist; keep the mount options.
            pass
        else:
            fs_info = fs_info._replace(is_readonly=is_readonly)

    return fs_info


# FreeBSD lsof appends the mount device to NAME, e.g.
# "/tmp/foo (/dev/gpt/rootfs)".
_LSOF_DEV_SUFFIX = re.compile(r' \(/dev/[^)]+\)$')


def open_files_lsof(run_lsof=None):
    """Return iterator of open files using lsof"""
    if IS_LINUX and run_lsof is None:
        raise RuntimeError("open_files_lsof() should not be called on Linux")
    if run_lsof is None:
        # macOS 26 (Tahoe) has /usr/sbin/lsof
        # FreeBSD has /usr/local/sbin/lsof
        from bleachbit.General import resolve_exe, sanitize_root_env
        lsof_path = resolve_exe(
            'lsof', '/usr/sbin/lsof' if IS_MAC else '/usr/local/sbin/lsof')

        def run_lsof():
            # sanitize the env so a hostile inherited LD_*/DYLD_* cannot
            # redirect this child when BleachBit runs as root
            env = sanitize_root_env(dict(os.environ))
            if IS_MAC:
                env.pop('DYLD_LIBRARY_PATH', None)
                env.pop('DYLD_INSERT_LIBRARIES', None)

            return subprocess.check_output(
                [lsof_path, "-Fn", "-n"], text=True,
                env=env)
    output = run_lsof()
    if isinstance(output, bytes):
        output = output.decode('utf-8', errors='replace')
    for f in output.split("\n"):
        if f.startswith("n/"):
            # example: "n/dev/null"
            name = f[1:]  # Drop lsof's "n"
            if IS_FREEBSD:
                # See comment above by definition of _LSOF_DEV_SUFFIX.
                name = _LSOF_DEV_SUFFIX.sub('', name)
            yield name


def open_files_psutil():
    """Return iterator of open and memory-mapped files using psutil

    FreeBSD lsof typically lists cwd and the process executable but not
    file descriptors unless it is setgid kmem. psutil uses
    KERN_PROC_FILEDESC, which a user can read for their own processes.
    """
    # pylint: disable=import-outside-toplevel
    import psutil
    mapped = set()
    for proc in psutil.process_iter():
        try:
            open_file_list = proc.open_files()
        except (psutil.Error, OSError):
            continue
        for ofile in open_file_list:
            # FreeBSD kinfo_getfile leaves an empty path for a newly
            # created O_WRONLY file (Python's 'wb').
            if ofile.path:
                yield ofile.path
        # A file can be closed after mmap(), as the JVM does with hsperfdata
        try:
            maps = proc.memory_maps()
        except (psutil.Error, OSError, NotImplementedError, AttributeError):
            continue
        # Anonymous and other non-file maps have names like [anon]
        mapped.update(m.path for m in maps if m.path.startswith('/'))
    yield from mapped


def open_files_freebsd():
    """Return iterator of open files on FreeBSD"""
    try:
        yield from open_files_psutil()
    except ImportError:
        logger.debug('psutil not available; listing open files with lsof')
        yield from open_files_lsof()


def open_files():
    """Return iterator of open files"""
    if IS_LINUX:
        files = open_files_linux()
    elif IS_FREEBSD:
        files = open_files_freebsd()
    elif IS_MAC:
        files = open_files_lsof()
    else:
        raise RuntimeError('unsupported platform for open_files()')
    for filename in files:
        try:
            target = os.path.realpath(filename)
        except TypeError:
            # happens, for example, when link points to
            # '/etc/password\x00 (deleted)'
            continue
        except PermissionError:
            # /proc/###/fd/0 with systemd
            # https://github.com/bleachbit/bleachbit/issues/1515
            continue
        except FileNotFoundError:
            # fd closed between listing and resolving it (TOCTOU race)
            continue
        else:
            yield target


class OpenFiles:

    """Cached way to determine whether a file is open by active process"""

    def __init__(self):
        self.last_scan_time = None
        self.files = set()

    def file_qualifies(self, filename):
        """Return boolean whether filename qualifies to enter cache (check \
        against blacklist)"""
        return not filename.startswith("/dev") and \
            not filename.startswith("/proc")

    def scan(self):
        """Update cache"""
        scan_time = time.time()
        files = set()
        for filename in open_files():
            if self.file_qualifies(filename):
                files.add(filename)
        # A failed listing must not be cached as nothing open
        self.files = files
        self.last_scan_time = scan_time

    def is_open(self, filename):
        """Return boolean whether filename is open by running process"""
        if self.last_scan_time is None or (time.time() - self.last_scan_time) > 10:
            self.scan()
        return os.path.realpath(filename) in self.files


_SI_PREFIXES = ('', 'k', 'M', 'G', 'T', 'P')
_IEC_PREFIXES = ('', 'Ki', 'Mi', 'Gi', 'Ti', 'Pi')


def bytes_to_human(bytes_i):
    # type: (int) -> str
    """Display a file size in human terms (megabytes, etc.) using preferred standard (SI or IEC)"""

    if bytes_i < 0:
        return '-' + bytes_to_human(-bytes_i)

    from bleachbit.Options import options
    if options.get('units_iec'):
        prefixes = _IEC_PREFIXES
        base = 1024.0
    else:
        prefixes = _SI_PREFIXES
        base = 1000.0

    assert isinstance(bytes_i, int)

    if 0 == bytes_i:
        return '0B'

    if bytes_i >= base ** 3:
        decimals = 2
    elif bytes_i >= base:
        decimals = 1
    else:
        decimals = 0

    for prefix in prefixes:
        if bytes_i < base:
            abbrev = round(bytes_i, decimals)
            return locale.str(abbrev) + prefix + 'B'
        bytes_i /= base
    return 'A lot.'


def _is_junction_entry(entry):
    """Check whether a scandir entry is a Windows junction (mount point)"""
    if _DIRENTRY_HAS_IS_JUNCTION:
        return entry.is_junction()
    return bleachbit.Windows.is_junction(entry.path)


class ScannedPath(str):
    """A file path from a directory scan, with the size the scan read

    On Windows the size comes with the directory entry, the same data
    getsize() reads with FindFilesW. Building a new path from it gives a
    plain str without the size.
    """


def _scanned_file_path(entry, path):
    """Return path, a scandir entry's path, with its size on Windows"""
    if not IS_WINDOWS:
        return path
    try:
        # On Windows this is the cached directory entry, not a new stat
        size = entry.stat(follow_symlinks=False).st_size
    except OSError:
        return path
    path = ScannedPath(path)
    path.scan_size = size
    return path


def with_listed_size(path, listings):
    """Return path with the size one listing of its folder read, on Windows

    listings keeps the sizes per folder, so each is listed once. A name
    the listing does not hold exactly gives path as given.
    """
    if not IS_WINDOWS or hasattr(path, 'scan_size'):
        return path
    dirname, name = os.path.split(path)
    sizes = listings.get(dirname)
    if sizes is None:
        sizes = {}
        try:
            with os.scandir(dirname) as entries:
                for entry in entries:
                    # The cached directory entry, as in _scanned_file_path()
                    sizes[entry.name] = entry.stat(
                        follow_symlinks=False).st_size
        except OSError:
            # Names not listed keep the getsize() fallback in Delete
            pass
        listings[dirname] = sizes
    size = sizes.get(name)
    if size is None:
        return path
    sized = ScannedPath(path)
    sized.scan_size = size
    return sized


def _mount_points_below(dirname):
    """Return mount points below dirname, as paths starting with dirname"""
    # For bind mounts, which keep st_dev; off Linux st_dev is enough
    if not IS_LINUX:
        return set()
    try:
        with open('/proc/self/mountinfo', 'rb') as f:
            lines = f.read().splitlines()
    except OSError as e:
        logger.debug('cannot read the mount table: %s', e)
        return set()
    prefix = os.path.join(os.path.realpath(dirname), '')
    mounts = set()
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            continue
        # The kernel escapes space, tab, newline and backslash as \ooo
        mountpoint = _unescape_octal(fields[4])
        if mountpoint.startswith(prefix):
            mounts.add(os.path.join(dirname, mountpoint[len(prefix):]))
    return mounts


def _scandir_path(dirname):
    """Return the path to list dirname with, past MAX_PATH on Windows"""
    # Before Python 3.13 isabs() is also true for \dir, which has no drive
    # TODO: drop the drive test once the Windows build uses Python 3.14
    if IS_WINDOWS and os.path.isabs(dirname) and \
            os.path.splitdrive(dirname)[0]:
        # \\?\ skips normalization, so normalize first like Win32 would
        return extended_path(os.path.normpath(dirname))
    return dirname


def _scan_children(top, list_directories, pending_dirs, same_device=False):
    """Yield files under `top`, descending into real subdirectories.

    Symlinks and, on Windows, junctions are not descended into. When
    list_directories is set, every directory found (including those links)
    is collected into pending_dirs to be emitted after its contents.

    Using os.scandir directly lets us reuse each entry's cached type instead
    of re-stat'ing every subdirectory to test for links, as os.walk required.
    The stack is explicit rather than recursive so that a deeply nested tree
    cannot exhaust the interpreter's recursion limit.
    """
    stack = [top]
    top_dev, mounts = None, ()
    if same_device:
        try:
            top_dev = os.stat(top).st_dev
        except OSError:
            return
        mounts = _mount_points_below(top)
    while stack:
        dirname = stack.pop()
        scan_path = _scandir_path(dirname)
        try:
            scandir_it = os.scandir(scan_path)
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.debug('Cannot list %r: %s', dirname, e.strerror)
            continue
        # entry.path would carry the \\?\, so build join(dirname, name) from
        # a prefix computed once per directory
        prefix = None if scan_path == dirname else \
            os.path.join(dirname, 'a')[:-1]
        subdirs = []
        try:
            with scandir_it:
                for entry in scandir_it:
                    entry_path = entry.path if prefix is None else \
                        prefix + entry.name
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        # e.g. permission denied; os.walk also treats this as a file
                        is_dir = False
                    if not is_dir:
                        # A file can be bind-mounted onto another file
                        if same_device and entry_path in mounts:
                            continue
                        # regular file, symlink to a file, or broken link
                        yield _scanned_file_path(entry, entry_path)
                        continue
                    try:
                        # is_junction_entry() is Windows-only and never reached on
                        # POSIX thanks to short-circuit evaluation.
                        is_link = entry.is_symlink() or (
                            IS_WINDOWS and _is_junction_entry(entry))
                    except OSError:
                        is_link = False
                    if same_device and not is_link:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if st.st_dev != top_dev or entry_path in mounts:
                            continue
                        is_link = not stat.S_ISDIR(st.st_mode)
                    if list_directories:
                        pending_dirs.append(entry_path)
                    if not is_link:
                        subdirs.append(entry_path)
        except OSError:
            # The directory may disappear or become unreadable mid-iteration.
            # os.walk silently skips such directories, so do the same instead of
            # propagating PermissionError and aborting the whole cleanup.
            continue
        # Reversed so siblings are visited in the order scandir returned them
        stack.extend(reversed(subdirs))


def children_in_directory(top, list_directories=False, same_device=False):
    """Iterate files and, optionally, subdirectories in directory

    Directories are returned after children to avoid trying to delete
    a non-empty directory. Symlinks and Windows junctions are never
    traversed. With same_device (POSIX), mount points below top are
    neither traversed nor returned.

    Traversal is path-based and intended for user-owned directories;
    use children_below() with delete(top=) where another user or process
    may replace a directory with a link during the walk.
    """
    if isinstance(top, tuple):
        for top_ in top:
            yield from children_in_directory(top_, list_directories,
                                             same_device)
        return

    pending_dirs = [] if list_directories else None
    yield from _scan_children(top, list_directories, pending_dirs,
                              same_device)

    if list_directories:
        pending_dirs.sort(key=len)
        while pending_dirs:
            yield pending_dirs.pop()


def _path_max(path):
    """Return PC_PATH_MAX for path, or 4096 where it is not known"""
    try:
        path_max = os.pathconf(path, 'PC_PATH_MAX')
    except (AttributeError, OSError, ValueError):
        return 4096
    # -1 means there is no fixed limit
    return path_max if path_max > 0 else 4096


class WalkTop(str):
    """The directory a walk started from, with the identity it had then

    delete() opens top by path for every entry, so a user who owns a
    directory above it could swap it for a link in between. The identity
    recorded here, device and inode on POSIX and the final path on
    Windows, refuses that.
    """
    ident = None

    @functools.cached_property
    def keep_prefixes(self):
        """Original and resolved prefixes for entries below this pinned walk."""
        if IS_WINDOWS:
            original = _windows_spelling(self)[0]
            resolved = extended_path_undo(self.ident)
        else:
            original = _posix_keep_list_spelling(self)
            resolved = _posix_keep_list_spelling(os.path.realpath(self))
        return os.path.join(original, ''), os.path.join(resolved, '')


def strip_trailing_sep(path):
    """Return path without trailing separators, a bare root kept

    With one, lstat() and O_NOFOLLOW resolve a link at the end, so the
    link is never seen.
    """
    drive, tail = os.path.splitdrive(path)
    stripped = tail.rstrip(os.sep + (os.altsep or ''))
    return drive + (stripped or tail[:1])


def pin_top(path, follow=False, *, on_link=None):
    """Return path as a WalkTop, or None if it is not a directory

    A link at path is refused unless follow is set, for a directory the
    user may have linked elsewhere on purpose. On Windows, on_link
    reports a directory link that was refused.
    """
    path = strip_trailing_sep(path)
    if IS_WINDOWS:
        ident = bleachbit.Windows.directory_final_path(
            path, follow, on_link=on_link)
    else:
        try:
            st = os.stat(path, follow_symlinks=follow)
        except OSError:
            return None
        ident = (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None
    if ident is None:
        return None
    top = WalkTop(path)
    top.ident = ident
    return top


# Per-app directories that a sandboxed app owns, below the home directory
_SANDBOX_HOMES = (('.var', 'app'), ('snap',), ('Library', 'Containers'))


def sandbox_root(path):
    """Return the per-app sandbox directory above path, or None

    A Flatpak, snap or macOS App Sandbox app owns ~/.var/app/<id>,
    ~/snap/<app> or ~/Library/Containers/<id>, so a link it puts there
    must not reach the rest of the home directory.
    """
    home = os.path.expanduser('~')
    for parts in _SANDBOX_HOMES:
        base = os.path.join(home, *parts)
        if not path_startswith(path, base) or path == base:
            continue
        rel = os.path.relpath(path, base)
        app = rel.split(os.sep, 1)[0]
        if app in (os.curdir, os.pardir) or rel == app:
            continue
        return os.path.join(base, app)
    return None


def check_below(top, path):
    """Refuse a link at or below top on the way to path

    For commands that then open path by name. A link planted before the
    run is refused; a race is not, which delete() covers with
    descriptors. top may be a WalkTop, whose identity is checked.
    """
    ident = getattr(top, 'ident', None)
    if isinstance(ident, tuple):
        st = os.stat(top)
        if (st.st_dev, st.st_ino) != ident:
            raise OSError(errno.EACCES, 'top directory was replaced',
                          str(top))
    elif isinstance(ident, str):
        final = bleachbit.Windows.directory_final_path(top, follow=True)
        if final is None or os.path.normcase(final) != os.path.normcase(ident):
            raise OSError(errno.EACCES, 'top directory was replaced',
                          str(top))
    rel = os.path.relpath(path, top)
    if rel == os.curdir or rel.split(os.sep, 1)[0] == os.pardir:
        raise ValueError(f'{path} is not below {top}')
    current = str(top)
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode) or getattr(st, 'st_reparse_tag', 0) & \
                _IO_REPARSE_TAG_NAME_SURROGATE:
            raise OSError(errno.EACCES, 'refusing to go through a link',
                          current)


def stable_path_below(top, path):
    """Return (path, dir_fd) for an opener that takes path by name

    On Linux, with a top, the path runs through a descriptor of its
    directory, so a link swapped in above the name after check_below()
    is not followed. Close dir_fd when done; it is None elsewhere.
    """
    if top is None or not IS_LINUX or not os.path.isdir('/proc/self/fd'):
        # Without /proc the name is the only way, as check_below() left it
        return path, None
    dir_fd = _open_dir_below(top, os.path.dirname(path))
    return f'/proc/self/fd/{dir_fd}/{os.path.basename(path)}', dir_fd


def is_privileged():
    """Whether this process is root or an elevated Windows instance"""
    if IS_WINDOWS:
        return bool(bleachbit.Windows.shell.IsUserAnAdmin())
    return os.geteuid() == 0


def root_owned_anchor(path):
    """Return the deepest ancestor of path that only root-owned
    directories lead to, pinned, or None when not root (POSIX)

    For a path root deletes below a user's directory: the user may relink
    the directories in between, so the delete runs relative to this.
    A link is followed only when _trusts_root_link() allows it: a user's
    link in /tmp leads to a root-owned directory too. Root's own link
    into a user's directory is the anchor itself.
    """
    if not IS_POSIX or os.geteuid() != 0:
        return None
    # Through descriptors, so a directory swapped for a link between two
    # looks is not followed; O_PATH needs only search permission
    flags = getattr(os, 'O_PATH', os.O_RDONLY) | os.O_DIRECTORY
    anchor = os.sep
    current = os.sep
    fd = os.open(os.sep, flags)
    try:
        for part in os.path.normpath(path).split(os.sep)[1:-1]:
            current = os.path.join(current, part)
            try:
                lst = os.stat(part, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(lst.st_mode):
                    if not _trusts_root_link(fd, lst):
                        break
                    new_fd = os.open(part, flags, dir_fd=fd)
                else:
                    new_fd = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                break
            st = os.fstat(new_fd)
            if not stat.S_ISDIR(st.st_mode) or (
                    st.st_uid != 0 and not stat.S_ISLNK(lst.st_mode)):
                os.close(new_fd)
                break
            os.close(fd)
            fd = new_fd
            anchor = current
            if st.st_uid != 0:
                # The user can replace neither root's link nor its parents
                break
        st = os.fstat(fd)
    finally:
        os.close(fd)
    top = WalkTop(anchor)
    top.ident = (st.st_dev, st.st_ino)
    return top


def check_root_chain(path):
    """Refuse a user's link on the way to path as root

    The directories between a root-owned ancestor and path may be a
    user's, who can relink them: under sudo HOME is often the user's.
    """
    anchor = root_owned_anchor(path)
    if anchor is None or os.path.normpath(path) == str(anchor):
        return
    check_below(anchor, path)


def pin_home_top(path):
    """Pin a home directory, refusing links below a trusted ancestor as root"""
    if IS_WINDOWS:
        return pin_top(path, follow=not bleachbit.Windows.untrusted_chain(path))
    if os.geteuid() != 0:
        return pin_top(path, follow=True)
    return _pin_root_top(path)


def _pin_root_top(path, *, follow_root_leaf=False):
    """Take a root-mode pin from the directory opened below a trusted anchor"""
    path = strip_trailing_sep(path)
    if not path:
        return None
    try:
        absolute = os.path.abspath(path)
        anchor = root_owned_anchor(absolute)
        if anchor is None:
            return None
        parent, leaf = os.path.split(absolute)
        if follow_root_leaf and leaf and absolute != anchor:
            parent_fd = _open_dir_below(anchor, parent)
            try:
                lst = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                flags = getattr(os, 'O_PATH', os.O_RDONLY) | os.O_DIRECTORY
                if stat.S_ISLNK(lst.st_mode):
                    if not _trusts_root_link(parent_fd, lst):
                        return None
                else:
                    flags |= os.O_NOFOLLOW
                fd = os.open(leaf, flags, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
        else:
            fd = _open_dir_below(anchor, absolute)
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None
    top = WalkTop(path)
    top.ident = (st.st_dev, st.st_ino)
    return top


def pin_system_top(path, *, on_link=None):
    """Pin a system directory, allowing a trusted leaf link such as macOS /var.

    As root, refuse other links below a trusted ancestor. On Windows,
    on_link reports a directory link that was refused.
    """
    if IS_POSIX and os.geteuid() == 0:
        return _pin_root_top(path, follow_root_leaf=True)
    path = strip_trailing_sep(path)
    try:
        st = os.lstat(path)
        follow = IS_POSIX and stat.S_ISLNK(st.st_mode) and \
            _is_root_owned_link(os.path.dirname(path), st)
    except (OSError, ValueError):
        return None
    return pin_top(path, follow=follow, on_link=on_link)


def _trusts_root_link(parent_fd, st):
    """As root, follow a root-owned link only in a protected parent."""
    if not _is_root_owned_link(parent_fd, st):
        return False
    parent = os.fstat(parent_fd)
    return parent.st_uid == 0 and not (
        parent.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def _is_root_owned_link(parent, st):
    """Check link ownership using the parent directory descriptor or path.

    Root owns /var on macOS, but a drive the user formatted can claim
    uid 0 for its links, so none on a nosuid mount counts.
    """
    return st.st_uid == 0 and \
        not os.statvfs(parent).f_flag & os.ST_NOSUID


def _open_dir_below(top, dirname):
    """Return a dir_fd for dirname, following no link below top (POSIX)

    A WalkTop that no longer names the directory it was pinned to is
    refused.
    """
    try:
        if os.path.isabs(top) != os.path.isabs(dirname):
            raise ValueError
        rel = os.path.relpath(dirname, top)
    except ValueError as e:
        raise OSError(errno.EINVAL, f'{dirname} is not below {top}',
                      dirname) from e
    parts = [] if rel == os.curdir else rel.split(os.sep)
    if os.pardir in parts:
        raise OSError(errno.EINVAL, f'{dirname} is not below {top}', dirname)
    # O_PATH needs only search permission, like a path lookup
    flags = getattr(os, 'O_PATH', os.O_RDONLY) | os.O_DIRECTORY
    fd = os.open(top, flags)
    try:
        ident = getattr(top, 'ident', None)
        if ident is not None:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != ident:
                raise OSError(errno.EACCES, 'top directory was replaced',
                              str(top))
        for part in parts:
            parent_fd = fd
            fd = os.open(part, flags | os.O_NOFOLLOW, dir_fd=parent_fd)
            os.close(parent_fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_dir_to_list(top, dirname):
    """Return a readable dir_fd for dirname, following no link below top"""
    path_fd = _open_dir_below(top, dirname)
    try:
        return os.open(os.curdir, os.O_RDONLY | os.O_DIRECTORY,
                       dir_fd=path_fd)
    finally:
        os.close(path_fd)


def children_below(dirname, list_directories=False, same_device=False,
                   top=None):
    """Yield (path, lstat result) under dirname, following no link (POSIX)

    Unlike children_in_directory(), this also skips a directory swapped
    for a link after it was listed. Each directory is opened from top
    (default dirname) as delete() does, so pass delete() the same top.

    With list_directories, directories come last, deepest first. With
    same_device, mount points below dirname are skipped, bind mounts
    included; st_dev and the mount table are checked at walk time.
    """
    top = dirname if top is None else top
    path_max = _path_max(dirname)
    try:
        root_fd = _open_dir_below(top, dirname)
    except OSError as e:
        logger.debug('cannot walk %s: %s', dirname, e)
        return
    try:
        root_dev = os.fstat(root_fd).st_dev
    finally:
        os.close(root_fd)
    mounts = _mount_points_below(dirname) if same_device else ()
    pending_dirs = []
    stack = [dirname]
    while stack:
        dirpath = stack.pop()
        subdirs = []
        try:
            dir_fd = _open_dir_to_list(top, dirpath)
        except OSError:
            # Gone, or no longer a directory
            continue
        try:
            with os.scandir(dir_fd) as scandir_it:
                for entry in scandir_it:
                    path = os.path.join(dirpath, entry.name)
                    if len(os.fsencode(path)) >= path_max:
                        # Too long for the path-based calls made on it
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if same_device and (st.st_dev != root_dev or
                                            path in mounts):
                            continue
                        if list_directories:
                            pending_dirs.append((path, st))
                        subdirs.append(path)
                    elif not (same_device and path in mounts):
                        yield path, st
        except OSError:
            # The directory may disappear or become unreadable mid-iteration
            pass
        finally:
            os.close(dir_fd)
        # Reversed so siblings are visited in the order scandir returned them
        stack.extend(reversed(subdirs))
    pending_dirs.sort(key=lambda item: len(item[0]))
    while pending_dirs:
        yield pending_dirs.pop()


def _islink(path, dir_fd=None):
    """os.path.islink(), with path relative to dir_fd if given"""
    if dir_fd is None:
        return os.path.islink(path)
    try:
        return stat.S_ISLNK(os.lstat(path, dir_fd=dir_fd).st_mode)
    except OSError:
        return False


def _lexists(path, dir_fd=None):
    """os.path.lexists(), with path relative to dir_fd if given"""
    if dir_fd is None:
        return os.path.lexists(path)
    try:
        os.lstat(path, dir_fd=dir_fd)
    except OSError:
        return False
    return True


def _open_nofollow_fd(path, flags, mode=0o600, dir_fd=None):
    """Open path with os.open(), refusing a symlink (or Windows junction).

    Adds O_NOFOLLOW to flags on POSIX so a symlink raced in after the
    islink() check is also refused, instead of redirecting the open to
    its target. Windows opens through CreateFileW with
    FILE_FLAG_OPEN_REPARSE_POINT for the same effect. Returns a raw
    file descriptor.
    """
    if _islink(path, dir_fd):
        raise OSError(errno.EACCES, 'refusing to open a link', path)
    if IS_WINDOWS:
        return bleachbit.Windows.open_nofollow_fd(path, flags, mode)
    if hasattr(os, 'O_NOFOLLOW'):
        flags |= os.O_NOFOLLOW
    # A FIFO put at the path would block the open; the callers judge what
    # they got with fstat(), so the flag is reset for them
    nonblock = getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags | nonblock, mode, dir_fd=dir_fd)
    if nonblock and not flags & nonblock:
        try:
            # pylint: disable-next=possibly-used-before-assignment
            fcntl.fcntl(fd, fcntl.F_SETFL,
                        fcntl.fcntl(fd, fcntl.F_GETFL) & ~nonblock)
        except OSError:
            os.close(fd)
            raise
    return fd


def open_for_overwrite(path, mode='w', **kwargs):
    """Open path for overwriting without following a final symlink."""
    fd = _open_nofollow_fd(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EACCES, 'refusing to write to a special file',
                          path)
        # pylint: disable-next=unspecified-encoding
        return open(fd, mode, **kwargs)
    except Exception:
        os.close(fd)
        raise


def _shred_before_rewrite(path):
    """Shred a config file that clean_ini() or clean_json() rewrites"""
    # delete() would remove only the link and leave the data in its target
    if os.path.islink(path):
        raise OSError(errno.EACCES, 'refusing to open a link', path)
    delete(path, True)


def clean_ini(path, section, parameter):
    """Delete sections and parameters (aka option) in the file

    Comments are not preserved.

    The file is expected to be UTF-8, optionally with a BOM. This matches
    how VLC writes its configuration file (verified for over a decade). If
    the file cannot be decoded as UTF-8, it is left untouched and an error
    is logged so cleaning continues with the next file. The presence (or
    absence) of a BOM is preserved on write.
    """
    # utf_8_sig transparently strips a BOM when reading, if present.
    read_encoding = 'utf_8_sig'

    # read file to parser
    config = configparser.RawConfigParser(delimiters='=')
    config.optionxform = str
    try:
        with open(path, 'r', encoding=read_encoding) as fp:
            config.read_file(fp)
    except UnicodeDecodeError:
        logger.error(
            "Cannot clean INI file because it is not valid UTF-8: %s", path)
        return

    # change file
    changed = False
    if config.has_section(section):
        if parameter is None:
            changed = True
            config.remove_section(section)
        elif config.has_option(section, parameter):
            changed = True
            config.remove_option(section, parameter)

    if not changed:
        return

    # Preserve whether the file had a BOM: write with utf_8_sig (which
    # re-adds it) only if the original file began with the UTF-8 BOM.
    with open(path, 'rb') as bom_fp:
        has_bom = bom_fp.read(3) == b'\xef\xbb\xbf'
    write_encoding = 'utf_8_sig' if has_bom else 'utf_8'

    # write file
    from bleachbit.Options import options
    if options.get('shred'):
        _shred_before_rewrite(path)
    with open_for_overwrite(path, encoding=write_encoding, newline='') as fp:
        config.write(fp)


def _delete_json_key(node, targets):
    """Delete the key path in targets from node, '*' matching every key"""
    if not isinstance(node, dict):
        return False
    key, rest = targets[0], targets[1:]
    if key == '*':
        keys = list(node)
    else:
        keys = [key] if key in node else []
    changed = False
    for k in keys:
        if rest:
            changed = _delete_json_key(node[k], rest) or changed
        else:
            del node[k]
            changed = True
    return changed


def clean_json(path, target):
    """Delete key in the JSON file

    A '*' segment in target matches every key at that level.
    """
    with open(path, 'r', encoding='utf-8-sig') as f:
        js = json.load(f)

    changed = _delete_json_key(js, target.split('/'))

    if changed:
        from bleachbit.Options import options
        if options.get('shred'):
            _shred_before_rewrite(path)
        # write file
        with open_for_overwrite(path, encoding='utf-8') as f:
            json.dump(js, f)


def _truncate_locked_file(path):
    """Best-effort truncate of a file, used on Windows when a lock prevents deletion.

    Returns True if truncation succeeded, False otherwise.
    Shared locks allow truncation, exclusive locks prevent it.
    """
    try:
        # Refuses a link, so the truncation cannot be redirected; write
        # access alone, since the holder may deny read sharing
        fd = _open_nofollow_fd(path, os.O_WRONLY)
    except OSError:
        logger.debug("Unable to truncate locked file %s", path)
        return False
    try:
        if os.fstat(fd).st_nlink > 1:
            logger.debug("Refusing to truncate a hard-linked file: %s", path)
            return False
        os.ftruncate(fd, 0)
    except OSError:
        logger.debug("Unable to truncate locked file %s", path)
        return False
    finally:
        os.close(fd)
    return True


def _delete_file_impl(path, shred, dir_fd=None, full_path=None):
    """"Delete a file

    - File must exist.
    - Not for use with directories.
    - Does not check the user's preferences.
    - full_path names the file in messages when path is relative to dir_fd.

    Returns True.
    """
    # wipe contents
    overwrite_err = None
    if shred and not is_hard_link(path, dir_fd):
        try:
            wipe_contents(path, dir_fd)
        except pywinerror as e:
            # 2 = The system cannot find the file specified.
            # This can happen with a broken symlink
            # https://github.com/bleachbit/bleachbit/issues/195
            if 2 != e.winerror:
                raise
            # If a broken symlink, try os.remove() below.
        except IOError as e:
            # permission denied (13) happens shredding MSIE 8 on Windows 7
            overwrite_err = e
    if shred:
        # wipe name
        _remove(wipe_name(path, dir_fd), dir_fd)
        if overwrite_err is not None:
            # Warn only when the file was still removed; if os.remove() also
            # failed (e.g. a locked file), the caller reports that failure.
            # TRANSLATORS: Warning in the log when shredding a file could not
            # overwrite its contents. %(path)s is the file path; %(error)s is
            # the reason, such as 'Permission denied'.
            logger.warning(_("Could not overwrite the contents of %(path)s: %(error)s"),
                           {'path': extended_path_undo(full_path or path),
                            'error': overwrite_err.strerror or overwrite_err})
        return True
    # Code below is shred == False
    try:
        _remove(path, dir_fd)
    except PermissionError as e:
        if IS_WINDOWS and hasattr(e, 'winerror'):
            if e.winerror == 32:
                # File is locked, try to truncate it first
                _truncate_locked_file(path)
                # Command.py watches for this exception.
                raise WindowsError(e.errno, e.strerror,
                                   e.filename, e.winerror) from e
        raise
    except WindowsError as e:
        if e.winerror == 32:
            # File is locked, try to truncate it first
            _truncate_locked_file(path)
        raise
    return True


def delete_file(path, shred, dir_fd=None, full_path=None, top=None):
    return _run_with_delete_lock(
        path, lambda: _delete_file_impl(path, shred, dir_fd, full_path),
        top=top)


def truncate_file(path, top=None):
    """Truncate a file to zero length.

    Runs under the same parent lock as delete() and refuses a symlink
    (or Windows reparse point) so the truncation is not redirected
    through a link to another file. With top, no link below it is
    followed either, like delete().
    """
    def _truncate():
        # No O_CREAT: if the file went away, do not recreate it as an empty one
        flags = os.O_WRONLY | os.O_TRUNC
        if top is None or not IS_POSIX:
            if top is not None:
                # No dir_fd here, so the path is checked under the lock
                check_below(top, path)
            os.close(_open_nofollow_fd(path, flags))
            return
        dir_fd = _open_dir_below(top, os.path.dirname(path))
        try:
            os.close(_open_nofollow_fd(os.path.basename(path), flags,
                                       dir_fd=dir_fd))
        finally:
            os.close(dir_fd)

    _run_with_delete_lock(path, _truncate, top=top)


def _file_type(path, dir_fd=None):
    """Return the file type bits of path, or None if it is missing

    On Windows only the type bits are set, and 0 means a type delete()
    does not handle. dir_fd is POSIX only.
    """
    if IS_POSIX:
        try:
            return os.lstat(path, dir_fd=dir_fd).st_mode
        except (OSError, ValueError):
            return None
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        st = None
    if st is None:
        # os.lstat() returns Access Denied on some Windows files that the
        # native os.path checks can still see
        if not os.path.lexists(path):
            return None
        tag = 0
    else:
        tag = st.st_reparse_tag
        # Without a reparse point there is nothing to follow, so isdir()
        # and isfile() would see what lstat() saw
        if not tag and stat.S_ISDIR(st.st_mode):
            return stat.S_IFDIR
        if not tag and stat.S_ISREG(st.st_mode):
            return stat.S_IFREG
    # A junction/symlink's contents belong to the target, not
    # this path; isdir() would follow it and judge the target's
    # emptiness instead of removing the reparse point itself.
    # Other reparse points, like cloud placeholders, are not links, but
    # ones Win32 cannot open, and so cannot shred, are removed like links
    if tag & _IO_REPARSE_TAG_NAME_SURROGATE or tag in _UNOPENABLE_REPARSE_TAGS:
        return stat.S_IFLNK
    if os.path.isdir(path):
        return stat.S_IFDIR
    if os.path.isfile(path):
        return stat.S_IFREG
    if os.path.islink(path):
        return stat.S_IFLNK
    return 0


def delete(path, shred=False, ignore_missing=False, allow_shred=True,
           top=None):
    """Delete path that is either file, directory, link or FIFO.

       If shred is enabled as a function parameter or the BleachBit global
       parameter, the path will be shredded unless allow_shred = False.

       All links are removed without following the link. This includes:
       * Linux symlink
       * Windows symlink (soft link)
       * Windows hard link
       * Windows junction
       * Windows .lnk files

       top is a directory above path, as used with children_below(). On
       POSIX no link between top and path is then followed. On Windows
       the parent lock refuses a link between top and path.

       Returns True if the path was deleted, False otherwise.
    """
    from bleachbit.Options import options
    do_shred = allow_shred and (shred or options.get('shred'))
    if top is None or not IS_POSIX:
        return _delete(path, extended_path(path), do_shred, ignore_missing,
                       top=top)
    parent, name = os.path.split(path.rstrip(os.sep))
    if not name:
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL), path)
    try:
        dir_fd = _open_dir_below(top, parent)
    except OSError as e:
        if ignore_missing and errno.ENOENT == e.errno:
            return False
        # Name the whole path, not just the directory that failed
        raise OSError(e.errno, e.strerror, path) from e
    try:
        return _delete(path, name, do_shred, ignore_missing, dir_fd, top)
    except OSError as e:
        # Name the whole path, not what was relative to dir_fd
        if isinstance(e.filename, int) or not (
                e.filename and os.path.isabs(e.filename)):
            e.filename = path
        raise
    finally:
        os.close(dir_fd)


def _delete(path, name, do_shred, ignore_missing, dir_fd=None, top=None):
    """Body of delete(), acting on name relative to dir_fd if given"""
    mode = _file_type(name, dir_fd)
    if mode is None:
        if ignore_missing:
            return False
        raise OSError(2, 'No such file or directory', path)
    if stat.S_ISLNK(mode) or stat.S_ISFIFO(mode):
        _delete_path(name, os.remove, dir_fd=dir_fd, top=top)
        return True
    if stat.S_ISDIR(mode):
        delpath = name
        # TRANSLATORS: Log message where %s is the pathname.
        not_empty_msg = _("Directory is not empty: %s")
        if do_shred:
            if not is_dir_empty(name, dir_fd):
                # Avoid renaming non-empty directory like
                # https://github.com/bleachbit/bleachbit/issues/783
                logger.info(not_empty_msg, path)
                return False
            # The lock left on this dir by its contents would block the rename
            delpath = _run_with_delete_lock(
                name, lambda: wipe_name(name, dir_fd), top=top)
        removed = False
        try:
            try:
                _delete_path(delpath, os.rmdir, dir_fd=dir_fd, top=top)
            except OSError as e:
                # [Errno 39] Directory not empty
                # https://bugs.launchpad.net/bleachbit/+bug/1012930
                if errno.ENOTEMPTY == e.errno:
                    logger.info(not_empty_msg, path)
                    return False
                if errno.EBUSY == e.errno:
                    if IS_POSIX and os.path.ismount(path):
                        # TRANSLATORS: Log message where %s is the pathname.
                        logger.info(_("Skipping mount point: %s"), path)
                    else:
                        # TRANSLATORS: Log message where %s is the pathname.
                        logger.info(_("Device or resource is busy: %s"), path)
                    return False
                raise
            except WindowsError as e:
                # WindowsError: [Error 145] The directory is not empty:
                # 'C:\\Documents and Settings\\username\\Local Settings\\Temp\\NAILogs'
                # Error 145 may happen if the files are scheduled for deletion
                # during reboot.
                if 145 == e.winerror:
                    logger.info(not_empty_msg, path)
                    return False
                raise
            removed = True
        finally:
            if not removed and delpath != name:
                # Undo wipe_name() rather than leave a random name behind
                try:
                    if IS_WINDOWS:
                        _run_with_delete_lock(
                            delpath, functools.partial(
                                bleachbit.Windows.rename_in_place,
                                delpath, name), top=top)
                    else:
                        os.rename(delpath, name,
                                  src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                except OSError as e:
                    left = os.path.join(os.path.dirname(path.rstrip(os.sep)),
                                        os.path.basename(delpath))
                    logger.info(
                        # TRANSLATORS: %s is the folder's current path, with
                        # the temporary name assigned during shredding.
                        _("Could not restore the folder's original name after "
                          "deletion failed. The folder is now at: %s"), left)
                    # No winerror, or Command.Delete would mark path for reboot
                    raise OSError(e.errno, e.strerror, left, None, path) from e
        return True
    if stat.S_ISREG(mode):
        delete_file(name, do_shred, dir_fd=dir_fd, full_path=path, top=top)
        return True
    # TRANSLATORS: Log message where %s is the pathname.
    logger.info(_("Special file type cannot be deleted: %s"), path)
    return False


def detect_encoding(fn):
    """Detect the encoding of the file

    Returns a codec name or None if it could not be determined.
    """
    with open(fn, 'rb') as f:
        raw = f.read()

    # UTF-8 is unambiguous, so do not guess. This covers ASCII and what
    # current applications write, such as VLC since 3.0.
    encoding = 'utf_8_sig' if raw.startswith(codecs.BOM_UTF8) else 'utf_8'
    try:
        raw.decode(encoding)
    except UnicodeDecodeError:
        pass
    else:
        return encoding

    try:
        # pylint: disable=import-outside-toplevel
        from charset_normalizer import from_bytes
    except ImportError:
        logger.warning(
            'charset_normalizer module is not available to detect character encoding')
        return None

    match = from_bytes(raw).best()
    if match is None:
        return None
    if match.bom and 'utf_8' == match.encoding:
        # charset_normalizer reports the BOM separately from the codec
        return 'utf_8_sig'
    return match.encoding


def exists_in_path(filename):
    """Returns boolean whether the filename exists in the path"""
    path_env = os.getenv('PATH')
    if not path_env:
        return False
    assert not os.path.isabs(filename)
    for dirname in path_env.split(os.pathsep):
        if os.path.exists(os.path.join(dirname, filename)):
            return True
    return False


def exe_exists(pathname):
    """Returns boolean whether executable exists"""
    if os.path.isabs(pathname):
        return os.path.exists(pathname)
    return exists_in_path(pathname)


def _split_sqlite3(cmds):
    """Split SQL commands on ';', except inside a literal such as a path"""
    # In FreeBSD, sqlite3 is a separate package
    import sqlite3
    statement = ''
    for part in cmds.split(';'):
        statement += part + ';'
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ''
    if statement:
        # Let SQLite report the incomplete statement
        yield statement


def execute_sqlite3(path, cmds):
    """Execute SQL commands on SQLite database

    Args:
        path (str): Path to the SQLite database file
        cmds (str): SQL commands to execute, separated by semicolons

    Raises:
        sqlite3.OperationalError: If there's an error executing the SQL commands
        sqlite3.DatabaseError: If there's a database-related error

    Returns:
        None
    """
    from bleachbit.Options import options
    # In FreeBSD, sqlite3 is a separate package
    import sqlite3
    assert isinstance(path, str)
    assert isinstance(cmds, str)
    if IS_POSIX:
        # sqlite3 follows a link at the file
        try:
            is_link = stat.S_ISLNK(os.lstat(path).st_mode)
        except FileNotFoundError:
            is_link = False
        if is_link:
            raise OSError(errno.EACCES, 'refusing to open a link', path)
    try:
        conn = sqlite3.connect(path, timeout=SQLITE_BUSY_TIMEOUT)
    except sqlite3.OperationalError as exc:
        # sqlite3 raises a cryptic "unable to open database file" for a
        # variety of causes (permission denied, read-only parent directory,
        # locked file, ...). Translate it into the same OSError(EACCES)
        # "Access denied" message users already see for locked files, or
        # FileNotFoundError if the path is gone, so the Worker can surface a
        # clean summary instead of an opaque traceback.
        if not os.path.exists(path):
            raise FileNotFoundError(
                errno.ENOENT, "File not found when opening SQLite database",
                path) from exc
        raise OSError(
            errno.EACCES,
            "Access denied when opening SQLite database", path) from exc
    with contextlib.closing(conn) as conn:
        # overwrites deleted content with zeros
        # https://www.sqlite.org/pragma.html#pragma_secure_delete
        if options.get('shred'):
            conn.execute('PRAGMA secure_delete=ON')
            # Without this, shredding can leave freed content recoverable.
            if conn.execute('PRAGMA secure_delete').fetchone()[0] != 1:
                raise RuntimeError(f'could not enable secure_delete on {path}')

        for cmd in _split_sqlite3(cmds):
            try:
                conn.execute(cmd)
            except sqlite3.OperationalError as exc:
                if str(exc).find('no such function: ') >= 0:
                    # fixme: determine why randomblob and zeroblob are not
                    # available
                    logger.exception(str(exc))
                else:
                    raise sqlite3.OperationalError(f'{exc}: {path}')
            except sqlite3.DatabaseError as exc:
                raise sqlite3.DatabaseError(f'{exc}: {path}')

        conn.commit()

    bleachbit.General.gc_collect()


def expand_glob_join(pathname1, pathname2):
    """Join pathname1 and pathname1, expand pathname, glob, and return as list"""
    pathname3 = os.path.expanduser(os.path.expandvars(
        os.path.join(pathname1, pathname2)))
    return list(glob.iglob(pathname3))


def _is_sysnative_path(path):
    """Return whether path is %windir%\\Sysnative or below it"""
    sysnative = _windir_path('sysnative')
    path = os.path.normpath(path).lower()
    return path == sysnative or path.startswith(sysnative + '\\')


def extended_path(path):
    r"""Return the extended Windows pathname

    example: c:\foo\bar.txt to \\?\c:\foo\bar.txt

    The path is returned unchanged if:
    * Path was already extended
    * Path is in %windir%\Sysnative
    * System is not Windows
    """
    # Do not extend the Sysnative paths because on some systems there are
    # problems with path resolution. For example:
    # https://github.com/bleachbit/bleachbit/issues/1574.
    # Only the real one: a plain path to another folder named so is
    # normalized by Win32, which drops the trailing dot of a.\ in it
    if IS_WINDOWS and not _is_sysnative_path(path):
        if path.startswith(r'\\?'):
            return path
        if path.startswith(r'\\'):
            return '\\\\?\\unc\\' + path[2:]
        return '\\\\?\\' + path
    return path


def extended_path_undo(path):
    r"""Undo extended path

    For example: \\c:\foo\bar.txt -> c:\foo\bar.txt
    """
    if IS_WINDOWS:
        if path[:8].lower() == '\\\\?\\unc\\':
            return '\\' + path[7:]
        if path.startswith(r'\\?'):
            return path[4:]
    return path


def free_space(pathname):
    """Return free space in bytes

    pathname may be any directory within a valid file system.

    POSIX systems may reserve space for the root user, and this function
    returns the amount available to the current user for accurate
    estimation of completion time in wipe_path().
    """
    if IS_WINDOWS:
        # pylint: disable=import-error
        import psutil
        return psutil.disk_usage(pathname).free
    assert IS_POSIX
    # pylint: disable=no-member
    mystat = os.statvfs(pathname)
    if os.getuid() == 0:
        # root
        return mystat.f_bfree * mystat.f_bsize
    # non-root
    return mystat.f_bavail * mystat.f_bsize


def getsize(path, dir_fd=None):
    """Return the actual file size considering spare files
       and symlinks

       dir_fd is POSIX only."""
    if IS_POSIX:
        try:
            __stat = os.lstat(path, dir_fd=dir_fd)
        except OSError as e:
            # OSError: [Errno 13] Permission denied
            # can happen when a regular user is trying to find the size of /var/log/hp/tmp
            # where /var/log/hp is 0774 and /var/log/hp/tmp is 1774
            if errno.EACCES == e.errno:
                return 0
            raise
        return __stat.st_blocks * 512
    if IS_WINDOWS:
        # On rare files os.path.getsize() returns access denied, so first
        # try FindFilesW.
        # Also, apply prefix to use extended-length paths to support longer
        # filenames.
        try:
            # pylint: disable=c-extension-no-member
            finddata = win32file.FindFilesW(extended_path(path))
        except pywinerror as e:
            if e.winerror == 3:  # 3 = The system cannot find the path specified.
                raise OSError(errno.ENOENT, e.strerror, path) from e
            raise e
        if not finddata:
            # FindFilesW does not work for directories, so fall back to
            # getsize()
            return os.path.getsize(path)
        return (finddata[0][4] * (0xffffffff + 1)) + finddata[0][5]
    return os.path.getsize(path)


def getsizedir(path):
    """Return the size of the contents of a directory"""
    total_bytes = 0
    for node in children_in_directory(path, list_directories=False):
        try:
            total_bytes += getsize(node)
        except FileNotFoundError:
            # A file may vanish between the walk and the measurement, as when
            # a package manager writes to the cache directory being measured
            pass
    return total_bytes


def globex(pathname, regex):
    """Yield a list of files with pathname and filter by regex"""
    if isinstance(pathname, tuple):
        for singleglob in pathname:
            yield from globex(singleglob, regex)
    else:
        for path in glob.iglob(pathname):
            if re.search(regex, path):
                yield path


def guess_overwrite_paths():
    """Guess which partitions to overwrite (to hide deleted files)"""
    # In case overwriting leaves large files, placing them in
    # ~/.config makes it easy to find them and clean them.
    ret = []
    if IS_POSIX:
        home = os.path.expanduser('~/.cache')
        if not os.path.exists(home):
            home = os.path.expanduser("~")
        ret.append(home)
        # Debian on Docker did not have /tmp
        if os.path.exists('/tmp'):
            if not same_partition(home, '/tmp/'):
                ret.append('/tmp')
    elif IS_WINDOWS:
        localtmp = os.path.expandvars('$TMP')
        if not os.path.exists(localtmp):
            logger.warning(
                # TRANSLATORS: This is a warning log message. %s is the directory path.
                _("The environment variable TMP refers to a directory that does not exist: %s"), localtmp)
            localtmp = None
        for drive in bleachbit.Windows.get_fixed_drives():
            if localtmp and same_partition(localtmp, drive):
                ret.append(localtmp)
            else:
                ret.append(drive)
    else:
        raise NotImplementedError('Unsupported OS in guess_overwrite_paths')
    return ret


def human_to_bytes(human, hformat='si'):
    """Convert a string like 10.2GB into bytes.  By
    default use SI standard (base 10).  The format of the
    GNU command 'du' (base 2) also supported."""

    if 'si' == hformat:
        base = 1000
        suffixes = 'kMGTPE'
    elif 'du' == hformat:
        base = 1024
        suffixes = 'KMGTPE'
    else:
        raise ValueError(f"Invalid format: '{hformat}'")
    matches = re.match(r'^(\d+(?:\.\d+)?) ?([' + suffixes + ']?)B?$', human)
    if matches is None:
        raise ValueError(f"Invalid input for '{human}' (hformat='{hformat}')")
    (amount, suffix) = matches.groups()

    if '' == suffix:
        exponent = 0
    else:
        exponent = suffixes.find(suffix) + 1
    return int(float(amount) * base**exponent)


def is_dir_empty(dirname, dir_fd=None):
    """Returns boolean whether directory is empty.

    It assumes the path exists and is a directory. With dir_fd, dirname
    is relative to that directory and is not followed if it is a link.
    """
    if dir_fd is not None:
        fd = os.open(dirname, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                     dir_fd=dir_fd)
        try:
            return is_dir_empty(fd)
        finally:
            os.close(fd)
    with os.scandir(dirname) as it:
        for _entry in it:
            return False
    return True


def is_hard_link(path, dir_fd=None):
    """Check if a file is a hard link."""
    if dir_fd is None:
        return os.path.isfile(path) and os.stat(path).st_nlink > 1
    try:
        st = os.lstat(path, dir_fd=dir_fd)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink > 1


def is_normal_directory(path):
    """Check whether path is a non-link directory

    Returns False if:
        - path does not exist
        - path is a file
        - path is a reparse point
    Returns True if a normal directory
    """

    try:
        st = os.stat(path, follow_symlinks=False)
        is_dir = stat.S_ISDIR(st.st_mode)
        is_reparse = getattr(st, 'st_reparse_tag', 0) != 0
        return is_dir and not is_reparse
    except (OSError, ValueError):
        return False


def listdir(directory):
    """Return full path of files in directory.

    Path may be a tuple of directories."""

    if isinstance(directory, tuple):
        for dirname in directory:
            yield from listdir(dirname)
        return
    dirname = os.path.expanduser(directory)
    if not os.path.lexists(dirname):
        return
    for filename in os.listdir(dirname):
        yield os.path.join(dirname, filename)


def _unescape_mountinfo(field):
    """Decode the \\ooo escapes of /proc/self/mountinfo"""
    return re.sub(r'\\([0-7]{3})',
                  lambda m: chr(int(m.group(1), 8)), field)


def _linux_mount(path, mountinfo='/proc/self/mountinfo'):
    """Return (fstype, source) of the mount holding path, or None"""
    path = os.path.realpath(path)
    try:
        with open(mountinfo, encoding='utf-8',
                  errors='surrogateescape') as f:
            lines = f.readlines()
    except OSError:
        return None
    best = None
    best_len = -1
    for line in lines:
        fields = line.split()
        try:
            sep = fields.index('-')
        except ValueError:
            continue
        if sep < 5 or len(fields) < sep + 3:
            continue
        mount_point = _unescape_mountinfo(fields[4])
        if (path != mount_point and mount_point != '/'
                and not path.startswith(mount_point + '/')):
            continue
        # A later line with the same mount point is the visible mount
        if len(mount_point) >= best_len:
            best_len = len(mount_point)
            best = (fields[sep + 1], _unescape_mountinfo(fields[sep + 2]))
    return best


def _same_linux_storage(mount1, mount2):
    """Whether two mounts share their blocks, as btrfs subvolumes do"""
    (fstype1, source1), (fstype2, source2) = mount1, mount2
    if fstype1 != fstype2:
        return False
    if fstype1 == 'zfs':
        # datasets of one pool
        return source1.split('/')[0] == source2.split('/')[0]
    if source1.startswith('/'):
        return os.path.realpath(source1) == os.path.realpath(source2)
    # tmpfs and other pseudo file systems name no device
    return False


def same_partition(dir1, dir2):
    """Are both directories on the same partition?

    On POSIX, directories on different subvolumes of the same storage
    pool (such as btrfs) are also treated as sharing a partition.
    """
    if IS_WINDOWS:
        try:
            # st_dev is the 64-bit volume ID from FILE_ID_INFO (or 32-bit
            # serial on FAT), or 0 when the volume reports none (such as a
            # zero-serial RAM disk).
            dev1 = os.stat(dir1).st_dev
            dev2 = os.stat(dir2).st_dev
            if dev1 or dev2:
                return dev1 == dev2
        except OSError as e:
            # 5 = access denied: Microsoft Office 2010 Starter Edition has a
            #     virtual drive that gives access denied.
            #     https://bugs.launchpad.net/bleachbit/+bug/1372179
            #     https://bugs.launchpad.net/bleachbit/+bug/1474848
            #     https://github.com/az0/bleachbit/issues/27
            # 1326 = logon failure: disconnected network drive.
            if getattr(e, 'winerror', None) not in (5, 1326):
                raise
        return ntpath.splitdrive(dir1)[0].upper() == ntpath.splitdrive(dir2)[0].upper()
    if os.stat(dir1).st_dev == os.stat(dir2).st_dev:
        return True
    if IS_LINUX:
        mount1 = _linux_mount(dir1)
        mount2 = _linux_mount(dir2)
        if mount1 is not None and mount2 is not None:
            return _same_linux_storage(mount1, mount2)
    # Volumes of one APFS container have their own device numbers but
    # share its blocks, and free blocks can change between the calls.
    # Pseudo-filesystems report f_blocks == 0 and do not share a pool.
    # pylint: disable=no-member
    stat1 = os.statvfs(dir1)
    stat2 = os.statvfs(dir2)
    return stat1.f_blocks > 0 and \
        stat1.f_blocks == stat2.f_blocks and \
        abs(stat1.f_bfree - stat2.f_bfree) <= stat1.f_blocks // 1000


def truncate_f(f):
    """Truncate the file object"""
    try:
        f.truncate(0)
        f.flush()
        os.fsync(f.fileno())
    except OSError as e:
        if e.errno != errno.ENOSPC:
            raise


def uris_to_paths(file_uris):
    """Return a list of paths from text/uri-list"""
    assert isinstance(file_uris, (tuple, list))
    # Keep urllib.request off the startup path: it drags in ssl and socket.
    from urllib.request import url2pathname  # pylint: disable=import-outside-toplevel
    file_paths = []
    for file_uri in file_uris:
        if not file_uri:
            # ignore blank
            continue
        parsed_uri = urllib.parse.urlparse(file_uri)
        if parsed_uri.scheme == 'file':
            if IS_POSIX:
                # Before Python 3.14, url2pathname() decodes as UTF-8 and
                # replaces the bytes of a name that is not valid UTF-8.
                file_path = os.fsdecode(
                    urllib.parse.unquote_to_bytes(parsed_uri.path))
            else:
                file_path = url2pathname(parsed_uri.path)
            if len(file_path) > 2 and file_path[2] == ':':
                # remove front slash for Windows-style path
                file_path = file_path[1:]
            if not file_path:
                # An empty path (e.g. from "file://") would resolve to the
                # current working directory downstream via os.path.abspath('')
                # in create_simple_cleaner.
                logger.warning('Skipping malformed file URI: %s', file_uri)
                continue
            file_paths.append(file_path)
        else:
            logger.warning('Unsupported scheme: %s', file_uri)
    return file_paths


def _is_system_critical_posix(path):
    """Check whether a POSIX path is system-critical and must never be deleted.

    Applies even when the keep list is empty, so a bad cleaner file cannot
    delete the filesystem root or a mounted pseudo-filesystem. Real cleaners
    legitimately act under /var and /dev/shm, so only the root itself and
    virtual filesystems are off limits. Under /run, only the drives udisks2
    mounts in /run/media hold user data.
    """
    if not isinstance(path, str) or not path.startswith('/'):
        return False
    # Strip leading slashes: POSIX leaves '//' and friends implementation-
    # defined, so normpath alone will not collapse them to '/'.
    norm = os.path.normpath('/' + path.lstrip('/'))
    if norm == '/':
        return True
    if path_startswith(norm, '/run/media'):
        return False
    for prefix in ('/proc', '/sys', '/run'):
        if norm == prefix or path_startswith(norm, prefix):
            return True
    return False


def _posix_keep_list_spelling(path):
    """Spell a POSIX path the same way on both sides of the keep list check.

    Cleaner paths can carry '//' or a trailing '/' from variables, and on
    macOS deep scan recomposes names the file chooser returns decomposed.
    """
    path = os.path.normpath(path)
    # normpath preserves exactly two leading slashes, but Linux treats them as one.
    if IS_LINUX and path.startswith('//'):
        path = path[1:]
    if IS_MAC:
        path = unicodedata.normalize('NFC', path)
    return path


def _posix_has_dotdot(path):
    """A link before .. can make normpath disagree with the filesystem."""
    return '/../' in path or path.endswith('/..')


_posix_keep_list_cache = {'entries': (), 'spellings': ()}


def _posix_keep_list(keep_paths):
    """Cache normalized spellings for the current POSIX keep list."""
    entries = tuple(keep_paths)
    if entries != _posix_keep_list_cache['entries']:
        _linked_keep_folder.cache_clear()
        _ordinary_keep_parent.cache_clear()
        spellings = []
        for keep_type, keep_path in entries:
            # normpath('') is '.', but an empty folder entry matches everything
            spelling = _posix_keep_list_spelling(
                keep_path) if keep_path else ''
            spellings.append(
                (keep_type,) + _keep_spelling(spelling, keep_path))
        _posix_keep_list_cache['entries'] = entries
        _posix_keep_list_cache['spellings'] = tuple(spellings)
    return _posix_keep_list_cache['spellings']


@functools.lru_cache(maxsize=1024)
def _resolved_directory(directory, _device, _inode):
    """Cache by directory identity so retargeting a link causes a miss."""
    # On Linux the kernel can give us the whole path in one lookup.
    # realpath otherwise needs a separate lstat for every component.
    if IS_LINUX and hasattr(os, 'O_PATH'):
        try:
            fd = os.open(directory, os.O_PATH | os.O_DIRECTORY)
            try:
                return os.readlink(f'/proc/self/fd/{fd}')
            finally:
                os.close(fd)
        except OSError:
            pass  # /proc may not be mounted
    resolved = os.path.realpath(extended_path(directory))
    if IS_WINDOWS:
        return extended_path_undo(resolved)
    return _posix_keep_list_spelling(resolved)


def _directory_for_lookup(directory):
    """Use the native Windows directory for keep list lookups."""
    if IS_WINDOWS:
        # _windows_spelling calls the native directory System32. Look it
        # up through Sysnative in a 32-bit build to avoid WOW64 redirection.
        system32 = _windir_path('system32')
        if directory.lower() == system32 or path_startswith(directory, system32):
            native = bleachbit.Windows.get_windows_system_paths()
            if native:
                return native[0] + directory[len(system32):]
    return directory


@functools.lru_cache(maxsize=1024)
def _linked_keep_folder(folder):
    """Check the folder type once per run, but recheck a link's target."""
    # Like a link, a final .. can resolve to a folder with a different
    # name. Resolve the whole folder instead of just its parent.
    if IS_POSIX and folder.endswith(('/..', '/.')):
        return True
    return os.path.islink(extended_path(_directory_for_lookup(folder)))


def _resolve_directory(directory):
    """Follow directory links, or return None if the lookup failed."""
    lookup = _directory_for_lookup(directory)
    try:
        st = os.stat(extended_path(lookup))
        return _resolved_directory(lookup, st.st_dev, st.st_ino)
    except (OSError, ValueError):
        return None


@functools.lru_cache(maxsize=1024)
def _ordinary_keep_parent(folder):
    """Only skip repeat lookups for a parent that resolves to itself.

    A linked or unreadable parent still needs a fresh identity check.
    """
    directory = os.path.dirname(folder)
    resolved = _resolve_directory(directory)
    return resolved is not None and path_equal(directory, resolved)


def _resolve_parent(path):
    """Resolve links on the way to an entry, leaving the entry itself alone."""
    directory, name = os.path.split(path)
    if not name or not os.path.isabs(directory):
        return path
    resolved = _resolve_directory(directory)
    if resolved is None or resolved == directory:
        return path
    return os.path.join(resolved, name)


def _keep_spelling(spelling, original=None):
    """Path for lookups, comparison spelling, and last component."""
    key = spelling.lower() if IS_WINDOWS or IS_MAC else spelling
    # On POSIX, link/.. can name a different directory than normpath gives.
    if original and _posix_has_dotdot(original):
        spelling = original.rstrip('/')
    return spelling, key, os.sep + os.path.basename(key)


def _walk_spelling(path, top):
    """Resolve the parent once per pinned walk, or by directory otherwise."""
    # A walk never descends into links below its starting directory.
    if isinstance(top, WalkTop):
        prefix, resolved = top.keep_prefixes
        if path.startswith(prefix):
            if prefix == resolved:
                return path
            return resolved + path[len(prefix):]
    return _resolve_parent(path)


def _matches_spelling(path, kind, keep):
    """Match normalized names, including descendants of a kept root."""
    return path == keep or (kind == 'folder' and
                            path.startswith(keep.rstrip(os.sep) + os.sep))


def _matches_keep_list(path, entries, top, followed_link=False):
    """Prefer the original spelling, then compare through linked parents."""
    key = path.lower() if IS_WINDOWS or IS_MAC else path
    for kind, keep, keep_key, _name in entries:
        if _matches_spelling(key, kind, keep_key):
            return True
        if followed_link:
            # Two leaf links may point to the same target. Do not cache it.
            target = _posix_keep_list_spelling(os.path.realpath(keep))
            if path_equal(path, target) or (
                    kind == 'folder' and path_startswith(path, target)):
                return True

    resolved = None
    for kind, keep, keep_key, name in entries:
        # A parent link cannot change the last component of the kept path.
        if kind == 'file' and not key.endswith(name):
            continue
        if resolved is None:
            resolved = _walk_spelling(path, top)
            if IS_WINDOWS or IS_MAC:
                resolved = resolved.lower()
        if _matches_spelling(resolved, kind, keep_key):
            return True
        if kind == 'folder' and _linked_keep_folder(keep):
            # A junction listed as a folder protects the target tree even
            # when the junction and the target have different names.
            target = _resolve_directory(keep)
            if target is None:
                continue
        else:
            # A name like Cache can occur in thousands of unrelated paths.
            # We already compared the candidate with the plain keep path.
            if kind == 'folder' and (name not in resolved or _ordinary_keep_parent(keep)):
                continue
            target = _resolve_parent(keep)
        if IS_WINDOWS or IS_MAC:
            target = target.lower()
        if _matches_spelling(resolved, kind, target):
            return True
    return False


def whitelisted_posix(path, check_realpath=True, _followed_link=False, *, top=None):
    """Check whether this POSIX path is whitelisted"""
    if _is_system_critical_posix(path):
        return True
    from bleachbit.Options import options
    keep_paths = options.get_whitelist_paths()
    if not keep_paths:
        return False
    if check_realpath and os.path.islink(path):
        # also check the link name
        if whitelisted_posix(path, False, top=top):
            return True
        # resolve symlink
        return whitelisted_posix(os.path.realpath(path), False, _followed_link=True)
    path = os.fspath(path)
    entries = _posix_keep_list(keep_paths)
    spelling = _posix_keep_list_spelling(path)
    if _posix_has_dotdot(path):
        # Resolving the parent can take us outside a folder kept by name.
        key = spelling.lower() if IS_MAC else spelling
        if any(_matches_spelling(key, kind, keep_key)
               for kind, _, keep_key, _ in entries):
            return True
        spelling = _posix_keep_list_spelling(_resolve_parent(path.rstrip('/')))
    return _matches_keep_list(spelling, entries, top, _followed_link)


def _windir_path(name):
    """Return a path below the shared Windows directory in lower case."""
    if bleachbit.IS_WINDOWS:
        windir = bleachbit.Windows.get_system_windows_directory()
    else:
        # Some tests exercise Windows path handling on non-Windows hosts.
        windir = '%windir%'
    return ntpath.join(windir, name).lower()


def _windows_preserved_temp_dir(path):
    """Return whether this Windows path is a temp directory root to keep."""
    path = extended_path_undo(os.path.normpath(path)).lower()
    parts = path.split(os.sep)

    if path == _windir_path('temp'):
        return True

    if len(parts) >= 3 and parts[-3:] == ['appdata', 'local', 'temp']:
        return True

    if len(parts) >= 2 and parts[-2:] == ['local settings', 'temp']:
        return True

    return False


# Long names of 8.3 directories, so a walk asks Windows once per directory
_long_dir_names = {}
# The keep list as spelled last, with the spelling of each settled entry
_keep_list_cache = {'entries': (), 'spellings': {}}


def _windows_long_path(path):
    """Return the long name of an 8.3 path, or None when it has none yet"""
    try:
        # \\?\ so a path past MAX_PATH resolves too
        return extended_path_undo(win32file.GetLongPathName(extended_path(path)))
    except pywinerror:
        # e.g. the path does not exist
        return None


def _windows_spelling(path):
    """Spell a Windows path the way the folder picker does

    %TEMP% is often an 8.3 short path, and the 32-bit build reaches the
    native System32 through Sysnative. The second value is False when a
    short name has no long name yet, e.g. because the path does not exist.
    """
    path = extended_path_undo(os.path.normpath(path))
    settled = True
    if '~' in path:
        dirname, basename = os.path.split(path)
        if '~' in dirname:
            dirname_key = dirname.lower()
            long_dir = _long_dir_names.get(dirname_key)
            if long_dir is None:
                long_dir = _windows_long_path(dirname)
                if long_dir is None:
                    settled = False
                else:
                    if len(_long_dir_names) >= 1000:
                        _long_dir_names.clear()
                    _long_dir_names[dirname_key] = long_dir
            if long_dir is not None:
                path = os.path.join(long_dir, basename)
        if '~' in basename:
            long_path = _windows_long_path(path)
            if long_path is None:
                settled = False
            else:
                path = long_path
    sysnative = _windir_path('sysnative')
    if (path.lower() == sysnative
            or path_startswith(path, sysnative, case_sensitive=False)):
        path = _windir_path('system32') + path[len(sysnative):]
    return path, settled


def _windows_keep_list(keep_paths):
    """Return (kind, spelling, lowered spelling, lowered suffix) per entry,
    spelled by _windows_spelling()

    Spelled once per keep list, since it is read for every file. An entry
    that is not settled is spelled again next time.
    """
    entries = tuple(keep_paths)
    if entries != _keep_list_cache['entries']:
        _linked_keep_folder.cache_clear()
        _ordinary_keep_parent.cache_clear()
        _keep_list_cache['entries'] = entries
        _keep_list_cache['spellings'] = {}
    spellings = _keep_list_cache['spellings']
    keep_list = []
    for kind, path in entries:
        spelled = spellings.get(path)
        if spelled is None:
            spelling, settled = _windows_spelling(path)
            spelled = _keep_spelling(spelling)
            if settled:
                spellings[path] = spelled
        keep_list.append((kind,) + spelled)
    return keep_list


def clear_path_spellings():
    """Forget the spellings cached for the last run

    An 8.3 name can be reused by another folder between two runs.
    """
    _linked_keep_folder.cache_clear()
    _ordinary_keep_parent.cache_clear()
    _resolved_directory.cache_clear()
    _long_dir_names.clear()
    _keep_list_cache['entries'] = ()
    _keep_list_cache['spellings'] = {}
    _posix_keep_list_cache['entries'] = ()
    _posix_keep_list_cache['spellings'] = ()


def whitelisted_windows(path, *, top=None):
    """Check whether this Windows path is whitelisted"""
    if not isinstance(path, str):
        raise TypeError(f"Expected str, got {type(path)}")
    if _windows_preserved_temp_dir(path):
        return True
    from bleachbit.Options import options
    keep_paths = options.get_whitelist_paths()
    if not keep_paths:
        return False
    return _matches_keep_list(
        _windows_spelling(path)[0], _windows_keep_list(keep_paths), top)


if IS_WINDOWS:
    whitelisted = whitelisted_windows
else:
    whitelisted = whitelisted_posix


def vacuum_sqlite3(path):
    """Vacuum SQLite database"""
    execute_sqlite3(path, 'vacuum')


openfiles = OpenFiles()
