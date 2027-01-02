# vim: ts=4:sw=4:expandtab

# BleachBit
# Copyright (C) 2008-2025 Andrew Ziem
# https://www.bleachbit.org
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""
Logging
"""

import errno
import logging
import os
import re
import stat
import sys


_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x800
# Without tab and newline
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')


def escape_control_chars(text):
    """Return text with its control characters shown as \\xNN

    A file name can hold escape sequences, which a terminal would obey.
    """
    return _CONTROL_CHARS_RE.sub(
        lambda match: f'\\x{ord(match.group()):02x}', text)


class _ConsoleFormatter(logging.Formatter):
    """Format a record for the terminal"""

    def format(self, record):
        return escape_control_chars(super().format(record))


def is_debugging_enabled_via_cli():
    """Return boolean whether user required debugging on the command line"""
    if 'unittest' in sys.modules:
        return True
    if os.getenv('BLEACHBIT_DEBUG') in ('1', 'true', 'True'):
        # Set by the parent process when launching a child (e.g. the
        # memory-wiping child via systemd-run) so that the child inherits
        # the parent's --debug state, which sys.argv alone would not
        # reflect because the child is launched with python -c.
        return True
    return any(arg.startswith('--debug') for arg in sys.argv)


def _windows_debug_log_requires_strict_path():
    """Keep the strict path rules unless the process is known to be unelevated."""
    # Logging starts before Windows bootstrap, so only use the stdlib and
    # load system DLLs from System32.
    import ctypes  # pylint: disable=import-outside-toplevel
    from ctypes import wintypes  # pylint: disable=import-outside-toplevel

    advapi32 = ctypes.WinDLL('advapi32', winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
    get_token_info = advapi32.GetTokenInformation
    get_token_info.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD]
    get_token_info.restype = wintypes.BOOL
    elevated = wintypes.DWORD()
    size = wintypes.DWORD()
    # GetCurrentProcessToken() pseudo-handle and TokenElevation.
    if not get_token_info(-4, 20, ctypes.byref(elevated),
                          ctypes.sizeof(elevated), ctypes.byref(size)):
        return True
    return bool(elevated.value)


def _open_windows_debug_log(path):
    """Open a Windows log for append without following a leaf reparse point."""
    # pylint: disable=import-outside-toplevel
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = [('Length', wintypes.USHORT),
                    ('MaximumLength', wintypes.USHORT),
                    ('Buffer', wintypes.LPWSTR)]

    class ObjectAttributes(ctypes.Structure):
        _fields_ = [('Length', wintypes.ULONG),
                    ('RootDirectory', wintypes.HANDLE),
                    ('ObjectName', ctypes.POINTER(UnicodeString)),
                    ('Attributes', wintypes.ULONG),
                    ('SecurityDescriptor', wintypes.LPVOID),
                    ('SecurityQualityOfService', wintypes.LPVOID)]

    class IoStatusBlock(ctypes.Structure):
        _fields_ = [('StatusOrPointer', wintypes.LPVOID),
                    ('Information', ctypes.c_size_t)]

    drive, tail = os.path.splitdrive(
        path[4:] if path.startswith('\\\\?\\') else path)
    if not re.fullmatch(r'[A-Za-z]:', drive) or not tail.startswith('\\') \
            or ':' in tail or '\0' in tail:
        raise PermissionError(
            errno.EACCES, 'debug log requires an absolute drive-letter file path', path)

    strict_path = _windows_debug_log_requires_strict_path()
    kernel32 = ctypes.WinDLL(
        'kernel32', use_last_error=True, winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
    attributes = 0x40  # OBJ_CASE_INSENSITIVE
    options = 0x20 | 0x40  # FILE_SYNCHRONOUS_IO_NONALERT | FILE_NON_DIRECTORY_FILE
    if strict_path:
        query_device = kernel32.QueryDosDeviceW
        query_device.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        query_device.restype = wintypes.DWORD
        target = ctypes.create_unicode_buffer(32768)
        if not query_device(drive, target, len(target)):
            code = ctypes.get_last_error()
            raise OSError(0, ctypes.FormatError(code).strip(), path, code)

        # A server can resolve junctions without reporting a reparse.
        # Open the direct local device without looking up the drive again.
        volume = target.value
        if not re.fullmatch(r'\\Device\\HarddiskVolume[0-9]+', volume, re.IGNORECASE):
            raise PermissionError(
                errno.EACCES, 'debug log requires a direct local volume', path)
        attributes |= 0x1000  # OBJ_DONT_REPARSE: check every component
    else:
        # Resolve the drive and parent directories normally. Open (but do
        # not follow) a reparse point at the leaf so fstat can reject it.
        volume = '\\??\\' + drive
        options |= 0x00200000  # FILE_OPEN_REPARSE_POINT

    buffer = ctypes.create_unicode_buffer(volume + tail)
    size = ctypes.sizeof(buffer)
    if size > 0xffff:
        raise OSError(errno.ENAMETOOLONG, 'debug log path is too long', path)
    name = UnicodeString(size - ctypes.sizeof(wintypes.WCHAR), size,
                         ctypes.cast(buffer, wintypes.LPWSTR))
    attrs = ObjectAttributes(ctypes.sizeof(ObjectAttributes), None,
                             ctypes.pointer(name), attributes, None, None)
    status_block = IoStatusBlock()
    handle = wintypes.HANDLE()
    ntdll = ctypes.WinDLL('ntdll', winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
    nt_create_file = ntdll.NtCreateFile
    nt_create_file.argtypes = [
        ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
        ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IoStatusBlock),
        wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
        wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG]
    nt_create_file.restype = wintypes.LONG
    status = nt_create_file(
        # APPEND_DATA, READ_ATTRIBUTES, SYNCHRONIZE
        ctypes.byref(handle), 0x4 | 0x80 | 0x100000,
        ctypes.byref(attrs), ctypes.byref(status_block), None,
        0x80,  # FILE_ATTRIBUTE_NORMAL
        0x3,  # FILE_SHARE_READ | FILE_SHARE_WRITE
        0x3,  # FILE_OPEN_IF (create if absent, never truncate)
        options, None, 0)
    if status < 0:
        to_dos_error = ntdll.RtlNtStatusToDosError
        to_dos_error.argtypes = [wintypes.LONG]
        to_dos_error.restype = wintypes.ULONG
        code = to_dos_error(status)
        raise OSError(0, ctypes.FormatError(code).strip(), path, code)

    try:
        return msvcrt.open_osfhandle(handle.value, os.O_APPEND | os.O_BINARY)
    except BaseException:
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(handle)
        raise


def _open_linux_debug_log(path):
    """Open an absolute log path for append without following symlinks."""
    parts = os.fsdecode(path).split(os.sep)
    # O_PATH needs only search permission on directories. Keep each
    # directory pinned while opening the next component relative to it.
    dir_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(os.sep, dir_flags)
    try:
        for part in parts[:-1]:
            if part:
                parent_fd = fd
                fd = os.open(part, dir_flags, dir_fd=parent_fd)
                os.close(parent_fd)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        return os.open(parts[-1], flags, 0o600, dir_fd=fd)
    finally:
        os.close(fd)


class NoFollowFileHandler(logging.FileHandler):
    """FileHandler that creates a private log and refuses a symlink at the file"""

    def _open(self):
        if os.name == 'nt':
            fd = _open_windows_debug_log(self.baseFilename)
        elif sys.platform.startswith('linux') and os.geteuid() == 0:
            # A parent symlink could redirect a privileged write.
            fd = _open_linux_debug_log(self.baseFilename)
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | \
                getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            try:
                lst = os.lstat(self.baseFilename)
            except FileNotFoundError:
                lst = None
            if lst is not None and stat.S_ISLNK(lst.st_mode):
                raise PermissionError(
                    errno.EACCES, 'refusing the debug log', self.baseFilename)
            fd = os.open(self.baseFilename, flags, 0o600)
        try:
            st = os.fstat(fd)
            reparse_point = (os.name == 'nt'
                             and st.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            wrong_owner = (hasattr(os, 'geteuid')
                           and os.geteuid() == 0 and st.st_uid != 0)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or reparse_point or wrong_owner:
                raise PermissionError(
                    errno.EACCES, 'refusing the debug log', self.baseFilename)
        except BaseException:
            os.close(fd)
            raise
        # FileHandler takes no errors argument before Python 3.9
        return open(fd, self.mode, encoding=self.encoding,
                    errors=getattr(self, 'errors', None))


class DelayLog:
    def __init__(self):
        self.queue = []
        self.msg = ''
        self.drained = False

    def read(self):
        yield from self.queue
        self.queue = []
        # The GUI reads once and then shows log records itself, but the
        # console handler keeps writing here.
        self.drained = True

    def write(self, msg):
        if self.drained:
            return
        self.msg += msg
        if self.msg and self.msg[-1] == '\n':
            self.queue.append(self.msg)
            self.msg = ''

    def flush(self):
        """Python flushes stderr at exit and returns 120 if it cannot"""


def init_log():
    """Set up the root logger

    This is one of the first steps in __init___
    """
    logger = logging.getLogger('bleachbit')
    # On Microsoft Windows when running frozen without the console,
    # avoid py2exe redirecting stderr to bleachbit.exe.log by not
    # writing to stderr because py2exe redirects stderr to a file.
    #
    # sys.frozen = 'console_exe' means the console is shown, which
    # does not require special handling.
    if hasattr(sys, 'frozen') and sys.frozen == 'windows_exe':  # pylint: disable=no-member
        sys.stderr = DelayLog()

    # debug if command line asks for it or if this a non-final release
    if is_debugging_enabled_via_cli():
        logger.setLevel(logging.DEBUG)
    else:
        logger.setLevel(logging.INFO)
    logger_sh = logging.StreamHandler()
    console_formatter = _ConsoleFormatter('%(message)s')
    logger_sh.setFormatter(console_formatter)
    logger.addHandler(logger_sh)

    # If --debug-log parameter was passed, set up the file handler here instead
    # of in CLI.py, so logs are captured from the very beginning.
    debug_log_path = None
    for i, arg in enumerate(sys.argv):
        # --debug-log /path/file format (space delimited)
        if arg == '--debug-log' and i + 1 < len(sys.argv):
            debug_log_path = sys.argv[i + 1]
            break
        # --debug-log=/path/file format (delimited with equals sign)
        if arg.startswith('--debug-log='):
            debug_log_path = arg.split('=', 1)[1]
            break

    if debug_log_path:
        try:
            # Private, as it may hold paths and the username, and not
            # through a link another user left at the path
            file_handler = NoFollowFileHandler(
                debug_log_path, encoding='utf-8')
        except OSError as e:
            logger.error('Cannot open debug log: %s', e)
            return logger
        # Keep lines with undecodable paths. FileHandler takes no errors
        # argument before Python 3.9.
        file_handler.stream.reconfigure(errors='backslashreplace')
        # Always use DEBUG level for log file.
        file_handler.setLevel(logging.DEBUG)
        # removed: %(name)s
        file_formatter = logging.Formatter(
            '%(asctime)s -  %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
        logger.debug('Debug log file initialized at %s', debug_log_path)

    return logger


def set_root_log_level(is_debug=False):
    """Adjust the root log level

    This runs later in the application's startup process when the
    configuration is loaded or after a change via the GUI.
    """
    root_logger = logging.getLogger('bleachbit')
    is_debug_effective = is_debug or is_debugging_enabled_via_cli()
    root_logger.setLevel(logging.DEBUG if is_debug_effective else logging.INFO)


class GtkLoggerHandler(logging.Handler):
    def __init__(self, append_text):
        logging.Handler.__init__(self)
        self.append_text = append_text
        self.msg = ''
        self.update_log_level()

    def update_log_level(self):
        """Set the log level"""
        from bleachbit.Options import options
        if is_debugging_enabled_via_cli() or options.get('debug'):
            self.min_level = logging.DEBUG
        else:
            self.min_level = logging.WARNING

    def emit(self, record):
        if record.levelno < self.min_level:
            return
        tag = 'error' if record.levelno >= logging.WARNING else None
        msg = record.getMessage()
        if record.exc_text:
            msg = msg + '\n' + record.exc_text
        self.append_text(msg + '\n', tag)

    def write(self, msg):
        self.msg += msg
        if self.msg and self.msg[-1] == '\n':
            tag = None
            self.append_text(self.msg, tag)
            self.msg = ''
