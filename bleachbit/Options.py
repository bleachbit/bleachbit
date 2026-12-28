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
Store and retrieve user preferences
"""

# standard library imports
import atexit
import configparser
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time

# local application imports
import bleachbit
from bleachbit import General, IS_POSIX, IS_WINDOWS
from bleachbit.FileUtilities import (_open_nofollow_fd, check_below,
                                     open_for_overwrite,
                                     root_owned_anchor)
from bleachbit.Language import get_text as _

# third-party imports
if IS_WINDOWS:
    import pywintypes
    import win32file
    from win32file import GetLongPathName

logger = logging.getLogger(__name__)

FLUSH_DELAY_SECS = 15.0  # decimal seconds
# How long to wait for another instance that has the file open
SHARE_TIMEOUT_SECS = 2.0
_ERROR_SHARING_VIOLATION = 32

# Matches a Windows drive-letter key that lost its colon to ConfigParser
_HASHPATH_DRIVE_RE = re.compile(r'^[a-z]\\')

_PROTECTED_PATH_PREFIX = 'protected_path:'
_SHA256_HEX_RE = re.compile(r'[0-9a-f]{64}')

OPTION_DEFAULTS = {
    'auto_hide': {'value': True},
    'auto_detect_lang': {'value': True},
    'check_beta': {'value': False},
    'check_online_updates': {'value': True},
    'dark_mode': {'value': True},
    'debug': {'value': False},
    'delete_confirmation': {'value': True},
    'expert_mode': {'value': False},
    'exit_done': {'value': False},
    'first_start': {'value': False},
    'kde_shred_menu_option': {'value': False},
    'load_cleaners': {'value': True},
    'remember_geometry': {'value': True},
    'shred': {'value': False},
    'units_iec': {'value': False},
    'window_maximized': {'value': False},
    'window_fullscreen': {'value': False},
    'font_check_completed': {'value': False, 'platforms': ('nt',)},
    'update_winapp2': {'value': False, 'platforms': ('nt',)},
    'use_fontconfig_backend': {'value': False, 'platforms': ('nt',)},
    'win10_theme': {'value': False, 'platforms': ('nt',)},
}


def _platform_allows(meta):
    platforms = meta.get('platforms')
    return not platforms or os.name in platforms


def _get_default_value(option):
    meta = OPTION_DEFAULTS.get(option)
    if not meta or not _platform_allows(meta):
        return None
    return meta['value']


boolean_keys = frozenset(
    key for key, meta in OPTION_DEFAULTS.items()
    if _platform_allows(meta)
)
int_keys = frozenset(('window_x', 'window_y', 'window_width', 'window_height',
                      'window_font_size'))


def _option_index(option_name):
    """Extract the numeric index from an option name.

    Handles both plain integer keys (e.g. '0', '1') used by get_list
    and compound keys (e.g. '1_type', '2_path') used by get_paths.
    """
    return int(option_name.split('_')[0])


def _section_sort_key(section_name):
    """Sort key for section names: alphabetical, ignoring case"""
    return (section_name.lower(), section_name)


def _option_sort_key(option_name):
    """Sort key for option names within a section.

    Keys with a numeric prefix (e.g. '2_path') are ordered by that number
    so lists do not come out as 1, 10, 2.
    """
    prefix = option_name.split('_', 1)[0]
    if prefix.isdigit():
        return (0, int(prefix), option_name.lower(), option_name)
    return (1, 0, option_name.lower(), option_name)


# A leading space continues the previous value, ; and # comment out
_INVALID_KEY = re.compile(r'[\r\n=]|^[\s;#\[]|\s$|^$')


def _check_key(key):
    """Refuse a key that would be read back as another line or option"""
    if _INVALID_KEY.search(key):
        raise ValueError(f'invalid option key: {key!r}')


def _warning_key(key):
    """Encode a warning key, which may carry a path, so that it is read
    back as the one option it was written as"""
    key = key.replace('=', '%3D').replace('\r', '%0D').replace('\n', '%0A')
    if key.startswith('['):
        key = '%5B' + key[1:]
    if _INVALID_KEY.search(key):
        # A leading space or comment mark, a trailing space, or empty
        key = ''.join(f'%{ord(c):02X}' for c in key) or '%00'
    return key


def path_to_option(pathname):
    """Change a pathname to a .ini option name (a key)"""
    # On Windows change to lowercase and use backwards slashes.
    pathname = os.path.normcase(pathname)
    # On Windows expand DOS-8.3-style pathnames.
    if IS_WINDOWS and os.path.exists(pathname):
        # pylint: disable-next=possibly-used-before-assignment
        pathname = GetLongPathName(pathname)
    if len(pathname) > 1 and ':' == pathname[1]:
        # ConfigParser treats colons in a special way
        pathname = pathname[0] + pathname[2:]
    return pathname


def _check_config_path(path):
    """Refuse a link on the way to the configuration as root, whose home
    may be a user's: ~/.config linked to /etc would put the file there"""
    if not (IS_POSIX and os.geteuid() == 0):
        return
    anchor = root_owned_anchor(path)
    if anchor is not None:
        check_below(anchor, path)


def _check_config_fd(fd, path, *, reject_hardlinks=True):
    """Close and refuse a special file, or a hard link when running as root."""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (reject_hardlinks and st.st_nlink > 1):
            raise OSError(errno.EACCES, 'refusing a hard link or special file',
                          path)
    except OSError:
        os.close(fd)
        raise


def _wait_for_sharing(open_file):
    """Return open_file(), waiting while another instance has the file open"""
    deadline = time.monotonic() + SHARE_TIMEOUT_SECS
    while True:
        try:
            return open_file()
        except OSError as e:
            if getattr(e, 'winerror', None) != _ERROR_SHARING_VIOLATION or \
                    time.monotonic() >= deadline:
                raise
        time.sleep(0.01)


def _open_without_writers(path, flags):
    """Open path for reading on Windows while nobody has it open for writing

    Settings are saved in place there, so for a moment the file is empty or
    cut off, which would read as settings without a keep list. Writers cannot
    open it either until this is closed, see _open_config_write().
    """
    # pylint: disable-next=import-outside-toplevel
    import msvcrt
    try:
        # pylint: disable-next=possibly-used-before-assignment
        handle = win32file.CreateFile(
            path, win32file.GENERIC_READ,
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_DELETE,
            None, win32file.OPEN_EXISTING, 0, None)
    # pylint: disable-next=possibly-used-before-assignment
    except pywintypes.error as e:
        if e.winerror == _ERROR_SHARING_VIOLATION:
            raise OSError(None, e.strerror, path, e.winerror) from e
        # Fails too, with the usual error
        return os.open(path, flags)
    raw_handle = handle.Detach()
    try:
        return msvcrt.open_osfhandle(raw_handle, os.O_RDONLY)
    except BaseException:
        # Left open, it would block every save
        win32file.CloseHandle(raw_handle)
        raise


def _open_config_read(path, *, binary=False, errors='surrogateescape'):
    """Read settings without blocking on a FIFO or following links as root."""
    def opener(filename, flags):
        root = os.geteuid() == 0
        if root:
            _check_config_path(filename)
            fd = _open_nofollow_fd(filename, flags)
        else:
            # Preserve ordinary users' symlinked settings, but don't block
            # before fstat() can reject a non-regular file.
            fd = os.open(filename, flags | os.O_NONBLOCK)
        _check_config_fd(fd, filename, reject_hardlinks=root)
        return fd

    config_opener = opener if IS_POSIX else _open_without_writers

    def open_file():
        if binary:
            return open(path, 'rb', opener=config_opener)
        return open(path, 'r', encoding='utf-8-sig', errors=errors,
                    opener=config_opener)
    return _wait_for_sharing(open_file)


def _file_stamp(path):
    """Return the time and size of a file, or None if there is none"""
    try:
        file_stat = os.stat(path)
    except OSError:
        return None
    return file_stat.st_mtime_ns, file_stat.st_size


def _open_config_write(path, encoding='utf-8-sig', errors='surrogateescape'):
    """Open a configuration file for writing, following no link as root"""
    _check_config_path(path)
    if not (IS_POSIX and os.geteuid() == 0):
        return _wait_for_sharing(lambda: open_for_overwrite(
            path, encoding=encoding, errors=errors))
    # Truncate only what passed the check
    fd = _open_nofollow_fd(path, os.O_WRONLY | os.O_CREAT)
    _check_config_fd(fd, path)
    try:
        os.ftruncate(fd, 0)
        return open(fd, 'w', encoding=encoding, errors=errors)
    except Exception:
        os.close(fd)
        raise


def _quote_path(path):
    """Quote a path that would not come back unchanged as a plain value

    ConfigParser strips whitespace from both ends of a value and the
    indentation of its continuation lines. An absolute path never starts
    with a quotation mark, so the quoting is unambiguous.
    """
    if path != path.strip() or '\n' in path or '\r' in path:
        return json.dumps(path)
    return path


def _unquote_path(value):
    """Reverse _quote_path()"""
    if value.startswith('"'):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def protected_path_warning_key(pathname):
    """Return the [warnings] key that remembers a protected path

    Hashed, since an INI key cannot hold '=' or a line break.
    """
    digest = hashlib.sha256(
        pathname.encode('utf-8', 'surrogatepass')).hexdigest()
    return _PROTECTED_PATH_PREFIX + digest


def _free_bad_path(path):
    """Return the first of path.bad, path.bad.1, ... that does not exist"""
    bad_file = path + '.bad'
    counter = 0
    while os.path.lexists(bad_file):
        counter += 1
        bad_file = f'{path}.bad.{counter}'
    return bad_file


def _replace_config_file(config, path, exists):
    """Write config to a temporary file, then move it over path

    Returns False instead of moving when the file exists on Windows: the
    replacement would take the writer's owner, and an elevated save would
    lock the user out of a folder with an OWNER RIGHTS ACL.
    """
    fd, temp_path = tempfile.mkstemp(
        prefix=os.path.basename(path) + '.', suffix='.tmp',
        dir=os.path.dirname(path))
    try:
        # Use the descriptor, the name can be swapped for a link meanwhile
        try:
            f = open(fd, 'w', encoding='utf-8-sig', errors='surrogateescape')
        except BaseException:
            os.close(fd)
            raise
        with f:
            config.write(f)
            f.flush()
            if exists and IS_POSIX:
                # keep the old file's mode and, as root, its owner
                old_stat = os.lstat(path)
                if stat.S_ISLNK(old_stat.st_mode):
                    raise OSError(
                        errno.ELOOP, 'refusing to replace a link', path)
                # No setuid, setgid or sticky bit from whatever sits there
                os.fchmod(fd, stat.S_IMODE(old_stat.st_mode) & 0o777)
                if os.geteuid() == 0:
                    os.fchown(fd, old_stat.st_uid, old_stat.st_gid)
            elif not exists and General.sudo_mode() and \
                    not General.chownself(temp_path, fd):
                # Published root-owned and private, the user could not
                # read it back; the old file (or none) is better
                raise OSError(errno.EPERM, 'cannot give the file to the user',
                              path)
            os.fsync(f.fileno())
        if exists and IS_WINDOWS:
            return False
        os.replace(temp_path, path)
        return True
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)


def _write_config_file(config, path):
    """Write config to path

    Via a temporary file, so a failed write leaves the old file whole. An
    existing file on Windows is then written in place, which keeps its owner.
    """
    _check_config_path(path)
    if os.path.islink(path):
        raise OSError(errno.EACCES, 'refusing to replace a link', path)
    exists = os.path.exists(path)
    # Replacing needs no write access to the file, so respect a read-only one
    if exists and not os.access(path, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
    try:
        replaced = _replace_config_file(config, path, exists)
    except OSError as e:
        # Blocked by a read-only directory, or by a bind mount on the file
        if not exists or not (
                isinstance(e, PermissionError) or e.errno == errno.EBUSY):
            raise
        replaced = False
    if not replaced:
        with _open_config_write(path) as f:
            config.write(f)


def init_configuration(*, log=True):
    """Initialize an empty configuration, if necessary"""
    if not os.path.exists(bleachbit.options_dir):
        _check_config_path(bleachbit.options_dir)
        General.makedirs(bleachbit.options_dir)
    _check_config_path(bleachbit.options_file)
    if os.path.lexists(bleachbit.options_file):
        if log:
            logger.debug('Deleting configuration: %s', bleachbit.options_file)
        os.remove(bleachbit.options_file)
    _check_config_path(bleachbit.options_file)
    # Exclusive: whatever took the name since the remove is refused, not
    # truncated and given to the user
    with open(bleachbit.options_file, 'x', encoding='utf-8-sig',
              errors='surrogateescape', opener=_open_nofollow_fd) as f_ini:
        f_ini.write('[bleachbit]\n')
        if IS_WINDOWS and bleachbit.portable_mode:
            f_ini.write('[Portable]\n')
        if General.sudo_mode():
            General.chownself(bleachbit.options_file, f_ini.fileno())
    for section in options.config.sections():
        options.config.remove_section(section)
    options.restore()


class Options:

    """Store and retrieve user preferences"""

    def __init__(self):
        self.purged = False
        # Not strict, so a duplicate key does not drop the rest of the file
        self.config = configparser.RawConfigParser(
            delimiters='=', strict=False)
        self.config.optionxform = str  # make keys case sensitive for hashpath purging
        self.config.BOOLEAN_STATES['t'] = True
        self.config.BOOLEAN_STATES['f'] = False
        self.overrides = {}
        # Cache of get_paths() results, keyed by section. The keep list is read
        # once per file during a scan, so recomputing it every time is costly.
        self._paths_cache = {}
        # Invalid values already logged, as some are read once per file
        self._invalid_logged = set()
        self.old_version = None  # Store previous version in memory
        self.read_error = None  # why the file could not be read
        self._read_stamp = None
        self._dirty = False
        self._keep_file = False
        self._paused = False
        self._closed = False
        self._flush_generation = 0
        self._flush_lock = threading.RLock()
        self._flush_timer = None
        self._atexit_close = self.close
        atexit.register(self._atexit_close)
        self.restore()

        old_option = 'system.free_disk_space'
        try:
            if self.config.has_section("tree") and self.config.has_option('tree', old_option):
                logger.debug(
                    "Migrating legacy option '%s' to 'system.empty_space'", old_option)
                self.config.set('tree', 'system.empty_space', 'true')
                self.config.remove_option('tree', old_option)
                self.__schedule_flush()
        except Exception:
            logger.exception("Error migrating legacy option '%s'", old_option)

    def __cancel_flush_timer(self):
        """Invalidate and stop any pending delayed flush timer."""
        self._flush_generation += 1
        timer = self._flush_timer
        self._flush_timer = None
        if timer is not None:
            timer.cancel()

    def __flush_after_delay(self, generation):
        """Timer callback that flushes if the timer is still current."""
        with self._flush_lock:
            if generation != self._flush_generation:
                return
            self._flush_timer = None
            self.__flush_locked()

    def __schedule_flush(self):
        """Mark configuration dirty and schedule a delayed flush."""
        with self._flush_lock:
            self._dirty = True
            self._flush_generation += 1
            generation = self._flush_generation
            if self._flush_timer is not None:
                self._flush_timer.cancel()
            self._flush_timer = threading.Timer(
                FLUSH_DELAY_SECS, self.__flush_after_delay, args=(generation,))
            self._flush_timer.daemon = True
            self._flush_timer.start()

    def __flush(self, force=False):
        """Acquire the lock and flush to disk."""
        with self._flush_lock:
            self.__flush_locked(force=force)

    def __flush_locked(self, force=False):
        """Write configuration to disk while holding the flush lock."""
        if not force and not self._dirty:
            return
        if self._keep_file:
            # restore() could not read or back up the existing settings.
            return
        if self._paused:
            # Another instance may own the file, see pause_saving()
            return
        if not self.purged:
            self.__purge()
        self.__sort()

        try:
            if not os.path.exists(bleachbit.options_dir):
                _check_config_path(bleachbit.options_dir)
                General.makedirs(bleachbit.options_dir)
            _write_config_file(self.config, bleachbit.options_file)
        except (OSError, IOError, PermissionError) as e:
            # Log instead of raising so a failed save never blocks quitting
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                logger.error(
                    _("Disk was full when writing configuration to file: %s"), bleachbit.options_file)
            elif e.errno == errno.EACCES:
                logger.error(
                    _("Permission denied when writing configuration to file: %s"), bleachbit.options_file)
            else:
                logger.error("Error writing configuration to file %s: %s",
                             bleachbit.options_file, e)
        else:
            self._dirty = False

    def __sort(self):
        """Sort sections and their keys so the file is easy to read

        ConfigParser writes in insertion order, so reorder its sections
        in place instead of building a copy, which would flatten any
        [DEFAULT] section.
        """
        # ConfigParser has no public API for reordering sections.
        # pylint: disable-next=protected-access
        sections = self.config._sections
        for section_name in sorted(sections, key=_section_sort_key):
            section = sections.pop(section_name)
            for option in sorted(section, key=_option_sort_key):
                section[option] = section.pop(option)
            sections[section_name] = section

    def __apply_defaults(self):
        """Store the default value of every preference not already set

        This way the file shows all preferences, not only the ones the
        user has changed.
        """
        changed = False
        for option, meta in OPTION_DEFAULTS.items():
            if not _platform_allows(meta):
                continue
            if self.config.has_option('bleachbit', option):
                continue
            self.config.set('bleachbit', option, str(meta['value']))
            changed = True
        if changed:
            self.__schedule_flush()

    def __purge(self):
        """Clear out obsolete data"""
        self.purged = True
        if not self.config.has_section('hashpath'):
            return
        for option in self.config.options('hashpath'):
            pathname = option
            if IS_WINDOWS and _HASHPATH_DRIVE_RE.search(option):
                # restore colon lost because ConfigParser treats colon special
                # in keys
                pathname = pathname[0] + ':' + pathname[1:]
            exists = False
            try:
                exists = os.path.lexists(pathname)
            except Exception:
                # this deals with corrupt keys
                # https://www.bleachbit.org/forum/bleachbit-wont-launch-error-startup
                logger.error(
                    _("Error checking whether path exists: %s"), pathname)
            if not exists:
                # the file does not on exist, so forget it
                self.config.remove_option('hashpath', option)

    def __migrate_warning_preferences(self):
        """Recover warning preferences corrupted by legacy colon parsing.

        This fixes an issue introduced in version 6.0.0 and fixed for 6.0.2.
        See https://github.com/bleachbit/bleachbit/issues/2110
        """
        section = 'warnings'
        if not self.config.has_section(section):
            return
        with self._flush_lock:
            migrated = False
            for option in tuple(self.config.options(section)):
                if option not in ('cleaner', 'protected_path'):
                    continue
                value = self.config.get(section, option)
                if '=' not in value:
                    continue
                suffix, warning_value = value.rsplit('=', 1)
                suffix = suffix.strip()
                warning_value = warning_value.strip()
                if not suffix or \
                        warning_value.lower() not in self.config.BOOLEAN_STATES:
                    continue
                migrated_option = f'{option}:{suffix}'
                if not self.config.has_option(section, migrated_option):
                    self.config.set(section, migrated_option, warning_value)
                self.config.remove_option(section, option)
                migrated = True
            # Protected paths used to be stored raw instead of hashed
            for option in tuple(self.config.options(section)):
                if not option.startswith(_PROTECTED_PATH_PREFIX):
                    continue
                pathname = option[len(_PROTECTED_PATH_PREFIX):]
                if _SHA256_HEX_RE.fullmatch(pathname):
                    continue
                value = self.config.get(section, option)
                if '=' in value:
                    # A raw key was split at its first '='
                    rest, last = value.rsplit('=', 1)
                    if last.strip().lower() in self.config.BOOLEAN_STATES:
                        pathname += '=' + rest.rstrip()
                        value = last.strip()
                hashed_option = protected_path_warning_key(pathname)
                if not self.config.has_option(section, hashed_option):
                    self.config.set(section, hashed_option, value)
                self.config.remove_option(section, option)
                migrated = True
            if migrated:
                self.__schedule_flush()

    def __auto_preserve_languages(self):
        """Automatically preserve the active language"""
        active_lang = bleachbit.Language.get_active_language_code()
        for lang_id in set([active_lang.split('_')[0], 'en']):
            # TRANSLATORS: %s is a ISO language code of two or three letters.
            # "Preserving" means the language's localization files will be
            # kept and not deleted when cleaning.
            logger.info(_("Automatically preserving language %s."), lang_id)
            self.set_language(lang_id, True)

    def has_option(self, option, section='bleachbit'):
        """Check if option is set"""
        return self.config.has_option(section, option)

    def has_override(self, option, section='bleachbit'):
        """Check if option is overridden"""
        return (section, option) in self.overrides

    def get(self, option, section='bleachbit'):
        """Retrieve a general option"""
        if not IS_WINDOWS and 'update_winapp2' == option:
            return False
        if section == 'bleachbit' and option == 'debug':
            from bleachbit.Log import is_debugging_enabled_via_cli
            if is_debugging_enabled_via_cli():
                # command line overrides stored configuration
                return True
        override_key = (section, option)
        if override_key in self.overrides:
            return self.overrides[override_key]
        if section == 'hashpath' and len(option) > 1 and option[1] == ':':
            option = option[0] + option[2:]
        if self.config.has_option(section, option):
            try:
                if option in boolean_keys:
                    return self.config.getboolean(section, option)
                if option in int_keys:
                    return self.config.getint(section, option)
                return self.config.get(section, option)
            except ValueError:
                # The GUI removes invalid values only after reading some options
                self.__warn_invalid(section, option)

        if section == 'bleachbit':
            default = _get_default_value(option)
            if default is not None:
                return default

        return None

    def __warn_invalid(self, section, option):
        """Log an invalid value once"""
        if (section, option) not in self._invalid_logged:
            self._invalid_logged.add((section, option))
            logger.warning('Ignoring invalid value of option %s', option)

    def get_hashpath(self, pathname):
        """Recall the hash for a file"""
        return self.get(path_to_option(pathname), 'hashpath')

    def get_language(self, langid):
        """Retrieve value for whether to preserve the language"""
        if not self.config.has_section('preserve_languages'):
            self.__auto_preserve_languages()
        if not self.config.has_option('preserve_languages', langid):
            return False
        try:
            return self.config.getboolean('preserve_languages', langid)
        except ValueError:
            # get_languages() keeps every listed language
            self.__warn_invalid('preserve_languages', langid)
            return True

    def get_languages(self):
        """Return a list of all selected languages"""
        if not self.config.has_section('preserve_languages'):
            self.__auto_preserve_languages()
        return self.config.options('preserve_languages')

    def get_list(self, option):
        """Return an option which is a list data type"""
        section = f"list/{option}"
        if not self.config.has_section(section):
            return None
        return [
            _unquote_path(self.config.get(section, opt))
            for opt in sorted(self.config.options(section), key=_option_index)
        ]

    def get_paths(self, section):
        """Abstracts get_whitelist_paths and get_custom_paths"""
        if not self.config.has_section(section):
            return []
        cached = self._paths_cache.get(section)
        if cached is not None:
            return list(cached)
        myoptions = []
        for opt in sorted(self.config.options(section), key=_option_index):
            pos = opt.find('_')
            if -1 == pos:
                continue
            myoptions.append(opt[0:pos])
        values = []
        for opt in sorted(set(myoptions), key=_option_index):
            p_type = self.config.get(section, opt + '_type')
            p_path = _unquote_path(self.config.get(section, opt + '_path'))
            if not os.path.isabs(p_path):
                # The GUI only writes absolute paths; a hand-edited one
                # could also be a legacy value starting with a quote
                logger.warning('Ignoring relative path in [%s]: %r',
                               section, p_path)
                continue
            values.append((p_type, p_path))
        self._paths_cache[section] = values
        return list(values)

    def get_whitelist_paths(self):
        """Return the keep list (formerly whitelist) of paths

        Returns a list of tuples (type, path) where type is 'file' or 'folder'
        """
        return self.get_paths("whitelist/paths")

    def get_custom_paths(self):
        """Return list of custom paths

        Returns a list of tuples (type, path) where type is 'file' or 'folder'
        """
        return self.get_paths("custom/paths")

    def get_warning_preference(self, key):
        """Return whether a specific warning is already confirmed."""
        section = "warnings"
        key = _warning_key(key)
        if not self.config.has_section(section):
            return False
        if not self.config.has_option(section, key):
            return False
        try:
            return self.config.getboolean(section, key)
        except ValueError:
            logger.exception("Error reading warning preference for %s", key)
            return False

    def remember_warning_preference(self, key):
        """Persist that a specific warning was confirmed once."""
        section = "warnings"
        key = _warning_key(key)
        with self._flush_lock:
            if not self.config.has_section(section):
                self.config.add_section(section)
            self.config.set(section, key, 'True')
            self.__schedule_flush()

    def clear_warning_preferences(self):
        """Clear all saved warning confirmations."""
        section = "warnings"
        with self._flush_lock:
            if self.config.has_section(section):
                self.config.remove_section(section)
                self.__schedule_flush()

    def get_tree(self, parent, child):
        """Retrieve an option for the tree view.

        Args:
            parent: The cleaner ID (e.g., 'system', 'firefox')
            child: The option ID within the cleaner (e.g., 'cache'), or None for the cleaner itself

        Returns:
            bool: True if the option is enabled, False otherwise
        """
        option = parent
        if child is not None:
            option += "." + child

        if not self.config.has_option('tree', option):
            return False
        try:
            return self.config.getboolean('tree', option)
        except Exception:
            # in case of corrupt configuration (Launchpad #799130)
            logger.exception('Error in get_tree()')
            return False

    def __is_valid(self, key):
        """Return whether a general option is unset or parses"""
        if not self.config.has_option('bleachbit', key):
            return True
        try:
            if key in boolean_keys:
                self.config.getboolean('bleachbit', key)
            else:
                self.config.getint('bleachbit', key)
        except ValueError:
            return False
        return True

    def remove_invalid_values(self):
        """Remove the general options get() cannot parse and return them"""
        invalid = []
        with self._flush_lock:
            for key in sorted(boolean_keys | int_keys):
                if self.__is_valid(key):
                    continue
                self.config.remove_option('bleachbit', key)
                # a hand-edited [DEFAULT] value shows through once the
                # section's own value is gone
                if not self.__is_valid(key):
                    self.config.remove_option(
                        self.config.default_section, key)
                invalid.append(key)
            if invalid:
                self.__schedule_flush()
        return invalid

    def reset_overrides(self):
        """Clear all overrides"""
        self.overrides.clear()

    def reset(self):
        """Move an unreadable configuration aside and restore defaults

        The old file is renamed rather than deleted, so its contents can
        be recovered manually. A missing file needs no move. Raises
        OSError when the path is unsafe or the file cannot be moved aside.

        Returns the backup path, or None when there was nothing to move.
        """
        _check_config_path(bleachbit.options_file)
        bad_file = None
        if os.path.lexists(bleachbit.options_file):
            bad_file = _free_bad_path(bleachbit.options_file)
            os.replace(bleachbit.options_file, bad_file)
            logger.info('Moved configuration file to %s', bad_file)
        self.restore()
        return bad_file

    def restore(self):
        """Restore saved options from disk

        Abandons any changes not written to disk.
        """
        with self._flush_lock:
            self.__cancel_flush_timer()
            self._dirty = False
            self._keep_file = False
            self._paths_cache.clear()
            self._invalid_logged.clear()
            # Reading configuration merges with existing data,
            # so clear it first.
            for section in self.config.sections():
                self.config.remove_section(section)
            self.read_error = None
            # Before reading, so a change during it is not missed
            self._read_stamp = _file_stamp(bleachbit.options_file)
            try:
                with _open_config_read(bleachbit.options_file) as _file:
                    self.config.read_file(_file, bleachbit.options_file)
            except FileNotFoundError:
                if not bleachbit.options_file.startswith('/tmp'):
                    logger.debug("Configuration file does not exist yet: %s",
                                 bleachbit.options_file)
            except Exception as e:
                # Cleaning with the defaults would ignore the keep list.
                # The unreadable file stays in place, so each start fails
                # closed again instead of silently resetting the settings.
                self.read_error = str(e)
                self._keep_file = True
                logger.exception("Error reading application's configuration")
            if not self.config.has_section("bleachbit"):
                self.config.add_section("bleachbit")
            if not self.config.has_section("hashpath"):
                self.config.add_section("hashpath")
            self.__apply_defaults()
            self.__migrate_warning_preferences()
            if not self.config.has_section("list/shred_drives"):
                from bleachbit.FileUtilities import guess_overwrite_paths
                try:
                    self.set_list('shred_drives', guess_overwrite_paths())
                except Exception:
                    logger.exception(
                        _("Error when setting the default drives to shred."))
            # BleachBit upgrade or first start ever
            if not self.config.has_option('bleachbit', 'version') or \
                    self.get('version') != bleachbit.APP_VERSION:
                if self.config.has_option('bleachbit', 'version'):
                    self.old_version = self.get('version')
                self.set('first_start', True)

            # set version
            self.set("version", bleachbit.APP_VERSION)

    def pause_saving(self):
        """Save nothing, even at exit, until resume_saving()

        For startup, while another instance may still save its settings.
        """
        with self._flush_lock:
            self._paused = True

    def resume_saving(self):
        """Allow saving again, after reading what another instance saved"""
        with self._flush_lock:
            self._paused = False
            if _file_stamp(bleachbit.options_file) != self._read_stamp:
                logger.debug(
                    'Settings changed during startup, reading them again')
                self.restore()
            elif self._dirty:
                # The timer may have fired during the pause
                self.__schedule_flush()

    def set(self, key, value, section='bleachbit'):
        """Set a general option"""
        assert isinstance(key, str), f"key must be a string: {key}"
        assert isinstance(section, str), f"section must be a string: {section}"
        _check_key(key)
        override_key = (section, key)
        if override_key not in self.overrides:
            value = str(value)
            with self._flush_lock:
                if self.config.has_option(section, key) and self.config.get(section, key) == value:
                    return
                self.config.set(section, key, value)
                self.__schedule_flush()

    def commit(self):
        """Cancel times and write changes"""
        with self._flush_lock:
            self.__cancel_flush_timer()
            self.__flush(force=True)

    def cancel_pending_flush(self):
        """Cancel any pending delayed flush and clear the dirty flag.

        Unlike close(), this does not mark the options object as closed,
        so it can be called repeatedly (e.g. between test classes that
        share a single Options singleton).
        """
        with self._flush_lock:
            self.__cancel_flush_timer()
            self._dirty = False

    def close(self):
        """Cancel times and write changes"""
        with self._flush_lock:
            if self._closed:
                return
            self._closed = True
            atexit.unregister(self._atexit_close)
            self.__cancel_flush_timer()
            self.__flush(force=False)

    def set_hashpath(self, pathname, hashvalue):
        """Remember the hash of a path"""
        option = path_to_option(pathname)
        if _INVALID_KEY.search(option):
            # ConfigParser cannot read such a key back unchanged, and one
            # odd file name must not stop the other cleaners from loading
            logger.warning("Cannot remember the hash of this path: %r",
                           pathname)
            return
        self.set(option, hashvalue, 'hashpath')

    def set_list(self, key, values):
        """Set a value which is a list data type"""
        assert isinstance(key, str), f"key must be a string: {key}"
        section = f"list/{key}"
        with self._flush_lock:
            # Remove existing section first to clear old values
            # before writing new ones.
            if self.config.has_section(section):
                self.config.remove_section(section)
            self.config.add_section(section)
            for counter, value in enumerate(values):
                # The shred drives are paths too
                self.config.set(section, str(counter), _quote_path(value))
            self.__schedule_flush()

    def __set_paths(self, section, values):
        """Abstracts set_whitelist_paths and set_custom_paths

        @param values: list of tuples containing (path_type, path)
            where path_type is either 'file' or 'folder'
        """
        with self._flush_lock:
            # Remove existing section first to clear old values
            # before writing new ones.
            if self.config.has_section(section):
                self.config.remove_section(section)
            self.config.add_section(section)
            for counter, (path_type, path) in enumerate(values):
                assert path_type in ('file', 'folder')
                self.config.set(section, str(counter) + '_type', path_type)
                self.config.set(section, str(counter) + '_path',
                                _quote_path(path))
            self._paths_cache.pop(section, None)
            self.__schedule_flush()

    def set_whitelist_paths(self, values):
        """Save the keep list (formerly whitelist)"""
        self.__set_paths("whitelist/paths", values)

    def set_custom_paths(self, values):
        """Save the custom paths"""
        self.__set_paths("custom/paths", values)

    def set_language(self, langid, value):
        """Set the value for a locale (whether to preserve it)"""
        if _INVALID_KEY.search(langid):
            logger.warning("Cannot remember the language: %r", langid)
            return
        with self._flush_lock:
            if not self.config.has_section('preserve_languages'):
                self.config.add_section('preserve_languages')
            if self.config.has_option('preserve_languages', langid) and not value:
                self.config.remove_option('preserve_languages', langid)
            else:
                self.config.set('preserve_languages', langid, str(value))
            self.__schedule_flush()

    def set_tree(self, parent, child, value):
        """Set an option for the tree view.  The child may be None."""
        with self._flush_lock:
            if not self.config.has_section("tree"):
                self.config.add_section("tree")
            option = parent
            if child is not None:
                option = option + "." + child
            _check_key(option)
            if self.config.has_option('tree', option) and not value:
                self.config.remove_option('tree', option)
            else:
                self.config.set('tree', option, str(value))
            self.__schedule_flush()

    def toggle(self, key):
        """Toggle a boolean key"""
        self.set(key, not self.get(key))

    def set_override(self, key, value, section='bleachbit'):
        """Set a CLI override that will never be written to disk"""
        override_key = (section, key)
        self.overrides[override_key] = value


options = Options()
