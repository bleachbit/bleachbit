# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

r"""
Functionality specific to Microsoft Windows

The Windows Registry terminology can be confusing. Take for example
the reference
* HKCU\\Software\\BleachBit
* CurrentVersion

These are the terms:
* 'HKCU' is an abbreviation for the hive HKEY_CURRENT_USER.
* 'HKCU\Software\BleachBit' is the key name.
* 'Software' is a sub-key of HCKU.
* 'BleachBit' is a sub-key of 'Software.'
* 'CurrentVersion' is the value name.
* '0.5.1' is the value data.


"""

# standard imports
import atexit
import base64
import ctypes
import errno
import functools
import glob
import hashlib
import logging
import ntpath
import os
import re
import shutil
import sys
import time
from ctypes import wintypes
from decimal import Decimal
from pathlib import Path
from threading import Thread, Event
from uuid import UUID

# first party imports
import bleachbit
from bleachbit import FileUtilities, General, ARCH_BITS, IS_WINDOWS
from bleachbit.Language import get_text as _

# Private handles keep the prototypes set below out of ctypes.windll
_kernel32 = ctypes.WinDLL(
    'kernel32', use_last_error=True) if IS_WINDOWS else None
_user32 = ctypes.WinDLL('user32', use_last_error=True) if IS_WINDOWS else None
_gdi32 = ctypes.WinDLL('gdi32', use_last_error=True) if IS_WINDOWS else None
_ntdll = ctypes.WinDLL('ntdll') if IS_WINDOWS else None

if IS_WINDOWS:
    import winreg
    import ntsecuritycon
    import pywintypes
    import win32api
    import win32clipboard
    import win32con
    import win32file
    import win32gui
    import win32process
    import win32security

    # Ensure GetClassInfo exists for compatibility and testing
    # Some win32gui builds don't have GetClassInfo, so we create a stub
    # In the future, consider GetClassInfoEx instead.
    # The signature mirrors win32gui.GetClassInfo.
    # pylint: disable-next=unused-argument
    def _get_class_info_fallback(hInstance, className):
        """Fallback GetClassInfo - returns a default atom value"""
        return (1234,)  # Return tuple with default atom

    # Force GetClassInfo to exist on the module for mocking compatibility
    # This ensures tests can patch it even if it doesn't exist natively
    setattr(win32gui, 'GetClassInfo', getattr(
        win32gui, 'GetClassInfo', _get_class_info_fallback))

    from win32com.shell import shell, shellcon

logger = logging.getLogger(__name__)

IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
# IsReparseTagNameSurrogate(): set for symlinks and junctions
IO_REPARSE_TAG_NAME_SURROGATE = 0x20000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_WRITE_ATTRIBUTES = 0x100
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# Names in the pygtkwin GTK bundle
GDK_DLL = 'gdk-3-vs17.dll'
GTK_DLL = 'gtk-3-vs17.dll'
GDK_TOPLEVEL_CLASS = 'gdkWindowToplevel'

SPLASH_ICON_SIZE_PX = 256  # 256x256 pixels
SPLASH_CLOSE_TIMEOUT_MS = 1000

WINDOWS_SYSTEM_VAR = 'WindowsSystem'
_WINDOWS_SYSTEM_VAR_RE = re.compile(
    rf'%{WINDOWS_SYSTEM_VAR}%', flags=re.IGNORECASE)

_delete_parent_lock_handle = None
_delete_parent_lock_key = None
_delete_parent_lock_top = None
# Final path of the locked parent; leaf handles are checked against it
_delete_parent_lock_final = None


class _POINT(ctypes.Structure):
    _fields_ = [('x', wintypes.LONG), ('y', wintypes.LONG)]


class _SIZE(ctypes.Structure):
    _fields_ = [('cx', wintypes.LONG), ('cy', wintypes.LONG)]


class _OSVERSIONINFOW(ctypes.Structure):
    _fields_ = [
        ('dwOSVersionInfoSize', wintypes.DWORD),
        ('dwMajorVersion', wintypes.DWORD),
        ('dwMinorVersion', wintypes.DWORD),
        ('dwBuildNumber', wintypes.DWORD),
        ('dwPlatformId', wintypes.DWORD),
        ('szCSDVersion', wintypes.WCHAR * 128),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ('BlendOp', wintypes.BYTE),
        ('BlendFlags', wintypes.BYTE),
        ('SourceConstantAlpha', wintypes.BYTE),
        ('AlphaFormat', wintypes.BYTE),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ('biSize', wintypes.DWORD),
        ('biWidth', wintypes.LONG),
        ('biHeight', wintypes.LONG),
        ('biPlanes', wintypes.WORD),
        ('biBitCount', wintypes.WORD),
        ('biCompression', wintypes.DWORD),
        ('biSizeImage', wintypes.DWORD),
        ('biXPelsPerMeter', wintypes.LONG),
        ('biYPelsPerMeter', wintypes.LONG),
        ('biClrUsed', wintypes.DWORD),
        ('biClrImportant', wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [('bmiHeader', _BITMAPINFOHEADER),
                ('bmiColors', wintypes.DWORD * 3)]


_BI_RGB = 0
_DIB_RGB_COLORS = 0
_AC_SRC_OVER = 0
_AC_SRC_ALPHA = 1
_ULW_ALPHA = 2


def get_splash_screen_delay_seconds():
    value = os.environ.get('BLEACHBIT_SPLASH_SCREEN_DELAY')
    if not value:
        return 0.0
    try:
        delay = float(value)
    except ValueError:
        logger.warning(
            'invalid BLEACHBIT_SPLASH_SCREEN_DELAY value: %r', value)
        return 0.0
    if delay < 0:
        logger.warning(
            'negative BLEACHBIT_SPLASH_SCREEN_DELAY value: %r', value)
        return 0.0
    return delay


def _get_environ_case_insensitive(environ, varname):
    """Get a Windows environment variable from a mapping."""
    if varname in environ:
        return environ[varname]
    varname_lower = varname.lower()
    for key, value in environ.items():
        if key.lower() == varname_lower:
            return value
    return None


def _is_64_bit_windows(environ):
    """Return whether the environment indicates a 64-bit Windows OS."""
    if _get_environ_case_insensitive(environ, 'ProgramW6432'):
        return True
    if _get_environ_case_insensitive(environ, 'PROCESSOR_ARCHITEW6432'):
        return True
    arch = _get_environ_case_insensitive(environ, 'PROCESSOR_ARCHITECTURE')
    return bool(arch and arch.upper() in ('AMD64', 'ARM64', 'IA64'))


@functools.lru_cache(maxsize=1)
def get_system_windows_directory():
    """Return the shared Windows directory, not a per-user RDS directory."""
    if not IS_WINDOWS:
        raise OSError(
            'The Windows system directory is only available on Windows')
    get_directory = _kernel32.GetSystemWindowsDirectoryW
    get_directory.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    get_directory.restype = wintypes.UINT
    size = wintypes.MAX_PATH
    while True:
        buf = ctypes.create_unicode_buffer(size)
        needed = get_directory(buf, size)
        if not needed:
            error = ctypes.WinError(ctypes.get_last_error())
            raise OSError(
                f'GetSystemWindowsDirectoryW failed: {error}') from error
        if needed < size:
            return buf.value
        size = needed


def get_windows_system_paths(environ=None, process_bits=None):
    """Return Windows system directories for native and 32-bit targets.

    On a 32-bit process running on 64-bit Windows, System32 is redirected to
    SysWOW64, so Sysnative is used for the native 64-bit system directory.

    Returns:
        list: A list of Windows system directory paths. On 64-bit Windows,
              this typically includes both the native system directory
              (System32 or Sysnative) and SysWOW64. On 32-bit Windows,
              only System32 is returned. Returns an empty list if the
              Windows directory cannot be determined.

    """
    try:
        windir = get_system_windows_directory()
    except OSError:
        return []
    environ = os.environ if environ is None else environ
    process_bits = process_bits or ARCH_BITS
    if _is_64_bit_windows(environ):
        native = 'Sysnative' if process_bits == 32 else 'System32'
        paths = (ntpath.join(windir, native), ntpath.join(windir, 'SysWOW64'))
    else:
        paths = (ntpath.join(windir, 'System32'), )

    return list(paths)


def expand_windows_system_vars(pathname, system_paths=None):
    """Expand the multi-value %WindowsSystem% variable in a path.

    Args:
        pathname: The path string containing the %WindowsSystem% variable.
        system_paths: Optional list of system paths to use. If not provided,
                     the function will query the Windows system directories.

    Returns:
        list: A list of expanded path strings, one for each system path.
    """
    if not _WINDOWS_SYSTEM_VAR_RE.search(pathname):
        return [pathname]
    if system_paths is None:
        system_paths = get_windows_system_paths()
    if not system_paths and not IS_WINDOWS:
        # Outside Windows there is no lookup to refuse, so keep the
        # variable literal as with any unknown variable.
        return [pathname]
    return [
        _WINDOWS_SYSTEM_VAR_RE.sub(
            lambda _match, system_path=system_path: system_path, pathname)
        for system_path in system_paths
    ]


def _get_window_handle(window):
    """Return the HWND of a GTK window, or None"""
    gdk_window = window.get_window() if window is not None else None
    if gdk_window is None:
        return None
    try:
        # Never loads or searches for the DLL
        # pylint: disable-next=possibly-used-before-assignment
        module = win32api.GetModuleHandle(GDK_DLL)
    # pylint: disable-next=possibly-used-before-assignment
    except pywintypes.error:
        return None
    try:
        # Private handles keep these prototypes off the shared ctypes ones
        gdk = ctypes.CDLL(GDK_DLL, handle=module)
        get_handle = gdk.gdk_win32_window_get_handle
        get_handle.restype = ctypes.c_void_p
        get_handle.argtypes = (ctypes.c_void_p,)
        python = ctypes.PyDLL('python dll', handle=sys.dllhandle)
        get_pointer = python.PyCapsule_GetPointer
        get_pointer.restype = ctypes.c_void_p
        get_pointer.argtypes = (ctypes.py_object, ctypes.c_char_p)
        pointer = get_pointer(gdk_window.__gpointer__, None)
    except (AttributeError, ValueError):
        logger.debug('no window handle for %r', gdk_window, exc_info=True)
        return None
    return get_handle(pointer) or None


def _get_open_file_name(parent, title, flags=0, **kwargs):
    """Show the native file dialog"""
    # pylint: disable-next=possibly-used-before-assignment
    flags |= (win32con.OFN_EXPLORER
              | win32con.OFN_FILEMUSTEXIST
              | win32con.OFN_HIDEREADONLY
              | win32con.OFN_DONTADDTORECENT)
    # The dialog moves to the picked folder, which could then not be deleted.
    # OFN_NOCHANGEDIR has no effect here.
    cwd = os.getcwd()
    try:
        return win32gui.GetOpenFileNameW(
            _get_window_handle(parent), Flags=flags, Title=title, **kwargs)
    finally:
        try:
            os.chdir(cwd)
        except OSError as e:
            # Deleted in the meantime, keep what the user picked
            logger.warning('Cannot return to the folder %s: %s', cwd, e)


def browse_file(parent, title, dereference=False):
    """Ask the user to select a single file.  Return full path

    A picked shortcut gives the shortcut itself, or with dereference the
    file it points to.
    """
    flags = 0 if dereference else win32con.OFN_NODEREFERENCELINKS
    try:
        ret = _get_open_file_name(parent, title, flags)
    except pywintypes.error as e:
        if 0 == e.winerror:
            logger.debug('browse_file(): user cancelled')
        else:
            logger.exception('exception in browse_file()')
        return None
    return ret[0]


def browse_files(parent, title):
    """Ask the user to select files.  Return full paths"""
    try:
        ret = _get_open_file_name(parent, title,
                                  # A shortcut itself, not its target
                                  win32con.OFN_ALLOWMULTISELECT
                                  | win32con.OFN_NODEREFERENCELINKS,
                                  MaxFile=2 ** 20)
    except pywintypes.error as e:
        if 0 == e.winerror:
            logger.debug('browse_files(): user cancelled')
        else:
            logger.exception('exception in browse_files()')
        return None
    _split = ret[0].split('\x00')
    if 1 == len(_split):
        # only one filename
        return _split
    dirname = _split[0]
    return [os.path.join(dirname, fname) for fname in _split[1:]]


def browse_folder(parent, title):
    """Ask the user to select a folder.  Return full path."""
    # pylint: disable-next=possibly-used-before-assignment
    flags = shellcon.BIF_RETURNONLYFSDIRS | shellcon.BIF_EDITBOX
    # pylint: disable-next=possibly-used-before-assignment
    pidl = shell.SHBrowseForFolder(
        _get_window_handle(parent), None, title, flags)[0]
    if pidl is None:
        # user cancelled
        return None
    try:
        return shell.SHGetPathFromIDListW(pidl)
    except pywintypes.com_error:
        # a virtual folder such as This PC, or a path over MAX_PATH
        logger.exception('exception in browse_folder()')
        return None


def csidl_to_environ(varname, csidl):
    """Define an environment variable from a CSIDL for use in CleanerML and Winapp2.ini"""
    try:
        sppath = shell.SHGetSpecialFolderPath(None, csidl)
    except Exception:
        logger.info(
            'exception when getting special folder path for %s', varname)
        return
    # there is exception handling in set_environ()
    set_environ(varname, sppath)


def _low_trust_folders():
    """Folders in the profile that low-integrity or AppContainer code writes"""
    folders = []
    temp = os.environ.get('TEMP')
    if temp:
        folders.append(os.path.join(temp, 'Low'))
    userprofile = os.environ.get('USERPROFILE')
    if userprofile:
        folders.append(os.path.join(userprofile, 'AppData', 'LocalLow'))
    localappdata = os.environ.get('LOCALAPPDATA')
    if localappdata:
        folders.append(os.path.join(localappdata, 'Packages'))
        # Protected Mode Internet Explorer
        for name in ('INetCache', 'INetCookies', 'History',
                     'Temporary Internet Files', 'IECompatCache',
                     'IECompatUaCache'):
            folders.append(os.path.join(
                localappdata, 'Microsoft', 'Windows', name, 'Low'))
    appdata = os.environ.get('APPDATA')
    if appdata:
        folders.append(os.path.join(
            appdata, 'Microsoft', 'Windows', 'Cookies', 'Low'))
    return folders


_SE_FILE_OBJECT = 1
_LABEL_SECURITY_INFORMATION = 0x10
_ACL_SIZE_INFORMATION_CLASS = 2
_SYSTEM_MANDATORY_LABEL_ACE_TYPE = 0x11
_SECURITY_MANDATORY_MEDIUM_RID = 0x2000
_SECURITY_MANDATORY_HIGH_RID = 0x3000
# Directory -> labeled below Medium; never changes upwards for Low code
_low_label_cache = {}
# (profile, directory) -> answer of _low_label_below_profile() taken only
# from _low_label_cache, so it cannot change either
_low_label_verdicts = {}
# (variables, working directory) -> _low_trust_folders() for comparison
_low_trust_folders_compared = (None, ())


def _low_trust_folders_for_comparison():
    """Return _low_trust_folders() as _path_for_comparison() spells them"""
    # pylint: disable-next=global-statement
    global _low_trust_folders_compared
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = None
    key = (tuple(os.environ.get(name) for name in
                 ('TEMP', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA')), cwd)
    if cwd is not None and _low_trust_folders_compared[0] == key:
        return _low_trust_folders_compared[1]
    folders = []
    for folder in _low_trust_folders():
        try:
            folders.append(_path_for_comparison(folder))
        except (OSError, ValueError):
            continue
    if cwd is not None:
        _low_trust_folders_compared = (key, tuple(folders))
    return folders


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [('AceType', ctypes.c_ubyte), ('AceFlags', ctypes.c_ubyte),
                ('AceSize', wintypes.WORD)]


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [('AceCount', wintypes.DWORD),
                ('AclBytesInUse', wintypes.DWORD),
                ('AclBytesFree', wintypes.DWORD)]


@functools.lru_cache(maxsize=None)
def _advapi32():
    """Return advapi32 with the prototypes of the label check"""
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    return advapi32


def _mandatory_label_rid(path):
    """Return the integrity level of the mandatory label on path

    A missing label means Medium. A missing path raises
    FileNotFoundError, other failures OSError.
    """
    advapi32 = _advapi32()
    sacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(
        FileUtilities.extended_path(path), _SE_FILE_OBJECT,
        _LABEL_SECURITY_INFORMATION, None, None, None,
        ctypes.byref(sacl), ctypes.byref(descriptor))
    if rc in (2, 3):
        raise FileNotFoundError(errno.ENOENT, 'no such directory', path)
    if rc:
        raise OSError(0, f'GetNamedSecurityInfo failed: {rc}', path, rc)
    try:
        if not sacl:
            return _SECURITY_MANDATORY_MEDIUM_RID
        info = _ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(
                sacl, ctypes.byref(info), ctypes.sizeof(info),
                _ACL_SIZE_INFORMATION_CLASS):
            raise _last_error(path)
        for index in range(info.AceCount):
            ace = ctypes.c_void_p()
            if not advapi32.GetAce(sacl, index, ctypes.byref(ace)):
                raise _last_error(path)
            header = ctypes.cast(ace, ctypes.POINTER(_ACE_HEADER)).contents
            if header.AceType != _SYSTEM_MANDATORY_LABEL_ACE_TYPE:
                continue
            # The SID follows the header and the access mask
            sid = ace.value + ctypes.sizeof(_ACE_HEADER) + 4
            count = advapi32.GetSidSubAuthorityCount(sid).contents.value
            return advapi32.GetSidSubAuthority(sid, count - 1).contents.value
        return _SECURITY_MANDATORY_MEDIUM_RID
    finally:
        local_free = _kernel32.LocalFree
        local_free.argtypes = [wintypes.HLOCAL]
        local_free.restype = wintypes.HLOCAL
        local_free(descriptor)


def _low_label_below_profile(directory):
    """Return True if directory, or one between it and the profile, has
    a mandatory label below Medium, where low-integrity code may write

    The list in _low_trust_folders() names the known ones; the label is
    what gives the access, so it decides. A label that cannot be read
    counts as low. The caller passes a path normalized for comparison.
    """
    userprofile = os.environ.get('USERPROFILE')
    if not userprofile:
        return False
    try:
        profile = _path_for_comparison(userprofile)
        if directory == profile or \
                os.path.commonpath((profile, directory)) != profile:
            return False
    except (OSError, ValueError):
        return False
    # relpath() would normalize away a literal trailing dot via abspath().
    rel = directory[len(profile):].lstrip(os.sep)
    verdict = _low_label_verdicts.get((profile, rel))
    if verdict is not None:
        return verdict
    prefix = profile
    for part in rel.split(os.sep):
        prefix = os.path.join(prefix, part)
        key = os.path.normcase(prefix)
        low = _low_label_cache.get(key)
        if low is None:
            try:
                low = _mandatory_label_rid(prefix) < \
                    _SECURITY_MANDATORY_MEDIUM_RID
            except FileNotFoundError:
                return False
            except OSError:
                return True
            _low_label_cache[key] = low
        if low:
            _low_label_verdicts[(profile, rel)] = True
            return True
    _low_label_verdicts[(profile, rel)] = False
    return False


def _path_in_low_trust_folder(pathname):
    """Check if a path is under one of the low trust folders"""
    try:
        compare_path = _path_for_comparison(pathname)
    except (OSError, ValueError):
        return False
    for folder_path in _low_trust_folders_for_comparison():
        # Both are spelled the same way, so commonpath() can only give
        # folder_path when the path starts with it
        if not compare_path.startswith(folder_path):
            continue
        try:
            common = os.path.commonpath((folder_path, compare_path))
        except (OSError, ValueError):
            # commonpath() raises for paths on different drives
            continue
        if common == folder_path:
            return True
    # Folders the list does not name, such as Favorites
    return _low_label_below_profile(os.path.dirname(compare_path))


def _delete_parent_lock_needed(pathname):
    """
    Check if a parent directory lock is needed.

    This is needed on Windows outside the user's profile directory,
    where other users can plant a junction, and under the folders in
    the profile that sandboxed processes can write to.
    """
    if not IS_WINDOWS:
        return False
    if _path_in_low_trust_folder(pathname):
        return True
    return not _path_in_user_profile(pathname)


def untrusted_chain(pathname):
    """Whether a sandboxed process may have put a junction at or above
    pathname, which is so under the low trust folders"""
    return _path_in_low_trust_folder(pathname)


def reboot_delete_allowed(pathname):
    """Return whether a locked file may be marked for deletion at reboot

    smss.exe deletes it as SYSTEM at boot, through any junction put in
    the path by then, so not in a folder others can write to.
    """
    return not _delete_parent_lock_needed(pathname)


def _path_for_comparison(pathname):
    """
    Normalize a path for comparison.
    """
    path = FileUtilities.extended_path_undo(pathname)
    if os.path.splitdrive(path)[0] and os.path.isabs(path):
        # Match extended_path() and the parent lock's literal spelling.
        path = os.path.normpath(path)
    else:
        path = os.path.abspath(path)
    if '~' in path:
        # 8.3 names, as in %TEMP% for a long user name, spell the same path
        try:
            # \\?\ so a path past MAX_PATH resolves too
            # pylint: disable-next=possibly-used-before-assignment
            path = FileUtilities.extended_path_undo(win32file.GetLongPathName(
                FileUtilities.extended_path(path)))
        except pywintypes.error:
            pass
    return os.path.normcase(path)


def _path_in_user_profile(pathname):
    """
    Check if a path is within the user's profile directory.
    """
    userprofile = os.environ.get('USERPROFILE')
    if not userprofile:
        return False
    try:
        profile_path = _path_for_comparison(userprofile)
        compare_path = _path_for_comparison(pathname)
        return os.path.commonpath((profile_path, compare_path)) == profile_path
    except (OSError, ValueError):
        return False


def _delete_parent_directory(pathname):
    """Get the parent directory of a file or directory, spelled as given

    Not through abspath(): Win32 drops a trailing dot from a middle
    component, which would put the lock on a sibling of the parent.
    """
    path = FileUtilities.extended_path_undo(pathname)
    if not os.path.isabs(path):
        path = os.path.abspath(path)
    return FileUtilities.extended_path(os.path.dirname(os.path.normpath(path)))


def _close_delete_parent_lock():
    """Close the parent lock handle."""
    # The parent lock is process-wide state.
    # pylint: disable-next=global-statement
    global _delete_parent_lock_handle
    # pylint: disable-next=global-statement
    global _delete_parent_lock_key
    # pylint: disable-next=global-statement
    global _delete_parent_lock_top
    # pylint: disable-next=global-statement
    global _delete_parent_lock_final
    if _delete_parent_lock_handle is not None:
        logger.debug('Closing parent lock handle for %s',
                     _delete_parent_lock_key)
        # Forget it first, so a handle that fails to close is not retried
        handle = _delete_parent_lock_handle
        _delete_parent_lock_handle = None
        _delete_parent_lock_key = None
        _delete_parent_lock_top = None
        _delete_parent_lock_final = None
        # pylint: disable-next=possibly-used-before-assignment
        win32file.CloseHandle(handle)


class UnsafeDeletePathError(PermissionError):
    """A link or a path mismatch made a locked delete unsafe."""


def _check_delete_parent(handle, pathname):
    """Refuse the parent locked by handle if it is a symlink or junction"""
    try:
        info = win32file.GetFileInformationByHandleEx(
            handle, win32file.FileAttributeTagInfo)
        attrs = info['FileAttributes']
        is_link = info['ReparseTag'] & IO_REPARSE_TAG_NAME_SURROGATE
    except pywintypes.error as e:
        # Some devices have no tag (invalid function/parameter, not supported)
        if e.winerror not in (1, 50, 87):
            raise
        attrs = win32file.GetFileInformationByHandle(handle)[0]
        is_link = True
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT and is_link:
        raise UnsafeDeletePathError(
            errno.EACCES, "Refusing to delete through a directory link", pathname)


@functools.lru_cache(maxsize=None)
def _kernel32_api():
    """Return the kernel32 handle with the prototypes of the handle checks"""
    kernel32 = _kernel32
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.GetLongPathNameW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetLongPathNameW.restype = wintypes.DWORD
    kernel32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD]
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    return kernel32


class _FinalPathUnsupported(OSError):
    """The file system cannot answer a final path query"""


def _path_check_error(what, pathname):
    """Return the OSError for a path check that failed with the last error"""
    error = ctypes.WinError(ctypes.get_last_error())
    return OSError(errno.EACCES, f'{what} before delete(): {error}', pathname)


def _path_from_buffer(call, what, pathname):
    """Return the path call(buffer, size) writes, growing the buffer to fit"""
    size = 1024
    while True:
        buf = ctypes.create_unicode_buffer(size)
        needed = call(buf, size)
        if needed == 0:
            # ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED: a redirector
            # without the query, such as WebDAV
            if ctypes.get_last_error() in (1, 50):
                raise _FinalPathUnsupported(
                    errno.EACCES, f'{what}: not supported here', pathname)
            raise _path_check_error(what, pathname)
        # When it did not fit, the size needed counts the terminating NUL
        if needed < size:
            return buf.value
        size = needed


def _long_path(path, pathname):
    """Return path with any 8.3 names expanded, following no link"""
    kernel32 = _kernel32_api()
    return _path_from_buffer(
        lambda buf, size: kernel32.GetLongPathNameW(path, buf, size),
        f'Cannot resolve {path}', pathname)


def _final_path_by_handle(handle, pathname):
    """Return the \\\\?\\ path of the directory at handle, links resolved"""
    kernel32 = _kernel32_api()
    return _path_from_buffer(
        # 0 is VOLUME_NAME_DOS
        lambda buf, size: kernel32.GetFinalPathNameByHandleW(
            int(handle), buf, size, 0),
        'Cannot resolve the locked directory', pathname)


def _final_path_at_path(path, pathname, *, follow):
    """Return the normalized path of an entry opened for attributes."""
    kernel32 = _kernel32_api()
    flags = win32con.FILE_FLAG_BACKUP_SEMANTICS
    if not follow:
        flags |= FILE_FLAG_OPEN_REPARSE_POINT
    handle = kernel32.CreateFileW(
        path,
        0x80,  # FILE_READ_ATTRIBUTES
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE |
        win32con.FILE_SHARE_DELETE,
        None,
        win32con.OPEN_EXISTING,
        flags,
        None)
    if handle is None or handle == INVALID_HANDLE_VALUE:
        raise _path_check_error(f'Cannot open {path}', pathname)
    try:
        return _final_path_by_handle(handle, pathname)
    finally:
        kernel32.CloseHandle(handle)


def _matches_final_path(final, expected, pathname):
    """Compare a normalized handle path to a spelling that may use case aliases."""
    final = final.rstrip('\\')
    expected = expected.rstrip('\\')
    if final == expected:
        return True
    if os.path.normcase(final) != os.path.normcase(expected):
        return False
    prefix, final_tail = os.path.splitdrive(final)
    expected_drive, expected_tail = os.path.splitdrive(expected)
    if prefix != expected_drive:
        return False
    for actual, wanted in zip(final_tail.lstrip('\\').split('\\'),
                              expected_tail.lstrip('\\').split('\\')):
        current = prefix + '\\' + actual
        # Only the filesystem can tell whether a differently cased name
        # is an alias. Open the entry itself, not a link's target.
        if actual != wanted and _final_path_at_path(
                prefix + '\\' + wanted, pathname, follow=False) != current:
            return False
        prefix = current
    return True


class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
    _fields_ = [('FileAttributes', wintypes.DWORD),
                ('ReparseTag', wintypes.DWORD)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [('dwFileAttributes', wintypes.DWORD),
                ('ftCreationTime', wintypes.FILETIME),
                ('ftLastAccessTime', wintypes.FILETIME),
                ('ftLastWriteTime', wintypes.FILETIME),
                ('dwVolumeSerialNumber', wintypes.DWORD),
                ('nFileSizeHigh', wintypes.DWORD),
                ('nFileSizeLow', wintypes.DWORD),
                ('nNumberOfLinks', wintypes.DWORD),
                ('nFileIndexHigh', wintypes.DWORD),
                ('nFileIndexLow', wintypes.DWORD)]


def _last_error(pathname):
    """Return the OSError for the last Win32 error, with errno mapped"""
    code = ctypes.get_last_error()
    return OSError(0, ctypes.FormatError(code).strip(), pathname, code)


def _handle_attributes_and_tag(handle, pathname):
    """Return the attributes and reparse tag of an open handle"""
    kernel32 = _kernel32_api()
    info = _FILE_ATTRIBUTE_TAG_INFO()
    if kernel32.GetFileInformationByHandleEx(
            handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        return info.FileAttributes, info.ReparseTag
    # Some devices have no tag (invalid function/parameter, not supported)
    if ctypes.get_last_error() not in (1, 50, 87):
        raise _last_error(pathname)
    basic = _BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(basic)):
        raise _last_error(pathname)
    # Without a tag, treat any reparse point as a link
    return basic.dwFileAttributes, IO_REPARSE_TAG_NAME_SURROGATE


def directory_final_path(path, follow=False, *, on_link=None):
    """Return the final path of the directory at path, else None

    A missing path, a file, and a junction or symlink unless follow is
    set, give None. If supplied, on_link reports a directory link that
    was refused.
    """
    kernel32 = _kernel32_api()
    flags = win32con.FILE_FLAG_BACKUP_SEMANTICS
    if not follow:
        flags |= FILE_FLAG_OPEN_REPARSE_POINT
    handle = kernel32.CreateFileW(
        FileUtilities.extended_path(path),
        0x80,  # FILE_READ_ATTRIBUTES
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE |
        win32con.FILE_SHARE_DELETE,
        None, win32con.OPEN_EXISTING, flags, None)
    if handle is None or handle == INVALID_HANDLE_VALUE:
        return None
    try:
        attrs, tag = _handle_attributes_and_tag(handle, path)
        if not attrs & FILE_ATTRIBUTE_DIRECTORY:
            return None
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT and \
                tag & IO_REPARSE_TAG_NAME_SURROGATE:
            # The bare mask is the fallback when no tag could be read.
            if on_link is not None and tag != IO_REPARSE_TAG_NAME_SURROGATE:
                on_link(path)
            return None
        return _final_path_by_handle(handle, path)
    except _FinalPathUnsupported:
        # The spelling then, as the lock tolerates the same
        return FileUtilities.extended_path(os.path.abspath(
            FileUtilities.extended_path_undo(path)))
    except OSError:
        return None
    finally:
        kernel32.CloseHandle(handle)


class _FILE_DISPOSITION_INFO(ctypes.Structure):
    _fields_ = [('DeleteFile', ctypes.c_ubyte)]


class _FILE_DISPOSITION_INFO_EX(ctypes.Structure):
    _fields_ = [('Flags', wintypes.DWORD)]


def check_leaf_handle(handle, path):
    """Refuse a handle opened by path that left the locked parent

    The lock keeps the parent from being renamed, not from being made a
    junction once it is empty, so what the path reached is compared with
    where the lock says it is.
    """
    if _delete_parent_lock_final is None:
        return
    parent = _delete_parent_directory(path)
    if parent != _delete_parent_lock_key:
        # A case-only spelling can name a different directory.
        if os.path.normcase(parent) == os.path.normcase(_delete_parent_lock_key):
            raise UnsafeDeletePathError(
                errno.EACCES, "The parent path spelling did not match the lock",
                path)
        return
    # The handle spells the leaf by its long name, like the parent
    plain = FileUtilities.strip_trailing_sep(
        FileUtilities.extended_path_undo(path))
    name = os.path.basename(FileUtilities.extended_path_undo(
        _long_path(FileUtilities.extended_path(plain), path)))
    expected = _delete_parent_lock_final.rstrip('\\') + '\\' + name
    final = _final_path_by_handle(handle, path)
    if os.path.dirname(final) != os.path.dirname(expected) or \
            not _matches_final_path(final, expected, path):
        logger.debug('%s resolves to %s, not %s', path, final, expected)
        raise UnsafeDeletePathError(
            errno.EACCES, "The opened path did not match the expected path", path)


class _FILE_BASIC_INFO(ctypes.Structure):
    _fields_ = [('CreationTime', ctypes.c_longlong),
                ('LastAccessTime', ctypes.c_longlong),
                ('LastWriteTime', ctypes.c_longlong),
                ('ChangeTime', ctypes.c_longlong),
                ('FileAttributes', wintypes.DWORD)]


def clear_readonly(handle, path):
    """Clear the read-only attribute through handle, opened with
    FILE_WRITE_ATTRIBUTES; leave links alone and return whether it changed"""
    attrs, tag = _handle_attributes_and_tag(handle, path)
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT and \
            tag & IO_REPARSE_TAG_NAME_SURROGATE:
        return False
    if not attrs & win32con.FILE_ATTRIBUTE_READONLY:
        return False
    # Zero times leave them unchanged, and so would zero attributes
    info = _FILE_BASIC_INFO(0, 0, 0, 0,
                            attrs & ~win32con.FILE_ATTRIBUTE_READONLY
                            or win32con.FILE_ATTRIBUTE_NORMAL)
    if not _kernel32_api().SetFileInformationByHandle(
            handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
        raise _last_error(path)
    return True


def _open_leaf(path, access):
    """Open path as itself with access, checked against the parent lock"""
    kernel32 = _kernel32_api()
    handle = kernel32.CreateFileW(
        FileUtilities.extended_path(path),
        access | 0x80,  # FILE_READ_ATTRIBUTES
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE |
        win32con.FILE_SHARE_DELETE,
        None, win32con.OPEN_EXISTING,
        win32con.FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
        None)
    if handle is None or handle == INVALID_HANDLE_VALUE:
        raise _last_error(path)
    try:
        check_leaf_handle(handle, path)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise
    return handle


def clear_path_readonly(path):
    """Clear read-only through a handle checked against the parent lock"""
    handle = _open_leaf(path, FILE_WRITE_ATTRIBUTES)
    try:
        return clear_readonly(handle, path)
    finally:
        _kernel32_api().CloseHandle(handle)


def _set_delete_disposition(handle, path):
    """Mark an open leaf for deletion"""
    kernel32 = _kernel32_api()
    # POSIX semantics drop the name at once, as os.remove() does,
    # even while another handle holds the file open; older systems
    # and file systems only know delete-on-close
    info_ex = _FILE_DISPOSITION_INFO_EX(0x1 | 0x2)
    if kernel32.SetFileInformationByHandle(
            handle, 21, ctypes.byref(info_ex), ctypes.sizeof(info_ex)):
        return
    # ERROR_NOT_SUPPORTED, ERROR_INVALID_PARAMETER
    if ctypes.get_last_error() not in (50, 87):
        raise _last_error(path)
    info = _FILE_DISPOSITION_INFO(1)
    if not kernel32.SetFileInformationByHandle(
            handle, 4, ctypes.byref(info), ctypes.sizeof(info)):
        raise _last_error(path)


def remove_file(path):
    """Delete a file, link or empty directory through a checked handle

    Stands in for os.remove() and os.rmdir() under the parent lock, which
    would look the path up again.
    """
    kernel32 = _kernel32_api()
    handle = _open_leaf(path, win32con.DELETE)
    try:
        try:
            _set_delete_disposition(handle, path)
        except PermissionError as e:
            if e.winerror != 5:  # ERROR_ACCESS_DENIED, also used for read-only
                raise
            # Request write attributes only on retry. Clear and delete
            # through the same checked handle, without another lookup.
            retry = _open_leaf(path, win32con.DELETE | FILE_WRITE_ATTRIBUTES)
            try:
                if not clear_readonly(retry, path):
                    raise
                _set_delete_disposition(retry, path)
            finally:
                kernel32.CloseHandle(retry)
    finally:
        kernel32.CloseHandle(handle)


def rename_in_place(src, dst):
    """Rename src to dst, in the same directory, through a checked handle"""
    kernel32 = _kernel32_api()
    name = os.path.basename(FileUtilities.extended_path_undo(dst))
    handle = _open_leaf(src, 0x10000)  # DELETE
    try:
        if _delete_parent_lock_final is not None and \
                _delete_parent_directory(src) == _delete_parent_lock_key:
            new = _delete_parent_lock_final.rstrip('\\') + '\\' + name
        else:
            new = FileUtilities.extended_path(dst)

        # Windows counts UTF-16 code units, not Python characters.
        name_bytes = len(new.encode('utf-16-le', errors='surrogatepass'))

        class _FILE_RENAME_INFO(ctypes.Structure):
            _fields_ = [('Flags', wintypes.DWORD),
                        ('RootDirectory', wintypes.HANDLE),
                        ('FileNameLength', wintypes.DWORD),
                        ('FileName', ctypes.c_wchar * (name_bytes // 2 + 1))]
        info = _FILE_RENAME_INFO()
        info.FileNameLength = name_bytes
        info.FileName = new
        if not kernel32.SetFileInformationByHandle(
                handle, 3, ctypes.byref(info), ctypes.sizeof(info)):
            raise _last_error(src)
    finally:
        kernel32.CloseHandle(handle)


def open_nofollow_fd(path, flags, _mode=0o600):
    """os.open() that refuses a link at path itself

    os.open() has no O_NOFOLLOW on Windows. CreateFileW with
    FILE_FLAG_OPEN_REPARSE_POINT opens a link as the link, and the
    handle tells what it is before anything is done to it.
    """
    # pylint: disable-next=import-outside-toplevel
    import msvcrt
    access = 0x80  # FILE_READ_ATTRIBUTES, for the tag
    if flags & (os.O_WRONLY | os.O_RDWR):
        access |= win32con.GENERIC_WRITE
    if not flags & os.O_WRONLY:
        access |= win32con.GENERIC_READ
    if flags & os.O_CREAT:
        disposition = win32con.CREATE_NEW if flags & os.O_EXCL \
            else win32con.OPEN_ALWAYS
    else:
        disposition = win32con.OPEN_EXISTING
    kernel32 = _kernel32_api()
    handle = kernel32.CreateFileW(
        FileUtilities.extended_path(path), access,
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE, None,
        disposition,
        win32con.FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, None)
    if handle is None or handle == INVALID_HANDLE_VALUE:
        raise _last_error(path)
    try:
        attrs, tag = _handle_attributes_and_tag(handle, path)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT and \
                tag & IO_REPARSE_TAG_NAME_SURROGATE:
            raise OSError(errno.EACCES, 'refusing to open a link', path)
        check_leaf_handle(handle, path)
        # the descriptor owns the handle from here
        fd = msvcrt.open_osfhandle(handle, flags & os.O_APPEND)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise
    if flags & os.O_TRUNC:
        try:
            os.ftruncate(fd, 0)
        except BaseException:
            os.close(fd)
            raise
    return fd


def _expected_parent_path(pathname, top=None):
    """Return the parent of pathname as reached following no link below top

    Links at or above top are followed, as the walk did, except that a
    top pinned by FileUtilities.pin_top() keeps the final path it had
    then. Without a top above the parent, the drive is the top.
    """
    parent = FileUtilities.extended_path_undo(
        _long_path(_delete_parent_directory(pathname), pathname))
    anchor = None
    if top is not None and untrusted_chain(str(top)):
        # The pin may have followed what another process put there, so
        # the drive is the anchor, as without a top
        top = None
    pinned = getattr(top, 'ident', None)
    if top is not None:
        try:
            top = FileUtilities.extended_path_undo(top)
            if not os.path.isabs(top):
                top = os.path.abspath(top)
            top = FileUtilities.extended_path_undo(_long_path(
                FileUtilities.extended_path(os.path.normpath(top)), pathname))
        except (OSError, ValueError):
            top = None
        # relpath() folds case and can select a distinct sibling as top.
        if top is not None and (parent == top or
                                parent.startswith(top.rstrip('\\') + '\\')):
            anchor = top
    if anchor is None:
        pinned = None
        anchor = os.path.splitdrive(parent)[0] + os.sep
    rel = parent[len(anchor.rstrip('\\')):].lstrip('\\')
    if pinned is not None:
        final = pinned
    else:
        final = _final_path_at_path(
            FileUtilities.extended_path(anchor), pathname, follow=True)
    if not rel:
        return final
    return final.rstrip('\\') + '\\' + rel


def _check_delete_parent_path(handle, pathname, top=None):
    """Refuse the parent locked by handle if a link above it was followed

    None where the file system cannot tell; the lock itself still holds.
    """
    try:
        final = _final_path_by_handle(handle, pathname)
        expected = _expected_parent_path(pathname, top)
    except _FinalPathUnsupported as e:
        logger.debug('%s: %s', pathname, e)
        return None
    if not _matches_final_path(final, expected, pathname):
        logger.debug('%s resolves to %s, not %s', pathname, final, expected)
        raise UnsafeDeletePathError(
            errno.EACCES, "The locked directory did not match the expected path",
            pathname)
    return final


def _lock_delete_parent(pathname, top=None):
    """
    Lock the parent directory of pathname to prevent it from being deleted.

    This function does not perform the deletion. top is the directory
    the walk that found pathname started from, if any.
    """
    # The parent lock is process-wide state.
    # pylint: disable-next=global-statement
    global _delete_parent_lock_handle
    # pylint: disable-next=global-statement
    global _delete_parent_lock_key
    # pylint: disable-next=global-statement
    global _delete_parent_lock_top
    # pylint: disable-next=global-statement
    global _delete_parent_lock_final
    parent = _delete_parent_directory(pathname)
    top_key = (top, getattr(top, 'ident', None))
    # Do not reuse a lock for a different spelling: both names may exist.
    if _delete_parent_lock_handle is not None and _delete_parent_lock_key == parent:
        logger.debug('Reusing parent lock handle for %s', parent)
        # The lock does not stop an empty parent becoming a junction.
        try:
            _check_delete_parent(_delete_parent_lock_handle, pathname)
            # A check under one walk anchor does not validate another.
            if _delete_parent_lock_top != top_key:
                _delete_parent_lock_final = _check_delete_parent_path(
                    _delete_parent_lock_handle, pathname, top)
                _delete_parent_lock_top = top_key
        except Exception:
            _close_delete_parent_lock()
            raise
        return
    _close_delete_parent_lock()
    flags = win32con.FILE_FLAG_BACKUP_SEMANTICS | getattr(
        win32con, 'FILE_FLAG_OPEN_REPARSE_POINT', 0x00200000)
    # Share modes do not apply to attribute-only opens, so also list it
    access = getattr(win32con, 'FILE_LIST_DIRECTORY', 0x1) | getattr(
        win32con, 'FILE_READ_ATTRIBUTES', 0x80)
    try:
        handle = win32file.CreateFile(
            parent,
            access,
            # No delete sharing, so it cannot be renamed, but its entries can
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
            None,
            win32con.OPEN_EXISTING,
            flags,
            None)
    except pywintypes.error as e:
        raise OSError(errno.EACCES,
                      "Access denied locking directory before delete()",
                      pathname) from e
    if handle == win32file.INVALID_HANDLE_VALUE:
        raise OSError(errno.EACCES,
                      "Access denied locking directory before delete()",
                      pathname)
    try:
        _check_delete_parent(handle, pathname)
        final = _check_delete_parent_path(handle, pathname, top)
    except Exception:
        win32file.CloseHandle(handle)
        raise
    logger.debug('Opened parent lock handle for %s', parent)
    _delete_parent_lock_handle = handle
    _delete_parent_lock_key = parent
    _delete_parent_lock_top = top_key
    _delete_parent_lock_final = final


def with_parent_lock(pathname, func, *args, top=None, **kwargs):
    """
    Run a function with a lock on the parent directory of pathname.

    This prevents race conditions where the parent directory is deleted
    while the function is running.

    If args/kwargs are provided, passes them to func.
    Otherwise, calls func() with no arguments. top is passed on to the
    lock, see _lock_delete_parent().
    """
    if not _delete_parent_lock_needed(pathname):
        return func(*args, **kwargs)
    logger.debug('with_parent_lock(%s): acquiring lock', pathname)
    _lock_delete_parent(pathname, top)
    logger.debug('lock acquired: calling clean function with parent lock on %s',
                 _delete_parent_lock_key)
    try:
        return func(*args, **kwargs)
    except Exception as e:
        _close_delete_parent_lock()
        raise e from e


if IS_WINDOWS:
    atexit.register(_close_delete_parent_lock)


def delete_locked_file(pathname):
    """Delete a file that is currently in use"""
    if not os.path.exists(pathname):
        return
    MOVEFILE_DELAY_UNTIL_REBOOT = 4
    if 0 == ctypes.windll.kernel32.MoveFileExW(pathname, None, MOVEFILE_DELAY_UNTIL_REBOOT):
        # WinError throws the right exception based on last error.
        try:
            raise ctypes.WinError()
        except PermissionError as e:
            # OSError has special handling in Worker.py
            # Use a special message for flagging files for later deletion
            raise OSError(
                errno.EACCES,
                "Access denied in delete_locked_file()", pathname) from e


def delete_registry_value(key, value_name, really_delete):
    """Delete named value under the registry key.
    Return boolean indicating whether reference found and
    successful.  If really_delete is False (meaning preview),
    just check whether the value exists."""
    (hive, sub_key) = split_registry_key(key)
    # Without KEY_WOW64_64KEY, WOW64 would send the x86 build's
    # HKLM\Software to WOW6432Node. Elsewhere the flag changes nothing.
    try:
        if really_delete:
            # pylint: disable-next=possibly-used-before-assignment
            hkey = winreg.OpenKey(
                hive, sub_key, 0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY)
            winreg.DeleteValue(hkey, value_name)
        else:
            hkey = winreg.OpenKey(
                hive, sub_key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
            winreg.QueryValueEx(hkey, value_name)
    except PermissionError as e:
        raise OSError(
            errno.EACCES,
            "Access denied in delete_registry_value()", key) from e
    # WindowsError is a real builtin; this file only runs on Windows.
    # pylint: disable-next=undefined-variable
    except WindowsError as e:
        if e.winerror == errno.ENOENT:
            # ENOENT = 'file not found' means value does not exist
            return False
        raise
    return True


def delete_registry_key(parent_key, really_delete, excludekeys=None):
    """Delete registry key including any values and sub-keys.
    Return boolean whether found and success.  If really
    delete is False (meaning preview), just check whether
    the key exists."""
    parent_key = str(parent_key)  # Unicode to byte string
    excludekeys = excludekeys or []

    # Check if this key is excluded
    for exclude_path in excludekeys:
        # Normalize paths for comparison (case-insensitive)
        normalized_parent = parent_key.upper()
        normalized_exclude = exclude_path.upper()
        # Check if the key matches the exclusion (exact match or is a child of exclusion)
        if normalized_parent == normalized_exclude or \
           normalized_parent.startswith(normalized_exclude + '\\'):
            logger.debug('Skipping excluded registry key: %s', parent_key)
            return False

    (hive, parent_sub_key) = split_registry_key(parent_key)
    try:
        hkey = winreg.OpenKey(
            hive, parent_sub_key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
    except PermissionError as e:
        raise OSError(
            errno.EACCES,
            "Access denied in delete_registry_key()", parent_key) from e
    # WindowsError is a real builtin; this file only runs on Windows.
    # pylint: disable-next=undefined-variable
    except WindowsError as e:
        if e.winerror == 2:
            # 2 = 'file not found' happens when key does not exist
            return False
        raise
    if not really_delete:
        return True
    keys_size = winreg.QueryInfoKey(hkey)[0]
    child_keys = [
        parent_key + '\\' + winreg.EnumKey(hkey, i) for i in range(keys_size)
    ]

    # Check if any child keys are excluded
    has_excluded_children = False
    for child_key in child_keys:
        child_deleted = delete_registry_key(child_key, True, excludekeys)
        if not child_deleted:
            has_excluded_children = True

    # If any child is excluded, preserve this parent key
    if has_excluded_children:
        logger.debug(
            'Preserving parent key with excluded children: %s', parent_key)
        return False

    try:
        winreg.DeleteKeyEx(hive, parent_sub_key, winreg.KEY_WOW64_64KEY)
    except PermissionError as e:
        raise OSError(
            errno.EACCES,
            "Access denied in delete_registry_key()", parent_key) from e
    return True


def delete_updates():
    """Returns commands for deleting Windows Updates files

    Reference:
    https://learn.microsoft.com/en-us/troubleshoot/windows-client/installing-updates-features-roles/additional-resources-for-windows-update

    Yields commands
    """
    # Import here to avoid a circular import.
    from bleachbit import Command
    if not shell.IsUserAnAdmin():
        logger.warning(
            # TRANSLATORS: Warning shown when cleaning Windows Updates without administrator access.
            _("Administrator privileges are required to clean Windows Updates"))
        return
    windir = os.path.expandvars('%windir%')
    dirs = glob.glob(os.path.join(windir, '$NtUninstallKB*'))
    for path_to_add in [r'%windir%\SoftwareDistribution.old',
                        r'%windir%\SoftwareDistribution.bak',
                        r'%windir%\ie7updates',
                        r'%windir%\ie8updates',
                        # see https://github.com/bleachbit/bleachbit/issues/1215 about catroot2
                        # r'%WindowsSystem%\catroot2',
                        r'%systemdrive%\windows.old',
                        r'%systemdrive%\$windows.~bt',
                        r'%systemdrive%\$windows.~ws']:
        dirs.extend(os.path.expandvars(p)
                    for p in expand_windows_system_vars(path_to_add))

    # First, delete objects that do not require services to be stopped.
    for path1 in dirs:
        for path2 in FileUtilities.children_in_directory(path1, True):
            yield Command.Delete(path2)
        if os.path.exists(path1):
            yield Command.Delete(path1)

    # Services whose stop command ran, so none in preview
    stopped_services = []

    # Closure to bind service/start into a zero-arg callback for Command.Function
    def make_run_service(service, start):
        def run_wu_service():
            if not start:
                # recorded first: the stop may be interrupted part way
                stopped_services.append(service)
            return run_net_service_command(service, start)
        return run_wu_service

    all_services = ('wuauserv', 'cryptsvc', 'bits', 'msiserver')
    restart_services = []
    try:
        for service in all_services:
            if is_service_running(service):
                restart_services.append(service)
        # Stopping a service also stops the ones that depend on it
        for service in list(restart_services):
            for dependent in get_running_dependent_services(service):
                if dependent not in restart_services:
                    restart_services.append(dependent)
    # pylint: disable-next=possibly-used-before-assignment
    except (RuntimeError, pywintypes.error) as e:
        # Leave the services alone, but let the other options run
        logger.warning('Not cleaning SoftwareDistribution: %s', e)
        return
    services_stopped = False
    sdist_dir = os.path.expandvars(r'%windir%\SoftwareDistribution')
    if not os.path.exists(sdist_dir):
        return

    try:
        for path2 in FileUtilities.children_in_directory(sdist_dir, True):
            # If we find any files, stop services.
            if not services_stopped:
                services_stopped = True
                for service in restart_services:
                    # TRANSLATORS: Message in log file when stopping a Windows service.
                    # The placeholder is the code name of the service.
                    label = _("stop Windows service %(service)s") % {
                        'service': service}
                    yield Command.Function(None, make_run_service(service, False), label)
            yield Command.Delete(path2)
        yield Command.Delete(sdist_dir)

        if not services_stopped:
            return

        for service in restart_services:
            # TRANSLATORS: Message in log file when starting a Windows service.
            # The placeholder is the code name of the service.
            label = _("start Windows service %(service)s") % {
                'service': service}
            yield Command.Function(None, make_run_service(service, True), label)
    except BaseException:
        # An abort closes this generator before the start commands run.
        # A stop takes the dependents down with it, and starting a running
        # service again is a no-op
        for service in restart_services if stopped_services else ():
            try:
                run_net_service_command(service, True)
            except RuntimeError as e:
                logger.error(e)
        raise


def is_service_running(service):
    """Return True if service is running."""
    assert isinstance(service, str)
    # Keep the service modules off the startup path: only cleaning needs them
    import win32serviceutil
    service_status_code = win32serviceutil.QueryServiceStatus(service)[1]
    logger.debug('Windows service %s has current state %d',
                 service, service_status_code)
    # Throw error if status is pending.
    if service_status_code not in (1, 4, 7):
        raise RuntimeError(
            f'Unexpected service status code: {service_status_code}')
    return service_status_code == 4  # running


def get_running_dependent_services(service):
    """Return the running services that depend on this one, in start order"""
    # Keep the service modules off the startup path: only cleaning needs them
    import win32service
    hscm = win32service.OpenSCManager(
        None, None, win32service.SC_MANAGER_CONNECT)
    try:
        hs = win32service.OpenService(
            hscm, service, win32service.SERVICE_ENUMERATE_DEPENDENTS)
        try:
            dependents = win32service.EnumDependentServices(
                hs, win32service.SERVICE_ACTIVE)
        finally:
            win32service.CloseServiceHandle(hs)
    finally:
        win32service.CloseServiceHandle(hscm)
    # EnumDependentServices lists them in stop order
    return [name for name, _display_name, _status in reversed(dependents)]


def run_net_service_command(service, start):
    """Start or stop a Windows service

    Args:
        service (str): Service name, e.g. 'wuauserv'.
        start (bool): True to start, False to stop.

    Behavior:
    - On success, return 0 because no space was freed.
    - Treat "already running" (start) and "not active/not started" (stop) like a success.
    - On other errors, raise RuntimeError.
    - If service has dependencies, this will stop them too.

    Reference:
    - https://github.com/bleachbit/bleachbit/issues/1932
    - https://github.com/bleachbit/bleachbit/issues/1854
    """
    assert isinstance(service, str)
    assert isinstance(start, bool)
    # Keep the service modules off the startup path: only cleaning needs them
    import win32service
    import win32serviceutil
    if start:
        action = win32serviceutil.StartService
        ignore_codes = (1056,)  # already running
        ignore_msgs = ('already',)
        verb = 'start'
        desired = win32service.SERVICE_RUNNING
        state_txt = 'RUNNING'
    else:
        action = win32serviceutil.StopServiceWithDeps
        ignore_codes = (
            1052,  # ERROR_INVALID_SERVICE_CONTROL: control not valid for this service
            1062,  # ERROR_SERVICE_NOT_ACTIVE: not active
        )
        ignore_msgs = ('not active', 'not been started', 'is not started',
                       'control is not valid')
        verb = 'stop'
        state_txt = 'STOPPED'
        desired = win32service.SERVICE_STOPPED

    try:
        action(service)
    except pywintypes.error as e:
        # Treat common benign states as success
        msg = str(e).lower()
        if getattr(e, 'winerror', None) in ignore_codes or any(s in msg for s in ignore_msgs):
            return 0
        raise RuntimeError(f'Failed to {verb} service {service}: {e}') from e

    try:
        win32serviceutil.WaitForServiceStatus(service, desired, 60)
    except Exception as wait_err:
        logger.info('WaitForServiceStatus(%s, %s, ...) had an issue: %s',
                    service, state_txt, wait_err)
    return 0


def detect_registry_key(parent_key):
    """Detect whether registry key exists"""
    try:
        parent_key = str(parent_key)  # Unicode to byte string
    except UnicodeEncodeError:
        return False
    (hive, parent_sub_key) = split_registry_key(parent_key)
    # A 32-bit app's HKLM\Software key is only in the 32-bit view
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            winreg.OpenKey(hive, parent_sub_key, 0, winreg.KEY_READ | view)
        # WindowsError is a real builtin; this file only runs on Windows.
        # pylint: disable-next=undefined-variable
        except WindowsError as e:
            if e.winerror == 2:
                # 2 = 'file not found' happens when key does not exist
                continue
            return False
        return True
    return False


def get_sid_token_48():
    """Return a 48-bit token for the current user"""
    # pylint: disable-next=possibly-used-before-assignment
    htoken = win32security.OpenProcessToken(
        # pylint: disable-next=possibly-used-before-assignment
        win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        token_user = win32security.GetTokenInformation(
            htoken, win32security.TokenUser)
        sid_obj = token_user[0]
        sid_str = win32security.ConvertSidToStringSid(sid_obj)
    finally:
        win32file.CloseHandle(htoken)
    digest = hashlib.blake2b(sid_str.encode('ascii'), digest_size=6).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


def uac_account_changed():
    """Compare the launcher and current accounts, or return None if unknown."""
    if not IS_WINDOWS:
        return None
    argv = sys.argv
    for i, arg in enumerate(argv):
        if arg == '--uac-sid-token' and i + 1 < len(argv):
            parent_token = argv[i + 1]
            try:
                return get_sid_token_48() != parent_token
            except Exception:
                return None
    return None


def is_ots_elevation():
    """Return True if the launcher token indicates UAC changed accounts."""
    return uac_account_changed() is True


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD),
                ('lpReserved', wintypes.LPWSTR),
                ('lpDesktop', wintypes.LPWSTR),
                ('lpTitle', wintypes.LPWSTR),
                ('dwX', wintypes.DWORD),
                ('dwY', wintypes.DWORD),
                ('dwXSize', wintypes.DWORD),
                ('dwYSize', wintypes.DWORD),
                ('dwXCountChars', wintypes.DWORD),
                ('dwYCountChars', wintypes.DWORD),
                ('dwFillAttribute', wintypes.DWORD),
                ('dwFlags', wintypes.DWORD),
                ('wShowWindow', wintypes.WORD),
                ('cbReserved2', wintypes.WORD),
                ('lpReserved2', ctypes.c_void_p),
                ('hStdInput', wintypes.HANDLE),
                ('hStdOutput', wintypes.HANDLE),
                ('hStdError', wintypes.HANDLE),
                ('lpAttributeList', ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [('hProcess', wintypes.HANDLE),
                ('hThread', wintypes.HANDLE),
                ('dwProcessId', wintypes.DWORD),
                ('dwThreadId', wintypes.DWORD)]


def _start_as_shell_child(application, command_line, flags=0, cwd=None):
    """Start a program as a child of the desktop shell and return its PID

    A child gets the token of its parent, so an elevated BleachBit starts
    the program unelevated this way. Raises OSError, also without a shell.
    """
    kernel32 = _kernel32
    user32 = _user32
    user32.GetShellWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t)]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION)]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    shell_pid = wintypes.DWORD()
    hwnd = user32.GetShellWindow()
    if not hwnd or not user32.GetWindowThreadProcessId(
            hwnd, ctypes.byref(shell_pid)):
        raise OSError(errno.ESRCH, 'no desktop shell to start a program')
    # PROCESS_CREATE_PROCESS
    parent = kernel32.OpenProcess(0x0080, False, shell_pid.value)
    if not parent:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(
            None, 1, 0, ctypes.byref(size))
        attributes = ctypes.create_string_buffer(size.value)
        if not kernel32.InitializeProcThreadAttributeList(
                attributes, 1, 0, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            parent_handle = wintypes.HANDLE(parent)
            # PROC_THREAD_ATTRIBUTE_PARENT_PROCESS
            if not kernel32.UpdateProcThreadAttribute(
                    attributes, 0, 0x00020000, ctypes.byref(parent_handle),
                    ctypes.sizeof(parent_handle), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
            startup = _STARTUPINFOEXW()
            startup.cb = ctypes.sizeof(startup)
            startup.lpAttributeList = ctypes.addressof(attributes)
            process = _PROCESS_INFORMATION()
            # EXTENDED_STARTUPINFO_PRESENT, and no handle is inherited
            if not kernel32.CreateProcessW(
                    application, ctypes.create_unicode_buffer(command_line),
                    None, None, False, 0x00080000 | flags, None, cwd,
                    ctypes.byref(startup), ctypes.byref(process)):
                raise ctypes.WinError(ctypes.get_last_error())
            kernel32.CloseHandle(process.hThread)
            kernel32.CloseHandle(process.hProcess)
            return process.dwProcessId
        finally:
            kernel32.DeleteProcThreadAttributeList(attributes)
    finally:
        kernel32.CloseHandle(parent)


def open_unelevated(target):
    """Open a URL or a file with its default program, never elevated

    Opened from an elevated BleachBit, the web browser would run elevated
    too. Raises OSError when the target cannot be opened this way.
    """
    if not shell.IsUserAnAdmin():
        os.startfile(target)
        return
    system32 = win32api.GetSystemDirectory()
    rundll32 = os.path.join(system32, 'rundll32.exe')
    url_dll = os.path.join(system32, 'url.dll')
    # The handler takes the rest of the command line as it is, unquoted
    _start_as_shell_child(
        rundll32, f'"{rundll32}" "{url_dll}",FileProtocolHandler {target}',
        cwd=system32)


def elevate_privileges(uac):
    """On Windows Vista and later, try to get administrator
    privileges.  If successful, return True (so original process
    can exit).  If failed or not applicable, return False."""

    if shell.IsUserAnAdmin():
        logger.debug('already an admin (UAC not required)')
        htoken = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32security.TOKEN_ADJUST_PRIVILEGES | win32security.TOKEN_QUERY)
        newPrivileges = [
            (win32security.LookupPrivilegeValue(None, "SeBackupPrivilege"),
             win32security.SE_PRIVILEGE_ENABLED),
            (win32security.LookupPrivilegeValue(None, "SeRestorePrivilege"),
             win32security.SE_PRIVILEGE_ENABLED),
        ]
        win32security.AdjustTokenPrivileges(htoken, 0, newPrivileges)
        win32file.CloseHandle(htoken)
        return False
    if not uac:
        return False

    if hasattr(sys, 'frozen'):
        # running frozen in py2exe
        exe = sys.executable
        parameters = ['--gui', '--no-uac']
    else:
        pyfile = os.path.join(bleachbit.bleachbit_exe_path, 'bleachbit.py')
        # If the Python file is on a network drive, do not offer the UAC because
        # the administrator may not have privileges and user will not be
        # prompted.
        if pyfile and path_on_network(pyfile):
            logger.debug(
                "debug: skipping UAC because '%s' is on network", pyfile)
            return False
        parameters = [pyfile, '--gui', '--no-uac']
        exe = sys.executable

    try:
        token = get_sid_token_48()
        parameters = parameters + ['--uac-sid-token', token]
    except Exception as e:
        logger.error('could not compute SID token: %s', e)

    parameters = _add_command_line_parameters(parameters)

    logger.debug('elevate_privileges() exe=%s, parameters=%s', exe, parameters)

    rc = None
    try:
        rc = shell.ShellExecuteEx(lpVerb='runas',
                                  lpFile=exe,
                                  lpParameters=parameters,
                                  nShow=win32con.SW_SHOW)
    except pywintypes.error as e:
        if 1223 == e.winerror:
            logger.debug('user denied the UAC dialog')
        else:
            # e.g., a policy that denies elevation, or Appinfo disabled
            logger.warning('failed to elevate privileges: %s', e)
        return False

    logger.debug('ShellExecuteEx=%s', rc)

    if isinstance(rc, dict):
        return True

    return False


def _add_command_line_parameters(parameters):
    """Add any command line parameters such as --debug-log."""
    import subprocess
    # parameters already has --gui, so drop it from argv to avoid a duplicate
    args = [arg for arg in sys.argv[1:] if arg != '--gui']
    return subprocess.list2cmdline(parameters + args)


def _current_user_sid():
    """Return the PySID of the user running this process."""
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(
            token, win32security.TokenUser)[0]
    finally:
        win32api.CloseHandle(token)


def _process_folder(process):
    """Return the normalized folder of the exe a process runs, or None

    It identifies an instance: bleachbit.exe and bleachbit_console.exe use
    the same settings file, so only one of them may have a window.
    """
    query = _kernel32.QueryFullProcessImageNameW
    query.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                      wintypes.PDWORD]
    query.restype = wintypes.BOOL
    size = wintypes.DWORD(32768)
    buf = ctypes.create_unicode_buffer(size.value)
    if not query(int(process), 0, buf, ctypes.byref(size)):
        return None
    return os.path.normcase(os.path.dirname(buf.value))


def _integrity_level(token):
    """Return the integrity level of a token, such as 0x2000 for Medium"""
    label = win32security.GetTokenInformation(
        token, win32security.TokenIntegrityLevel)[0]
    return label.GetSubAuthority(label.GetSubAuthorityCount() - 1)


def _instance_level():
    """Return the integrity level of the instances to hand over to

    It is the level of this process, but an administrator never goes below
    High.
    """
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        level = _integrity_level(token)
    finally:
        win32api.CloseHandle(token)
    if shell.IsUserAnAdmin():
        return max(level, _SECURITY_MANDATORY_HIGH_RID)
    return level


def _is_same_instance(pid, folder, user_sid, level):
    """Return whether process pid runs from folder at this level as user_sid"""
    try:
        process = win32api.OpenProcess(
            win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            if _process_folder(process) != folder:
                return False
            token = win32security.OpenProcessToken(
                process, win32security.TOKEN_QUERY)
        finally:
            win32api.CloseHandle(process)
        try:
            return _integrity_level(token) == level and \
                win32security.GetTokenInformation(
                    token, win32security.TokenUser)[0] == user_sid
        finally:
            win32api.CloseHandle(token)
    except pywintypes.error:
        return False


def _window_prop_api():
    """Return the user32 handle with the prototypes of window properties"""
    user32 = _user32
    user32.SetPropW.argtypes = [
        wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]
    user32.SetPropW.restype = wintypes.BOOL
    user32.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.GetPropW.restype = wintypes.HANDLE
    user32.RemovePropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.RemovePropW.restype = wintypes.HANDLE
    return user32


def _checkout_suffix():
    """Distinguish source checkouts that share the same Python executable."""
    if getattr(sys, 'frozen', False):
        return ''
    path = os.path.normcase(os.path.realpath(bleachbit.bleachbit_package_path))
    return '-' + hashlib.sha256(path.encode('utf-16-le', 'surrogatepass')).hexdigest()


# Discovery also runs without a mutex, so both names need the same suffix.
_CHECKOUT_SUFFIX = _checkout_suffix() if IS_WINDOWS else ''
INSTANCE_PROP = 'BleachBit.Instance' + _CHECKOUT_SUFFIX


def mark_instance_window(window):
    """Let later launches hand over to this GTK window

    SetProp needs the same or a higher integrity level, so code of a lower
    one cannot mark it.
    """
    hwnd = _get_window_handle(window)
    if not hwnd:
        return
    user32 = _window_prop_api()
    if user32.SetPropW(hwnd, INSTANCE_PROP, 1):
        # It must go before the window is destroyed
        window.connect('unrealize',
                       lambda _window: user32.RemovePropW(hwnd, INSTANCE_PROP))


def find_instance_window():
    """Return a marked window of this BleachBit running as this user

    A process of a lower integrity level can run the same exe and create the
    same kind of window, so only one of the same level counts. That also
    keeps elevated and unelevated instances apart. Return None if none runs.
    """
    folder = _process_folder(win32api.GetCurrentProcess())
    if not folder:
        return None
    hwnds = []
    try:
        user_sid = _current_user_sid()
        level = _instance_level()
        win32gui.EnumWindows(lambda hwnd, _extra: hwnds.append(hwnd), None)
    except pywintypes.error:
        logger.debug('Cannot list the windows', exc_info=True)
        return None
    user32 = _window_prop_api()
    checked = {os.getpid(): False}
    for hwnd in hwnds:
        try:
            if win32gui.GetClassName(hwnd) != GDK_TOPLEVEL_CLASS or \
                    not win32gui.IsWindowVisible(hwnd) or \
                    not user32.GetPropW(hwnd, INSTANCE_PROP):
                continue
            # pylint: disable-next=possibly-used-before-assignment
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        except pywintypes.error:
            # closed since EnumWindows
            continue
        if pid not in checked:
            checked[pid] = _is_same_instance(
                pid, folder, user_sid, level)
        if checked[pid]:
            return hwnd
    return None


def activate_window(hwnd):
    """Restore a window of another process if minimized and focus it

    Return whether the window still exists.
    """
    if win32gui.IsIconic(hwnd):
        # Async, so a hung instance cannot hang this one
        show_window_async = _user32.ShowWindowAsync
        show_window_async.argtypes = [wintypes.HWND, ctypes.c_int]
        show_window_async.restype = wintypes.BOOL
        show_window_async(hwnd, win32con.SW_RESTORE)
    set_foreground = _user32.SetForegroundWindow
    set_foreground.argtypes = [wintypes.HWND]
    set_foreground.restype = wintypes.BOOL
    if not set_foreground(hwnd):
        # Windows flashes its taskbar button instead
        logger.debug('SetForegroundWindow(%s) was refused', hwnd)
    return bool(win32gui.IsWindow(hwnd))


# An unelevated token holds Administrators as deny-only, so it cannot open
# a mutex for them, nor create one that they own
_ADMINISTRATORS_SID = 'S-1-5-32-544'
# Owner and integrity level. Lower levels of the same user cannot open a
# mutex with this label, nor create one. Explicit owner: by policy it can be
# the user in an elevated process.
_INSTANCE_SDDL = 'O:{0}D:P(A;;GA;;;{0})S:(ML;;NWNRNX;;;S-1-16-{1})'
INSTANCE_WAIT_SECONDS = 30
_ERROR_ALREADY_EXISTS = 183
_WAIT_TIMEOUT = 0x102
# Mutex handle, open for the life of the process
_instance_claim = None
_instance_owned = False


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [('nLength', wintypes.DWORD),
                ('lpSecurityDescriptor', ctypes.c_void_p),
                ('bInheritHandle', wintypes.BOOL)]


def _instance_api():
    """Return the kernel32 handle with the prototypes of the instance claim"""
    kernel32 = _kernel32
    kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    return kernel32


def _instance_mutex_name(folder, level):
    """Return the name of the mutex for folder, this user and this level

    Local names are per session.
    """
    user_sid = win32security.ConvertSidToStringSid(_current_user_sid())
    digest = hashlib.sha256(f'{user_sid}|{level}|{folder}'.encode(
        'utf-16-le', 'surrogatepass')).hexdigest()
    return f'Local\\BleachBit-{digest}{_CHECKOUT_SUFFIX}'


def _object_name(handle):
    """Return the full name of a handle's kernel object, or an empty string"""
    buf = ctypes.create_string_buffer(2048)
    query = _ntdll.NtQueryObject
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                      wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
    query.restype = wintypes.LONG
    # 1 is ObjectNameInformation
    if query(handle, 1, buf, len(buf), None):
        return ''
    return _UNICODE_STRING.from_buffer(buf).Buffer or ''


def _local_object_name(leaf):
    """Return the full name of leaf in the Local namespace, or None"""
    # Nobody can link a random name elsewhere in advance
    probe = _instance_api().CreateMutexW(
        None, False, f'Local\\BleachBit-{os.urandom(16).hex()}')
    if not probe:
        return None
    try:
        directory = ntpath.dirname(_object_name(probe))
    finally:
        win32api.CloseHandle(probe)
    return ntpath.join(directory, leaf) if directory else None


def _is_own_claim(mutex, name, owner, level):
    """Return whether mutex has the name, owner and label of a claim"""
    descriptor = win32security.GetKernelObjectSecurity(
        mutex, win32security.OWNER_SECURITY_INFORMATION |
        win32security.LABEL_SECURITY_INFORMATION)
    sid_to_string = win32security.ConvertSidToStringSid
    label = descriptor.GetSecurityDescriptorSacl()
    return sid_to_string(descriptor.GetSecurityDescriptorOwner()) == owner \
        and label is not None and label.GetAceCount() == 1 \
        and sid_to_string(label.GetAce(0)[2]) == f'S-1-16-{level}' \
        and _object_name(mutex) == _local_object_name(ntpath.basename(name))


def _claim_instance(folder):
    """Create or open the claim on folder for this user, session and level

    Return (mutex, owned), or None without a claim. The creator owns it.
    Code of a lower level can take the name first, but not with this owner
    and label. It can also link the name to a mutex of another program, so
    check which object was opened.
    """
    kernel32 = _instance_api()
    level = _instance_level()
    owner = _ADMINISTRATORS_SID if shell.IsUserAnAdmin() else \
        win32security.ConvertSidToStringSid(_current_user_sid())
    descriptor = ctypes.create_string_buffer(bytes(
        win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            _INSTANCE_SDDL.format(owner, level),
            win32security.SDDL_REVISION_1)))
    attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes),
                                     ctypes.addressof(descriptor), False)
    name = _instance_mutex_name(folder, level)
    ctypes.set_last_error(0)
    mutex = kernel32.CreateMutexW(ctypes.byref(attributes), True, name)
    owned = ctypes.get_last_error() != _ERROR_ALREADY_EXISTS
    if not mutex:
        return None
    trusted = False
    try:
        trusted = _is_own_claim(mutex, name, owner, level)
    finally:
        if not trusted:
            win32api.CloseHandle(mutex)
    return (mutex, owned) if trusted else None


class _StopWaiting(Exception):
    """The user does not want to wait for the running instance"""


def _ask_to_keep_waiting():
    """Ask whether to wait longer for an instance that shows no window"""
    # TRANSLATORS: Shown when BleachBit is started again while the first one
    # is still starting. The buttons below it are Retry and Cancel.
    msg = _("BleachBit is already running, but its window has not opened yet. "
            "Try again in a moment. If the window never opens, end "
            "BleachBit in Task Manager first.")
    return win32gui.MessageBox(
        0, msg, bleachbit.APP_NAME,
        win32con.MB_RETRYCANCEL | win32con.MB_ICONWARNING |
        win32con.MB_SETFOREGROUND) == win32con.IDRETRY


def _wait_for_instance_window(mutex):
    """Wait for the window of the instance holding the claim

    Return None if there is none once the claim is ours. Never start next to
    the holder: both would save the settings, and the last one would win.
    """
    global _instance_owned  # pylint: disable=global-statement
    kernel32 = _instance_api()
    deadline = time.monotonic() + INSTANCE_WAIT_SECONDS
    while True:
        hwnd = find_instance_window()
        if hwnd:
            return hwnd
        if time.monotonic() >= deadline:
            if not _ask_to_keep_waiting():
                raise _StopWaiting
            deadline = time.monotonic() + INSTANCE_WAIT_SECONDS
        # Ours after the holder exits, even abandoned
        result = kernel32.WaitForSingleObject(mutex, 100)
        if result != _WAIT_TIMEOUT:
            _instance_owned = result in (0, 0x80)
            # It can show up right before its holder exits
            return find_instance_window()


def claim_or_find_instance():
    """Return the window of the running instance, or None to start

    The first instance to claim this folder for this user starts, the others
    wait for its window. Without a claim only a window found now counts.
    """
    global _instance_claim, _instance_owned  # pylint: disable=global-statement
    if _instance_claim is None:
        folder = _process_folder(win32api.GetCurrentProcess())
        try:
            claim = _claim_instance(folder) if folder else None
        except pywintypes.error:
            claim = None
            logger.debug('Cannot claim the instance', exc_info=True)
        if claim:
            _instance_claim, _instance_owned = claim
            if not _instance_owned:
                return _wait_for_instance_window(_instance_claim)
    # Also after a new claim: an instance can run without one
    return find_instance_window()


def hand_over_to_instance():
    """Return whether another instance runs, so this one must exit

    Focus its window, unless the user stopped waiting for it.
    """
    try:
        hwnd = claim_or_find_instance()
        while hwnd:
            if activate_window(hwnd):
                return True
            # It closed after it was found. Starting without the claim would
            # let a later launch take it over too, so a waiter waits on.
            if _instance_claim and not _instance_owned:
                hwnd = _wait_for_instance_window(_instance_claim)
            else:
                hwnd = find_instance_window()
    except _StopWaiting:
        return True
    return False


def unmark_instance_window(window):
    """Stop later launches from handing over to this GTK window

    Return whether it was marked.
    """
    hwnd = _get_window_handle(window)
    return bool(hwnd and _window_prop_api().RemovePropW(hwnd, INSTANCE_PROP))


def _is_path_acl_broken(path, user_sid):
    """Return True if an OWNER RIGHTS ACE on path locks out user_sid, or
    its ACL cannot be read."""
    try:
        sd = win32security.GetFileSecurity(
            path, win32security.DACL_SECURITY_INFORMATION |
            win32security.OWNER_SECURITY_INFORMATION)
    except pywintypes.error as exc:
        if getattr(exc, 'winerror', None) == 5:  # ERROR_ACCESS_DENIED
            return True
        raise
    if sd.GetSecurityDescriptorOwner() == user_sid:
        return False
    dacl = sd.GetSecurityDescriptorDacl()
    if dacl is None:
        return False
    owner_rights_sid = win32security.ConvertStringSidToSid('S-1-3-4')
    return any(dacl.GetAce(i)[2] == owner_rights_sid
               for i in range(dacl.GetAceCount()))


def _is_single_link_file(path):
    """Return True if path is not a hard link."""
    try:
        return os.lstat(path).st_nlink == 1
    except OSError:
        return False


def _appdata_acl_targets(options_dir):
    """Yield options_dir, the files directly in it, and the cleaners subtree.

    For inspection only. Repair opens and verifies targets by handle.
    """
    yield options_dir
    try:
        entries = list(os.scandir(options_dir))
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink():
            continue
        if entry.is_file(follow_symlinks=False) and _is_single_link_file(entry.path):
            yield entry.path
    cleaners_dir = os.path.join(options_dir, 'cleaners')
    if os.path.isdir(cleaners_dir) and not os.path.islink(cleaners_dir):
        yield cleaners_dir
        # os.walk() descends into junctions; children_in_directory() does not
        targets = [target for target in FileUtilities.children_in_directory(
            cleaners_dir, True) if not os.path.islink(target)]
        # Parents first, so each child inherits from an already reset parent
        targets.sort(key=lambda target: target.count(os.sep))
        for target in targets:
            if os.path.isdir(target) or _is_single_link_file(target):
                yield target


def has_broken_appdata_acl(options_dir=None, user_sid=None):
    """Return True if options_dir (or a child) locks out user_sid.

    Before commit c3007aa0e818e905abb3dcb3035cb3dd40b715d1, General.makedirs()
    called os.mkdir(path, 0o700), which on Windows sets a protected DACL with
    an OWNER RIGHTS ACE. If an elevated process created the directory, its
    owner is Administrators, and non-elevated processes are locked out
    (issue #2401). A 0o700 directory owned by the user works, so it is not
    flagged.

    user_sid defaults to the user running this process.
    """
    if not IS_WINDOWS:
        return False
    if options_dir is None:
        if bleachbit.portable_mode:
            return False
        options_dir = bleachbit.options_dir
    if not options_dir or not os.path.exists(options_dir) or os.path.islink(options_dir):
        return False
    if user_sid is None:
        user_sid = _current_user_sid()
    for target in _appdata_acl_targets(options_dir):
        if _is_path_acl_broken(target, user_sid):
            return True
    return False


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [('Length', wintypes.USHORT),
                ('MaximumLength', wintypes.USHORT),
                ('Buffer', wintypes.LPWSTR)]


class _OBJECT_ATTRIBUTES(ctypes.Structure):
    _fields_ = [('Length', wintypes.ULONG),
                ('RootDirectory', wintypes.HANDLE),
                ('ObjectName', ctypes.POINTER(_UNICODE_STRING)),
                ('Attributes', wintypes.ULONG),
                ('SecurityDescriptor', wintypes.LPVOID),
                ('SecurityQualityOfService', wintypes.LPVOID)]


class _IO_STATUS_BLOCK(ctypes.Structure):
    _fields_ = [('StatusOrPointer', wintypes.LPVOID),
                ('Information', ctypes.c_size_t)]


@functools.lru_cache(maxsize=None)
def _acl_ntdll_api():
    """Load the native API for opening paths relative to directory handles."""
    ntdll = ctypes.WinDLL(
        'ntdll', winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    ntdll.NtOpenFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
        ctypes.POINTER(_OBJECT_ATTRIBUTES), ctypes.POINTER(_IO_STATUS_BLOCK),
        wintypes.ULONG, wintypes.ULONG]
    ntdll.NtOpenFile.restype = wintypes.LONG
    ntdll.RtlNtStatusToDosError.argtypes = [wintypes.LONG]
    ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG
    return ntdll


def _appdata_acl_nt_path(path):
    """Resolve the drive once, without accepting network or SUBST drives."""
    drive, tail = os.path.splitdrive(os.path.abspath(
        FileUtilities.extended_path_undo(os.fsdecode(path))))
    if re.fullmatch(r'[A-Za-z]:', drive) and tail.startswith('\\') \
            and ':' not in tail and '\0' not in tail:
        device = win32file.QueryDosDevice(drive).split('\0', 1)[0]
        if re.fullmatch(r'\\Device\\HarddiskVolume[0-9]+', device, re.IGNORECASE):
            return device + tail
    # A remote server can resolve a reparse point without reporting it.
    raise OSError(
        errno.EACCES, 'ACL repair requires a direct local volume', path)


def _open_appdata_acl_target(name, parent, *, is_dir):
    """Open an ACL target, or return None if it is missing or redirects."""
    buffer = ctypes.create_unicode_buffer(name)
    size = ctypes.sizeof(buffer)
    if size > 0xffff:
        raise OSError(errno.ENAMETOOLONG, 'ACL target name is too long', name)
    nt_name = _UNICODE_STRING(size - ctypes.sizeof(wintypes.WCHAR), size,
                              ctypes.cast(buffer, wintypes.LPWSTR))
    # OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE: check every component of the open.
    attrs = _OBJECT_ATTRIBUTES(ctypes.sizeof(_OBJECT_ATTRIBUTES), parent,
                               ctypes.pointer(nt_name), 0x40 | 0x1000, None, None)
    handle = wintypes.HANDLE()
    ntdll = _acl_ntdll_api()
    # Directories need MAXIMUM_ALLOWED to stop SetSecurityInfo from propagating
    # to unverified children. For files, omit DELETE so we can coexist with
    # ordinary readers and writers. FILE_READ_DATA keeps the no-delete share
    # restriction in effect; metadata-only access would not enforce it.
    if is_dir:
        access = win32con.MAXIMUM_ALLOWED
    else:
        access = (win32con.READ_CONTROL | win32con.WRITE_DAC |
                  # pylint: disable-next=possibly-used-before-assignment
                  ntsecuritycon.FILE_READ_DATA | ntsecuritycon.FILE_READ_ATTRIBUTES)
    status = ntdll.NtOpenFile(
        ctypes.byref(handle), access | win32con.SYNCHRONIZE,
        ctypes.byref(attrs), ctypes.byref(_IO_STATUS_BLOCK()),
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
        0x20)  # FILE_SYNCHRONOUS_IO_NONALERT
    if status < 0:
        code = ntdll.RtlNtStatusToDosError(status)
        # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND, ERROR_REPARSE_POINT_ENCOUNTERED
        if code in (2, 3, 4395):
            return None
        raise OSError(0, ctypes.FormatError(code).strip(), name, code)
    return handle.value


def _appdata_acl_entries(handle, root):
    """Enumerate candidates by handle, keeping the top-level scope narrow."""
    while True:
        entries = win32file.GetFileInformationByHandleEx(
            handle, win32file.FileIdBothDirectoryInfo)
        if not entries:
            return
        for entry in entries:
            name = entry['FileName']
            attrs = entry['FileAttributes']
            if name in ('.', '..') or any(c in name for c in '\\/:\0') \
                    or attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if (root and attrs & FILE_ATTRIBUTE_DIRECTORY
                    and name.lower() != 'cleaners'):
                continue
            yield entry


def fix_appdata_acl(options_dir=None):
    """Restore ACL inheritance on the options directory, files, and cleaners."""
    if not IS_WINDOWS:
        return
    if options_dir is None:
        if bleachbit.portable_mode:
            return
        options_dir = bleachbit.options_dir
    if not options_dir:
        return
    nt_path = _appdata_acl_nt_path(options_dir)
    empty_dacl = win32security.ACL()
    flags = (win32security.DACL_SECURITY_INFORMATION |
             win32security.UNPROTECTED_DACL_SECURITY_INFORMATION)
    failed = []

    def repair(path, name, parent=None, entry=None):
        """Verify and repair this object, then visit its children by handle."""
        expected_dir = entry is None or bool(
            entry['FileAttributes'] & FILE_ATTRIBUTE_DIRECTORY)
        try:
            handle = _open_appdata_acl_target(
                name, parent, is_dir=expected_dir)
        except OSError:
            failed.append(path)
            logger.exception('Error opening ACL target %s', path)
            return
        if handle is None:
            return
        try:
            info = win32file.GetFileInformationByHandle(handle)
            attrs = info[0]
            links, index_high, index_low = info[-3:]
            is_dir = bool(attrs & FILE_ATTRIBUTE_DIRECTORY)
            if is_dir != expected_dir:
                return
            if attrs & FILE_ATTRIBUTE_REPARSE_POINT or (not is_dir and links != 1):
                return
            if entry is not None:
                file_id = index_high << 32 | index_low
                if file_id != ctypes.c_uint64(entry['FileId']).value:
                    # The directory entry was replaced after enumeration.
                    return

            try:
                win32security.SetSecurityInfo(
                    handle, win32security.SE_FILE_OBJECT, flags,
                    None, None, empty_dacl, None)
            except (OSError, pywintypes.error):
                failed.append(path)
                logger.exception('Error resetting ACL on %s', path)
            if is_dir:
                for child in _appdata_acl_entries(handle, root=entry is None):
                    child_name = child['FileName']
                    repair(os.path.join(path, child_name),
                           child_name, handle, child)
        except (OSError, pywintypes.error):
            failed.append(path)
            logger.exception('Error inspecting ACL target %s', path)
        finally:
            win32file.CloseHandle(handle)

    repair(os.fsdecode(options_dir), nt_path)
    if failed:
        raise OSError(
            f'Failed to reset ACL on {len(failed)} path(s), '
            f'first: {failed[0]}')


def empty_recycle_bin(path, really_delete):
    """Empty the recycle bin or preview its size.

    If the recycle bin is empty, it is not emptied again to avoid an error.

    Keyword arguments:
    path          -- A drive, folder or None.  None refers to all recycle bins.
    really_delete -- If True, then delete.  If False, then just preview.

    Returns:
    The number of bytes that were freed or would be freed.
    """
    (recycle_bin_size, num_files) = shell.SHQueryRecycleBin(path)
    if really_delete and num_files > 0:
        # Trying to delete an empty Recycle Bin on Vista/7 causes a
        # 'catastrophic failure'
        # pylint: disable-next=possibly-used-before-assignment
        flags = shellcon.SHERB_NOSOUND | shellcon.SHERB_NOCONFIRMATION | shellcon.SHERB_NOPROGRESSUI
        try:
            shell.SHEmptyRecycleBin(None, path, flags)
        except Exception:
            logger.exception(
                'error in SHEmptyRecycleBin(): recycle_bin_size=%s, num_files=%r, path=%r',
                FileUtilities.bytes_to_human(recycle_bin_size), num_files, path)
            raise
    return recycle_bin_size


def flush_dns():
    """Flush the DNS resolver cache

    Returns 0 on success.
    Raises RuntimeError on failure.
    """
    paths = get_windows_system_paths()
    if not paths:
        raise RuntimeError(
            'Cannot locate the Windows system directory to flush DNS')
    ipconfig = os.path.join(paths[0], 'ipconfig.exe')
    args = [ipconfig, '/flushdns']
    (rc, stdout, stderr) = General.run_external(args)
    if 0 != rc:
        raise RuntimeError(
            f'Command: {args}\nReturn code: {rc}\nStdout: {stdout}\nStderr: {stderr}')
    return 0


def clear_clipboard():
    """Clear the clipboard"""
    _open_clipboard()
    try:
        # pylint: disable-next=possibly-used-before-assignment
        win32clipboard.EmptyClipboard()
    except Exception:
        logger.exception('error clearing clipboard')
    finally:
        win32clipboard.CloseClipboard()


def get_clipboard_paths():
    """Return a tuple of Unicode pathnames from the clipboard"""
    _open_clipboard()
    try:
        path_list = win32clipboard.GetClipboardData(win32clipboard.CF_HDROP)
    except TypeError:
        # the clipboard holds something that is not a file drop
        path_list = ()
    finally:
        win32clipboard.CloseClipboard()
    return path_list


def _open_clipboard(timeout=1.0):
    """Open the clipboard with retry logic"""
    deadline = time.time() + timeout
    while True:
        try:
            return win32clipboard.OpenClipboard()
        except pywintypes.error as e:
            winerror = getattr(e, 'winerror', e.args[0] if e.args else None)
            if winerror != 5 or time.time() >= deadline:
                raise
            time.sleep(0.05)


def get_fixed_drives():
    """Yield each fixed drive"""
    for drive in win32api.GetLogicalDriveStrings().split('\x00'):
        if win32file.GetDriveType(drive) == win32file.DRIVE_FIXED:
            # Microsoft Office 2010 Starter creates a virtual drive that
            # looks much like a fixed disk but isdir() returns false
            # and free_space() returns access denied.
            # https://bugs.launchpad.net/bleachbit/+bug/1474848
            if os.path.isdir(drive):
                yield drive


def get_known_folder_path(folder_name):
    """Return the path of a folder by its Folder ID

    Requires Windows Vista, Server 2008, or later

    Based on the code Michael Kropat (mkropat) from
    <https://gist.github.com/mkropat/7550097>
    licensed  under the GNU GPL"""

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", wintypes.BYTE * 8)
        ]

        def __init__(self, uuid_):
            ctypes.Structure.__init__(self)
            self.Data1, self.Data2, self.Data3, self.Data4[
                0], self.Data4[1], rest = uuid_.fields
            for i in range(2, 8):
                self.Data4[i] = rest >> (8 - i - 1) * 8 & 0xff

    class FOLDERID:
        LocalAppDataLow = UUID(
            '{A520A1A4-1780-4FF6-BD18-167343C5AF16}')
        Fonts = UUID('{FD228CB7-AE11-4AE3-864C-16F3910AB8FE}')

    class UserHandle:
        current = wintypes.HANDLE(0)

    _CoTaskMemFree = ctypes.WinDLL('ole32').CoTaskMemFree
    _CoTaskMemFree.restype = None
    _CoTaskMemFree.argtypes = [ctypes.c_void_p]

    try:
        _SHGetKnownFolderPath = ctypes.WinDLL('shell32').SHGetKnownFolderPath
    except AttributeError:
        # Not supported on Windows XP
        return None
    _SHGetKnownFolderPath.argtypes = [
        ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(
            ctypes.c_wchar_p)
    ]

    class PathNotFoundException(Exception):
        pass

    folderid = getattr(FOLDERID, folder_name)
    fid = GUID(folderid)
    pPath = ctypes.c_wchar_p()
    S_OK = 0
    if _SHGetKnownFolderPath(ctypes.byref(fid), 0, UserHandle.current, ctypes.byref(pPath)) != S_OK:
        raise PathNotFoundException(folder_name)
    path = pPath.value
    _CoTaskMemFree(pPath)
    return path


def get_recycle_bin_metadata(path):
    """Return the metadata sibling of a top-level recycled payload, if any."""
    path = FileUtilities.extended_path_undo(os.path.normpath(path))
    drive, tail = os.path.splitdrive(path)
    parts = tail.split(os.sep)
    if not drive or len(parts) != 4:
        return None
    if (parts[0] == ''
            and parts[1].lower() == '$recycle.bin'
            and parts[2][:2].lower() == 's-'
            and parts[3][:2].lower() == '$r'):
        return os.path.join(os.path.dirname(path), '$I' + parts[3][2:])
    return None


def get_recycle_bin_orphaned_metadata():
    """Yield (metadata, payload) for this user's old orphaned bin records."""
    sid = win32security.ConvertSidToStringSid(_current_user_sid())
    for drive in get_fixed_drives():
        bin_dir = os.path.join(drive, '$Recycle.Bin')
        user_dir = os.path.join(bin_dir, sid)
        if (not FileUtilities.is_normal_directory(bin_dir)
                or not FileUtilities.is_normal_directory(user_dir)):
            continue
        try:
            with os.scandir(FileUtilities.extended_path(user_dir)) as entries:
                for entry in entries:
                    if (entry.name[:2].lower() != '$i'
                            or not entry.is_file(follow_symlinks=False)):
                        continue
                    payload = os.path.join(user_dir, '$R' + entry.name[2:])
                    try:
                        os.lstat(FileUtilities.extended_path(payload))
                    except FileNotFoundError:
                        yield os.path.join(user_dir, entry.name), payload
        except OSError:
            logger.debug('Cannot inspect recycle-bin metadata in %s',
                         user_dir, exc_info=True)


def get_recycle_bin():
    """Yield a list of files in the recycle bin"""
    pidl = shell.SHGetSpecialFolderLocation(0, shellcon.CSIDL_BITBUCKET)
    desktop = shell.SHGetDesktopFolder()
    h = desktop.BindToObject(pidl, None, shell.IID_IShellFolder)
    for item in h:
        path = h.GetDisplayNameOf(item, shellcon.SHGDN_FORPARSING)
        if FileUtilities.is_normal_directory(path):
            # Return the contents of a normal directory, but do
            # not recurse Windows symlinks in the Recycle Bin.
            yield from FileUtilities.children_in_directory(path, True)
        yield path


@functools.lru_cache(maxsize=None)
def get_windows_version():
    """Get the Windows major and minor version in a decimal like 10.0

    GetVersionEx() depends on the exe manifest and reports 6.2 without
    one, so ask RtlGetVersion() instead.
    """
    rtl_get_version = _ntdll.RtlGetVersion
    rtl_get_version.argtypes = [ctypes.POINTER(_OSVERSIONINFOW)]
    rtl_get_version.restype = ctypes.c_long
    info = _OSVERSIONINFOW()
    info.dwOSVersionInfoSize = ctypes.sizeof(info)
    status = rtl_get_version(ctypes.byref(info))
    if status != 0:
        raise OSError(
            f'RtlGetVersion() failed with NTSTATUS {status & 0xFFFFFFFF:#010x}')
    return Decimal(f'{info.dwMajorVersion}.{info.dwMinorVersion}')


def is_junction(path):
    """Check whether the path is a junction (mount point) on Windows.

    https://docs.python.org/3/library/os.path.html#os.path.isjunction
    """
    if not IS_WINDOWS:
        return False
    # os.path.isjunction() was added in Python 3.12. Below that, read the
    # reparse tag ourselves.
    # TODO: drop this fallback once the minimum Python version is 3.12+
    if hasattr(os.path, 'isjunction'):
        return os.path.isjunction(path)

    # Get reparse tag from stat result
    try:
        stat_result = os.stat(path, follow_symlinks=False)
        tag = getattr(stat_result, 'st_reparse_tag', None)
        if tag is not None:
            return tag == IO_REPARSE_TAG_MOUNT_POINT
    except (OSError, AttributeError) as e:
        logger.debug('no reparse tag for %s, so falling back to '
                     'GetFileAttributesW: %s', path, e)

    get_attributes = _kernel32.GetFileAttributesW
    get_attributes.argtypes = [wintypes.LPCWSTR]
    get_attributes.restype = wintypes.DWORD
    attr = get_attributes(path)
    # INVALID_FILE_ATTRIBUTES
    if attr == 0xFFFFFFFF:
        # Python may call Win32 between the two calls, so GetLastError()
        # through the shared handle could report a different error
        error_code = ctypes.get_last_error()
        logger.error(
            'GetFileAttributesW() failed for path %s with error code %d', path, error_code)
        return False
    return bool(attr & FILE_ATTRIBUTE_REPARSE_POINT)


def is_locale_rtl(locale_code):
    """Return whether Windows reads the given locale from right to left."""
    get_locale_info = _kernel32.GetLocaleInfoEx
    get_locale_info.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPWSTR, ctypes.c_int]
    get_locale_info.restype = ctypes.c_int
    locale_ireadinglayout = 0x0070
    layout = ctypes.create_unicode_buffer(2)
    length = get_locale_info(locale_code.replace('_', '-'),
                             locale_ireadinglayout, layout, len(layout))
    return length > 0 and layout.value == '1'


def load_i18n_dll():
    """Load internationalization library

    BleachBit 4.6.2 with Python 3.4 and GTK 3.18 had libintl-8.dll.

    BleachBit 5.0.0 with Python 3.10 and GTK 3.24 built on vcpkg
    has intl-8.dll.

    Either way, it comes from gettext.

    Returns None if the dll is not available.
    """
    dirs = set([bleachbit.bleachbit_exe_path, os.path.dirname(sys.executable)])
    lib_path = None
    for dirname in dirs:
        lib_path = os.path.join(dirname, 'intl-8.dll')
        if os.path.exists(lib_path):
            break
    if not lib_path:
        logger.warning(
            'internationalization library was not found, so translations will not work.')
        return None
    try:
        libintl = ctypes.cdll.LoadLibrary(lib_path)
    except Exception as e:
        logger.warning('error in LoadLibrary(%s): %s', lib_path, e)
        return None

    # Configure DLL function prototypes
    libintl.bindtextdomain.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    libintl.bindtextdomain.restype = ctypes.c_char_p
    libintl.bind_textdomain_codeset.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p]
    libintl.textdomain.argtypes = [ctypes.c_char_p]

    if hasattr(libintl, "libintl_wbindtextdomain"):
        libintl.libintl_wbindtextdomain.argtypes = [
            ctypes.c_char_p, ctypes.c_wchar_p]
        libintl.libintl_wbindtextdomain.restype = ctypes.c_wchar_p

    return libintl


def flush_gettext_cache(libintl=None):
    """Force GNU libintl to reload message catalogs after a language change.

    libintl caches the loaded .mo file per text domain. Changing LANG or
    LANGUAGE (or calling bindtextdomain again) does not by itself reload
    that cache on Windows. GNU gettext exposes `_nl_msg_cat_cntr` for this:
    incrementing it invalidates the catalog cache so the next dgettext /
    Gtk.Builder translation lookup reloads for the new language.

    Returns True if the counter was incremented.
    """
    if libintl is None:
        libintl = load_i18n_dll()
    if not libintl:
        logger.warning(
            'Could not flush gettext cache: intl-8.dll is not loaded.')
        return False
    if not hasattr(libintl, '_nl_msg_cat_cntr'):
        logger.warning(
            'Could not flush gettext cache: _nl_msg_cat_cntr is not exported '
            'by this libintl. Language changes will not take effect (issue #1801).')
        return False
    try:
        cntr = ctypes.c_int.in_dll(libintl, '_nl_msg_cat_cntr')
        cntr.value += 1
        return True
    except (ValueError, AttributeError, TypeError) as e:
        logger.debug('Could not flush gettext cache: %s', e)
        return False


def move_to_recycle_bin(path):
    """Move 'path' into recycle bin"""
    shell.SHFileOperation(
        (0, shellcon.FO_DELETE, path, None, shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION))


def parse_windows_build(build=None):
    """
    Parse build string like 1.2.3 or 1.2 to numeric,
    ignoring the third part, if present.
    """
    if not build:
        # If not given, default to current system's version
        return get_windows_version()
    return Decimal('.'.join(build.split('.')[0:2]))


def path_on_network(path):
    """Check whether 'path' is on a network drive"""
    drive = os.path.splitdrive(path)[0]
    if drive.startswith(r'\\'):
        return True
    return win32file.GetDriveType(drive) == win32file.DRIVE_REMOTE


def shell_change_notify():
    """Notify the Windows shell of update.

    Used in windows_explorer.xml."""
    shell.SHChangeNotify(shellcon.SHCNE_ASSOCCHANGED, shellcon.SHCNF_IDLIST,
                         None, None)
    return 0


def set_environ(varname, path):
    """Define an environment variable for use in CleanerML and Winapp2.ini"""
    if not path:
        return
    if varname in os.environ:
        # logger.debug('set_environ(%s, %s): skipping because environment variable is already defined', varname, path)
        if IS_WINDOWS:
            os.environ[varname] = os.path.expandvars('%%%s%%' % varname)
        # Do not redefine the environment variable when it already exists
        # But re-encode them with utf-8 instead of mbcs
        return
    try:
        if not os.path.exists(path):
            raise RuntimeError(
                'Variable %s points to a non-existent path %s' % (varname, path))
        os.environ[varname] = path
    except Exception:
        logger.exception(
            'set_environ(%s, %s): exception when setting environment variable', varname, path)


def setup_environment():
    """Define any extra environment variables"""

    # Stop startup if the shared directory cannot be resolved. Cleaners use
    # these variables for both file paths and executable paths.
    windir = get_system_windows_directory()
    os.environ['WINDIR'] = windir
    os.environ['SYSTEMROOT'] = windir

    # These variables are for use in CleanerML and Winapp2.ini.
    csidl_to_environ('commonappdata', shellcon.CSIDL_COMMON_APPDATA)
    csidl_to_environ('documents', shellcon.CSIDL_PERSONAL)
    # Windows XP does not define localappdata, but Windows Vista and 7 do
    csidl_to_environ('localappdata', shellcon.CSIDL_LOCAL_APPDATA)
    csidl_to_environ('music', shellcon.CSIDL_MYMUSIC)
    csidl_to_environ('pictures', shellcon.CSIDL_MYPICTURES)
    csidl_to_environ('video', shellcon.CSIDL_MYVIDEO)
    # LocalLowAppData does not have a CSIDL for use with
    # SHGetSpecialFolderPath. Instead, it is identified using
    # SHGetKnownFolderPath in Windows Vista and later
    try:
        path = get_known_folder_path('LocalAppDataLow')
    except Exception:
        logger.exception('exception identifying LocalAppDataLow')
    else:
        set_environ('LocalAppDataLow', path)
        # The name winapp2.ini uses
        set_environ('LocalLowAppData', path)
    # %cd% can be helpful for cleaning portable applications when
    # BleachBit is portable. It is the same variable name as defined by
    # cmd.exe .
    set_environ('cd', os.getcwd())

    # XDG_DATA_DIRS environment variable needs to be set with both GTK icons and
    # `glib-2.0\schemas\gschemas.compiled`.
    # The latter is required by the make chaff dialog.
    # https://github.com/bleachbit/bleachbit/issues/1444
    # https://github.com/bleachbit/bleachbit/issues/1780
    if os.environ.get('XDG_DATA_DIRS'):
        return
    # Not the working directory: the context menu starts in any folder
    xdg_data_dirs = [os.path.dirname(sys.executable) + '\\share',
                     bleachbit.bleachbit_exe_path + '\\share']

    found_dir = False
    for xdg_data_dir in xdg_data_dirs:
        xdg_data_fn = os.path.join(
            xdg_data_dir, 'glib-2.0', 'schemas', 'gschemas.compiled')
        if os.path.exists(xdg_data_fn):
            found_dir = True
            break
    if found_dir:
        logger.debug('XDG_DATA_DIRS=%s', xdg_data_dir)
        set_environ('XDG_DATA_DIRS', xdg_data_dir)
    else:
        logger.warning('XDG_DATA_DIRS not set and gschemas.compiled not found')


def split_registry_key(full_key):
    r"""Given a key like HKLM\Software split into tuple (hive, key).
    Used internally."""
    assert len(full_key) >= 6
    [k1, k2] = full_key.split("\\", 1)
    hive_map = {
        'HKCR': winreg.HKEY_CLASSES_ROOT,
        'HKCU': winreg.HKEY_CURRENT_USER,
        'HKLM': winreg.HKEY_LOCAL_MACHINE,
        'HKU': winreg.HKEY_USERS}
    if k1 not in hive_map:
        raise RuntimeError("Invalid Windows registry hive '%s'" % k1)
    return hive_map[k1], k2


def read_registry_key(full_key, value_name):
    try:
        (hive, sub_key) = split_registry_key(full_key)
    except RuntimeError:
        return None
    try:
        with winreg.OpenKey(hive, sub_key, 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as hkey:
            (reg_value, reg_type) = winreg.QueryValueEx(hkey, value_name)
            if reg_type in (winreg.REG_EXPAND_SZ, winreg.REG_SZ):
                return reg_value
            return None
    except OSError as e:
        if e.winerror == errno.ENOENT:
            # ENOENT = 'file not found' means value does not exist
            return None
        raise


def symlink_or_copy(src, dst):
    """Symlink with fallback to copy

    Symlink is faster and uses virtually no storage, but it it requires administrator
    privileges or Windows developer mode.

    If symlink is not available, just copy the file.
    """
    try:
        os.symlink(src, dst)
        logger.debug('linked %s to %s', src, dst)
    except (PermissionError, OSError):
        shutil.copy(src, dst)
        logger.debug('copied %s to %s', src, dst)


def has_fontconfig_cache(font_conf_file):
    # Keep minidom out of module scope: FileUtilities imports Windows on every
    # Windows run, and this is the only function that needs it.
    import xml.dom.minidom  # pylint: disable=import-outside-toplevel
    with open(font_conf_file, 'rb') as f:
        data = f.read()
    General.reject_xml_dtd(data, 'fonts.conf')
    dom = xml.dom.minidom.parseString(data)
    fc_element = dom.getElementsByTagName('fontconfig')[0]
    expanded_localdata = os.path.expandvars('%LOCALAPPDATA%')
    expanded_homepath = os.path.join(os.path.expandvars(
        '%HOMEDRIVE%'), os.path.expandvars('%HOMEPATH%'))
    for dir_element in fc_element.getElementsByTagName('cachedir'):

        if dir_element.firstChild.nodeValue == 'LOCAL_APPDATA_FONTCONFIG_CACHE':
            dirpath = os.path.join(expanded_localdata, 'fontconfig', 'cache')
        elif dir_element.firstChild.nodeValue == 'fontconfig' and dir_element.getAttribute('prefix') == 'xdg':
            dirpath = os.path.join(expanded_homepath, '.cache', 'fontconfig')
        elif dir_element.firstChild.nodeValue == '~/.fontconfig':
            dirpath = os.path.join(expanded_homepath, '.fontconfig')
        elif dir_element.firstChild.nodeValue.startswith('/'):
            # fontconfig puts its install folder, which holds etc\fonts,
            # in front of a path starting with /
            prefix = os.path.dirname(os.path.dirname(
                os.path.dirname(font_conf_file)))
            dirpath = os.path.normpath(os.path.join(
                prefix, dir_element.firstChild.nodeValue.lstrip('/')))
        else:
            # user has entered a custom directory
            dirpath = dir_element.firstChild.nodeValue

        # Match any cache version (fontconfig 2.17 writes .cache-9)
        if dirpath and glob.glob(
                os.path.join(glob.escape(dirpath), '*.cache-*')):
            return True

    return False


def get_font_conf_file():
    """Return the full path to fonts.conf

    This function should be called only on Windows with GTK
    """
    if not IS_WINDOWS:
        raise RuntimeError("get_font_conf_file() requires Windows")
    from bleachbit.GtkShim import gtk_may_be_available
    if not gtk_may_be_available():
        raise RuntimeError("get_font_conf_file() requires GTK")
    if hasattr(sys, 'frozen'):
        # running inside py2exe
        return os.path.join(bleachbit.bleachbit_exe_path, 'etc', 'fonts', 'fonts.conf')

    import gi
    gnome_dir = os.path.join(os.path.dirname(
        os.path.dirname(gi.__file__)), 'gnome')
    if not os.path.isdir(gnome_dir):
        # BleachBit is running from a stand-alone Python installation.
        gnome_dir = os.path.join(sys.exec_prefix, '..', '..')
    return os.path.join(gnome_dir, 'etc', 'fonts', 'fonts.conf')


if IS_WINDOWS:
    _peek_message = _user32.PeekMessageW
    _peek_message.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                              wintypes.UINT, wintypes.UINT, wintypes.UINT]

# Under the 300 ms default timeout for low-level hooks
_SPLASH_PUMP_SECONDS = 0.01


class SplashThread(Thread):
    _class_atom = None

    def __init__(self, group=None, name=None, args=(), kwargs=None):
        super().__init__(group, self._show_splash_screen, name, args, kwargs)
        self.daemon = True
        self._splash_screen_started = Event()
        self._splash_screen_closed = Event()
        self._splash_screen_handle = None
        self._splash_screen_height = None
        self._splash_screen_width = None
        self._startup_error = None
        self._thread_id = None

    def start(self):
        if self.ident is not None:
            logger.debug('SplashThread was already started')
            return
        try:
            Thread.start(self)
        except RuntimeError:
            logger.debug('SplashThread could not be started', exc_info=True)
            return
        started = self._wait_started(timeout=10)
        if not started:
            logger.warning('SplashThread did not start within timeout')
        else:
            logger.debug('SplashThread started')

        if self._startup_error:
            logger.debug('Splash screen disabled due to startup error')

    def _wait_started(self, timeout):
        """Wait for the splash window, running messages sent to this thread"""
        msg = wintypes.MSG()
        deadline = time.monotonic() + timeout
        while not self._splash_screen_started.wait(_SPLASH_PUMP_SECONDS):
            if time.monotonic() >= deadline:
                return False
            # Run GDK's keyboard hook, which the splash's ALT keys wait on.
            # PM_NOREMOVE leaves posted messages for GTK.
            # pylint: disable-next=possibly-used-before-assignment
            _peek_message(ctypes.byref(msg), None, 0, 0, win32con.PM_NOREMOVE)
        return True

    def run(self):
        try:
            self._thread_id = win32api.GetCurrentThreadId()
            self._splash_screen_handle = self._show_splash_screen()
        except Exception as exc:
            self._startup_error = exc
            logger.exception('SplashThread failed to initialize splash screen')
        finally:
            self._splash_screen_started.set()

        if self._startup_error:
            self._splash_screen_closed.set()
            return

        # Dispatch messages
        try:
            win32gui.PumpMessages()
        except Exception:
            logger.exception('SplashThread message pump failed')
        finally:
            self._splash_screen_handle = None
            self._splash_screen_closed.set()

    def join(self, timeout=None):
        self.close(timeout)

    def close(self, timeout=None):
        if not self.is_alive():
            return
        splash_delay = get_splash_screen_delay_seconds()
        if splash_delay > 0:
            logger.debug(
                'Delaying splash screen close by %s seconds', splash_delay)
            time.sleep(splash_delay)
        self._request_close()
        Thread.join(self, timeout=timeout)

    def _request_close(self):
        """Ask the splash window to close without risking a GUI crash."""
        if not self._splash_screen_handle:
            self._post_quit_message()
            return

        hWindow = self._splash_screen_handle
        try:
            if not win32gui.IsWindow(hWindow):
                self._splash_screen_handle = None
                self._post_quit_message()
                return
        except Exception:
            logger.debug(
                'Could not verify splash screen window', exc_info=True)

        self._hide_window(hWindow)
        if self._send_close_message(hWindow):
            return

        try:
            win32gui.PostMessage(hWindow, win32con.WM_CLOSE, 0, 0)
        except Exception:
            logger.debug('Failed to post close message to splash screen',
                         exc_info=True)
            self._post_quit_message()

    def _hide_window(self, hWindow):
        """Hide the splash window before closing it."""
        try:
            show_window_async = _user32.ShowWindowAsync
            show_window_async.argtypes = [wintypes.HWND, ctypes.c_int]
            show_window_async.restype = wintypes.BOOL
            show_window_async(wintypes.HWND(hWindow), win32con.SW_HIDE)
        except Exception:
            logger.debug('Failed to hide splash screen', exc_info=True)

    def _send_close_message(self, hWindow):
        """Synchronously close the splash window with a timeout."""
        flags = getattr(win32con, 'SMTO_ABORTIFHUNG', 0x0002)
        try:
            send_message_timeout_w = _user32.SendMessageTimeoutW
            send_message_timeout_w.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
                wintypes.UINT,
                wintypes.UINT,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            send_message_timeout_w.restype = wintypes.LPARAM
            message_result = ctypes.c_void_p()
            result = send_message_timeout_w(
                wintypes.HWND(hWindow), win32con.WM_CLOSE, 0, 0, flags,
                SPLASH_CLOSE_TIMEOUT_MS, ctypes.byref(message_result))
            if result:
                return True
            logger.debug('SendMessageTimeoutW failed: %s',
                         ctypes.get_last_error())
        except Exception:
            logger.debug('Failed to send close message with ctypes',
                         exc_info=True)

        return False

    def _post_quit_message(self):
        """Exit the splash message pump when the window cannot be addressed."""
        if self._thread_id is None:
            return
        post_thread_message = getattr(win32api, 'PostThreadMessage', None)
        if post_thread_message is None:
            return
        try:
            post_thread_message(self._thread_id, win32con.WM_QUIT, 0, 0)
        except Exception:
            logger.debug('Failed to post quit message to splash thread',
                         exc_info=True)

    def get_icon_path(self):
        """Return the full path to icon file"""
        if hasattr(sys, 'frozen'):
            # running frozen in py2exe; the exe, not argv[0], which a
            # PATH launch spells relative to the working directory
            icon_dir = Path(sys.executable).parent / 'share'
        else:
            # running from source, and `__file__`` may be at either level
            # - `tests/TestWindows.py`
            # - `bleachbit.py``
            module_dir = Path(__file__).absolute().parent
            icon_dir = module_dir / 'windows'
            icon_path = module_dir / 'bleachbit.ico'
            if not icon_path.exists():
                icon_dir = module_dir.parent / 'windows'
        return (icon_dir / 'bleachbit.ico').absolute()

    def calculate_window_position(self, display_width, display_height):
        """Calculate centered window position and size"""
        x = (display_width - SPLASH_ICON_SIZE_PX) // 2
        y = (display_height - SPLASH_ICON_SIZE_PX) // 2
        return (x, y, SPLASH_ICON_SIZE_PX, SPLASH_ICON_SIZE_PX)

    def _render_splash(self, hWnd):
        """Load image and render the splash screen"""
        filename = self.get_icon_path()
        if not filename.exists():
            logger.warning(
                'Icon file not found: %s with current working directory: %s.', filename, os.getcwd())
            return

        user32 = _user32
        gdi32 = _gdi32
        icon_size = SPLASH_ICON_SIZE_PX
        flags = win32con.LR_LOADFROMFILE
        hIcon = win32gui.LoadImage(
            0, str(filename), win32con.IMAGE_ICON, icon_size, icon_size, flags)
        if not hIcon:
            return

        user32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND,
            wintypes.HDC,
            ctypes.POINTER(_POINT),
            ctypes.POINTER(_SIZE),
            wintypes.HDC,
            ctypes.POINTER(_POINT),
            wintypes.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION),
            wintypes.DWORD,
        ]
        user32.UpdateLayeredWindow.restype = wintypes.BOOL
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL

        hdc_screen = None
        hdc_mem = None
        hbm = None
        hold = None
        try:
            hdc_screen = win32gui.GetDC(0)
            if not hdc_screen:
                return

            hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
            if not hdc_mem:
                return

            bitmap_info = _BITMAPINFO()
            bitmap_info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bitmap_info.bmiHeader.biWidth = icon_size
            bitmap_info.bmiHeader.biHeight = -icon_size
            bitmap_info.bmiHeader.biPlanes = 1
            bitmap_info.bmiHeader.biBitCount = 32
            bitmap_info.bmiHeader.biCompression = _BI_RGB

            bits = ctypes.c_void_p()
            hbm = gdi32.CreateDIBSection(
                hdc_screen,
                ctypes.byref(bitmap_info),
                _DIB_RGB_COLORS,
                ctypes.byref(bits),
                None,
                0)
            if not hbm or not bits.value:
                return

            hold = gdi32.SelectObject(hdc_mem, hbm)
            ctypes.memset(bits.value, 0, icon_size * icon_size * 4)

            try:
                win32gui.DrawIconEx(
                    hdc_mem, 0, 0, hIcon, icon_size, icon_size, 0, 0, win32con.DI_NORMAL)
                rect = win32gui.GetWindowRect(hWnd)
                pt_dst = _POINT(rect[0], rect[1])
                pt_src = _POINT(0, 0)
                size_wnd = _SIZE(icon_size, icon_size)
                blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
                success = user32.UpdateLayeredWindow(
                    hWnd,
                    hdc_screen,
                    ctypes.byref(pt_dst),
                    ctypes.byref(size_wnd),
                    hdc_mem,
                    ctypes.byref(pt_src),
                    0,
                    ctypes.byref(blend),
                    _ULW_ALPHA)
                if not success:
                    logger.warning('UpdateLayeredWindow failed: %s',
                                   ctypes.get_last_error())
            finally:
                if hold:
                    gdi32.SelectObject(hdc_mem, hold)
        finally:
            if hbm:
                gdi32.DeleteObject(hbm)
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            if hdc_screen:
                win32gui.ReleaseDC(0, hdc_screen)
            try:
                win32gui.DestroyIcon(hIcon)
            except Exception:
                logger.debug('could not destroy the splash icon',
                             exc_info=True)

    def _safe_render_splash(self, hWnd):
        """Render the splash screen without letting paint failures escape."""
        try:
            self._render_splash(hWnd)
        except Exception:
            logger.exception('Failed to render splash screen')

    def _register_window_class(self, wndClass):
        """Register splash screen window class, handling reuse."""
        # _class_atom belongs to this class.
        # pylint: disable-next=protected-access
        cached_atom = self.__class__._class_atom
        if cached_atom:
            return cached_atom

        try:
            atom = win32gui.RegisterClass(wndClass)
        except pywintypes.error as err:
            if getattr(err, 'winerror', None) != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise
            # Try to get class info if function exists
            try:
                existing = win32gui.GetClassInfo(
                    wndClass.hInstance, wndClass.lpszClassName)
                if isinstance(existing, tuple):
                    atom = existing[0]
                else:
                    atom = existing
                if not atom:
                    raise
            except AttributeError:
                # GetClassInfo doesn't exist, use a fallback atom value
                atom = 1234  # Fallback atom for testing/compatibility
            except Exception:
                # GetClassInfo failed, use fallback
                atom = 1234

        # _class_atom belongs to this class.
        # pylint: disable-next=protected-access
        self.__class__._class_atom = atom
        return atom

    def _show_splash_screen(self):
        """Create window and render the splash screen."""
        # get instance handle
        hInstance = win32api.GetModuleHandle()

        # the class name
        className = 'SimpleWin32'

        # create and initialize window class
        wndClass = win32gui.WNDCLASS()
        wndClass.style = win32con.CS_HREDRAW | win32con.CS_VREDRAW
        wndClass.lpfnWndProc = self.wndProc
        wndClass.hInstance = hInstance
        wndClass.hIcon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
        wndClass.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        wndClass.hbrBackground = win32gui.GetStockObject(win32con.NULL_BRUSH)
        wndClass.lpszClassName = className

        # register window class
        wndClassAtom = self._register_window_class(wndClass)

        displayWidth = win32api.GetSystemMetrics(0)
        displayHeight = win32api.GetSystemMetrics(1)
        windowPosX, windowPosY, self._splash_screen_width, self._splash_screen_height = self.calculate_window_position(
            displayWidth, displayHeight)

        hWindow = None
        try:
            hWindow = win32gui.CreateWindowEx(
                win32con.WS_EX_LAYERED | win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_TOPMOST,
                wndClassAtom,  # it seems message dispatching only works with the atom, not the class name
                'Bleachbit splash screen',
                win32con.WS_POPUP |
                win32con.WS_VISIBLE,
                windowPosX,
                windowPosY,
                self._splash_screen_width,
                self._splash_screen_height,
                0,
                0,
                hInstance,
                None)
            if not hWindow:
                raise RuntimeError('CreateWindowEx returned no splash window')
            self._splash_screen_handle = hWindow
        except Exception:
            if hWindow:
                try:
                    win32gui.DestroyWindow(hWindow)
                except Exception:
                    logger.debug('Failed to destroy incomplete splash window',
                                 exc_info=True)
            raise

        try:
            win32gui.UpdateWindow(hWindow)
        except Exception:
            logger.debug('Failed to update splash screen window',
                         exc_info=True)
        self._safe_render_splash(hWindow)

        try:
            is_splash_screen_on_top = self._force_set_foreground_window(
                hWindow)
        except Exception:
            logger.debug('Failed to foreground splash screen', exc_info=True)
            is_splash_screen_on_top = False
        logger.debug('Is splash screen on top: %s', is_splash_screen_on_top)

        return hWindow

    def _force_set_foreground_window(self, hWindow):
        """Keep the splash screen on top"""
        # As there are some restrictions about which processes can call SetForegroundWindow as described here:
        # https://docs.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setforegroundwindow
        # we try consecutively three different ways to show the splash screen on top of all other windows.

        # Solution 1: Pressing alt key unlocks SetForegroundWindow
        # https://stackoverflow.com/questions/14295337/win32gui-setactivewindow-error-the-specified-procedure-could-not-be-found
        # Not using win32com.client.Dispatch like in the link because there are problems when building with py2exe.
        ALT_KEY = win32con.VK_MENU
        RIGHT_ALT = 0xb8
        win32api.keybd_event(ALT_KEY, RIGHT_ALT, 0, 0)
        win32api.keybd_event(ALT_KEY, RIGHT_ALT, win32con.KEYEVENTF_KEYUP, 0)
        win32gui.ShowWindow(hWindow, win32con.SW_SHOW)
        try:
            win32gui.SetForegroundWindow(hWindow)
        except Exception as e:
            exc_message = str(e)
            logger.debug(
                'Failed attempt to show splash screen with keybd_event: %s',
                exc_message)

        if win32gui.GetForegroundWindow() == hWindow:
            return True

        # Solution 2: Attaching current thread to the foreground thread in order to use BringWindowToTop
        # https://shlomio.wordpress.com/2012/09/04/solved-setforegroundwindow-win32-api-not-always-works/
        # pylint: disable-next=possibly-used-before-assignment
        foreground_thread_id, _foreground_process_id = win32process.GetWindowThreadProcessId(
            win32gui.GetForegroundWindow())
        appThread = win32api.GetCurrentThreadId()

        if foreground_thread_id != appThread:

            try:
                win32process.AttachThreadInput(
                    foreground_thread_id, appThread, True)
                win32gui.BringWindowToTop(hWindow)
                win32gui.ShowWindow(hWindow, win32con.SW_SHOW)
                win32process.AttachThreadInput(
                    foreground_thread_id, appThread, False)
            except Exception as e:
                exc_message = str(e)
                logger.debug(
                    'Failed attempt to show splash screen with '
                    'AttachThreadInput: %s', exc_message)

        else:
            win32gui.BringWindowToTop(hWindow)
            win32gui.ShowWindow(hWindow, win32con.SW_SHOW)

        if win32gui.GetForegroundWindow() == hWindow:
            return True

        # Solution 3: Working with timers that lock/unlock SetForegroundWindow
        # https://gist.github.com/EBNull/1419093
        try:
            timeout = win32gui.SystemParametersInfo(
                win32con.SPI_GETFOREGROUNDLOCKTIMEOUT)
            win32gui.SystemParametersInfo(
                win32con.SPI_SETFOREGROUNDLOCKTIMEOUT, 0, win32con.SPIF_SENDCHANGE)
            win32gui.BringWindowToTop(hWindow)
            win32gui.SetForegroundWindow(hWindow)
            win32gui.SystemParametersInfo(
                win32con.SPI_SETFOREGROUNDLOCKTIMEOUT, timeout, win32con.SPIF_SENDCHANGE)
        except Exception as e:
            exc_message = str(e)
            logger.debug(
                'Failed attempt to show splash screen with '
                'SystemParametersInfo: %s', exc_message)

        if win32gui.GetForegroundWindow() == hWindow:
            return True

        # Solution 4: If on some machines the splash screen still doesn't come on top, we can try
        # the following solution that combines attaching to a thread and timers:
        # https://www.codeproject.com/Tips/76427/How-to-Bring-Window-to-Top-with-SetForegroundWindo

        return False

    def wndProc(self, hWnd, message, wParam, lParam):
        """Window procedure for handling messages"""

        if message == win32con.WM_CREATE:
            self._safe_render_splash(hWnd)
            return 0

        if message == win32con.WM_ERASEBKGND:
            return 1

        if message == win32con.WM_PAINT:
            _, paintStruct = win32gui.BeginPaint(hWnd)
            try:
                self._safe_render_splash(hWnd)
            finally:
                win32gui.EndPaint(hWnd, paintStruct)
            return 0

        if message == win32con.WM_CLOSE:
            try:
                win32gui.DestroyWindow(hWnd)
                return 0
            except Exception:
                logger.debug('Failed to destroy splash screen window',
                             exc_info=True)
                return win32gui.DefWindowProc(hWnd, message, wParam, lParam)

        elif message == win32con.WM_DESTROY:
            if hWnd == self._splash_screen_handle:
                self._splash_screen_handle = None
            self._splash_screen_closed.set()
            win32gui.PostQuitMessage(0)
            return 0

        return win32gui.DefWindowProc(hWnd, message, wParam, lParam)


splash_thread = SplashThread()
atexit.register(splash_thread.close)
