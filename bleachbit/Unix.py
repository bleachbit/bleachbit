# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Integration specific to Unix-like operating systems
"""

import configparser
import errno
import glob
import logging
import os
import platform
import posixpath
import re
import shlex
import stat
import subprocess

import bleachbit
from bleachbit import FileUtilities, General, IS_MAC, IS_POSIX
from bleachbit.FileUtilities import children_below, exe_exists
from bleachbit.Language import get_text as _, native_locale_names, \
    LocaleCode
from bleachbit.VFS import RealVFS

logger = logging.getLogger(__name__)

# Cache for snapd_is_active() to avoid repeated systemctl calls.
_snapd_is_active_cache = None

JOURNALD_REGEX = r'^Vacuuming done, freed ([\d.]+[BKMGT]?) of archived journals (on disk|from [\w/]+).$'

_real_vfs = RealVFS()


class LocaleCleanerPath:
    """This represents a path with either a specific folder name or a folder name pattern.
    It also may contain several compiled regex patterns for localization items (folders or files)
    and additional LocaleCleanerPaths that get traversed when asked to supply a list of localization
    items"""

    def __init__(self, location, vfs=None):
        if location is None:
            raise RuntimeError("location is none")
        self.pattern = location
        self.children = []
        self._vfs = vfs

    def _get_vfs(self):
        return self._vfs if self._vfs is not None else _real_vfs

    def add_child(self, child):
        """Adds a child LocaleCleanerPath"""
        # child is the same class, so _vfs is not foreign.
        # pylint: disable-next=protected-access
        if isinstance(child, LocaleCleanerPath) and child._vfs is None:
            # pylint: disable-next=protected-access
            child._vfs = self._vfs
        self.children.append(child)
        return child

    def add_path_filter(self, pre, post):
        r"""Adds a filter consisting of a prefix and a postfix
        (e.g. 'foobar_' and '\.qm' to match 'foobar_en_US.utf-8.qm)"""
        try:
            regex = re.compile('^' + pre + Locales.localepattern + post + '$')
        except Exception as errormsg:
            raise RuntimeError(
                f"Malformed regex '{pre}' or '{post}': {errormsg}") from errormsg
        self.add_child(regex)

    def _listdir(self, path):
        """List a directory, treating one that cannot be read as empty"""
        try:
            return self._get_vfs().listdir(path)
        except OSError:
            # Such as /usr/share/empty.sshd, which is mode 0711
            return []

    def get_subpaths(self, basepath):
        """Returns direct subpaths for this object, i.e. either the named subfolder or all
        subfolders matching the pattern"""
        vfs = self._get_vfs()
        if isinstance(self.pattern, re.Pattern):
            names = self._listdir(basepath)
            # posixpath is easy way to test also from Windows.
            return (posixpath.join(basepath, p) for p in names
                    if self.pattern.match(p) and vfs.isdir(posixpath.join(basepath, p)))
        path = posixpath.join(basepath, self.pattern)
        return [path] if vfs.isdir(path) else []

    def get_localizations(self, basepath):
        """Returns all localization items for this object and all descendant objects"""
        for path in self.get_subpaths(basepath):
            for child in self.children:
                if isinstance(child, LocaleCleanerPath):
                    yield from child.get_localizations(path)
                elif isinstance(child, re.Pattern):
                    for element in self._listdir(path):
                        match = child.match(element)
                        if match is not None:
                            yield (match.group('locale'),
                                   match.group('specifier'),
                                   posixpath.join(path, element))


class Locales:
    """Find languages and localization files"""

    # The regular expression to match locale strings and extract the langcode.
    # See test_locale_regex() in tests/TestUnix.py for examples
    # This doesn't match all possible valid locale strings to avoid
    # matching filenames you might want to keep, e.g. the regex
    # to match jp.eucJP might also match jp.importantfileextension
    localepattern =\
        r'(?P<locale>[a-z]{2,3})' \
        r'(?P<specifier>[_-][A-Z]{2,4})?(?:\.[\w]+[\d-]+|@\w+)?' \
        r'(?P<encoding>[-._](?:(?:ISO|iso|UTF|utf|us-ascii)[\d-]+|(?:euc|EUC)[A-Z]+))?'

    def __init__(self, vfs=None):
        self._paths = LocaleCleanerPath(location='/', vfs=vfs)

    def add_xml(self, xml_node, parent=None):
        """Parses the xml data and adds nodes to the LocaleCleanerPath-tree"""

        if parent is None:
            parent = self._paths
        if xml_node.ELEMENT_NODE != xml_node.nodeType:
            return

        # if a pattern is supplied, we recurse into all matching subdirectories
        if 'regexfilter' == xml_node.nodeName:
            pre = xml_node.getAttribute('prefix') or ''
            post = xml_node.getAttribute('postfix') or ''
            parent.add_path_filter(pre, post)
        elif 'path' == xml_node.nodeName:
            if xml_node.hasAttribute('directoryregex'):
                pattern = xml_node.getAttribute('directoryregex')
                if '/' in pattern:
                    raise RuntimeError(
                        'directoryregex may not contain slashes.')
                pattern = re.compile(pattern)
                parent = parent.add_child(LocaleCleanerPath(pattern))

            # a combination of directoryregex and filter could be too much
            else:
                if xml_node.hasAttribute("location"):
                    # if there's a filter attribute, it should apply to this path
                    parent = parent.add_child(LocaleCleanerPath(
                        xml_node.getAttribute('location')))

                if xml_node.hasAttribute('filter'):
                    userfilter = xml_node.getAttribute('filter')
                    if 1 != userfilter.count('*'):
                        raise RuntimeError(
                            f"Filter string '{userfilter}' must contain the placeholder * exactly once")

                    # we can't use re.escape, because it escapes too much
                    (pre, post) = (re.sub(r'([\[\]()^$.])', r'\\\1', p)
                                   for p in userfilter.split('*'))
                    parent.add_path_filter(pre, post)
        else:
            raise RuntimeError(
                f"Invalid node '{xml_node.nodeName}', expected '<path>' or '<regexfilter>'")

        # handle child nodes
        for child_xml in xml_node.childNodes:
            self.add_xml(child_xml, parent)

    def localization_paths(self, locales_to_keep):
        """Returns all localization items matching the previously added xml configuration"""
        purgeable_locales = get_purgeable_locales(locales_to_keep)
        # Overlapping rules, e.g. for Qt translations, can match a path twice
        seen = set()

        for (locale, specifier, path) in self._paths.get_localizations('/'):
            specific = locale + (specifier or '')
            if specific in purgeable_locales or \
                    (locale in purgeable_locales and specific not in locales_to_keep):
                if path not in seen:
                    seen.add(path)
                    yield path


# A desktop session has these in its PATH, but cron and sudo may not
_LAUNCHER_EXE_DIRS = ('/usr/local/bin', '/usr/bin', '/bin', '/usr/games',
                      '/usr/local/games', '/snap/bin', '~/.local/bin')


def _launcher_exe_exists(exe):
    """Whether a desktop session would find the executable"""
    if FileUtilities.exe_exists(exe):
        return True
    return not os.path.isabs(exe) and any(
        os.path.exists(os.path.join(os.path.expanduser(dirname), exe))
        for dirname in _LAUNCHER_EXE_DIRS)


def _is_broken_xdg_desktop_application(config, desktop_pathname):
    """Returns whether application .desktop file is critically broken

    This function tests only .desktop files with Type=Application.
    """
    if not config.has_option('Desktop Entry', 'Exec'):
        # Started over D-Bus, so Exec is optional
        if config.has_option('Desktop Entry', 'DBusActivatable') and \
                config.get('Desktop Entry', 'DBusActivatable').strip().lower() == 'true':
            return False
        logger.info(
            "is_broken_xdg_menu: missing required option 'Exec' in '%s'", desktop_pathname)
        return True
    # A backslash is escaped once as a string and again as an argument
    exec_val = config.get('Desktop Entry', 'Exec').replace('\\\\', '\\')
    try:
        exec_parts = shlex.split(exec_val)
    except ValueError as e:
        # Malformed quoting in the Exec value. Per the XDG Desktop Entry
        # spec this is undefined behavior; be conservative and keep the
        # file rather than risk deleting a working launcher.
        logger.warning(
            "is_broken_xdg_menu: cannot parse 'Exec' key (%s) in '%s'", e, desktop_pathname)
        return False
    if not exec_parts:
        logger.info(
            "is_broken_xdg_menu: empty 'Exec' value in '%s'", desktop_pathname)
        return True
    exe = exec_parts[0]
    if not os.path.isabs(exe) and not os.environ.get('PATH'):
        raise RuntimeError(
            f"Cannot find executable '{exe}' because PATH environment variable is not set")
    if not _launcher_exe_exists(exe):
        logger.info(
            "is_broken_xdg_menu: executable '%s' does not exist in '%s'", exe, desktop_pathname)
        return True
    if 'env' == exe:
        # Wine v1.0 creates .desktop files like this
        # Exec=env WINEPREFIX="/home/z/.wine" wine "C:\\Program
        # Files\\foo\\foo.exe"
        execs = list(exec_parts)
        wineprefix = None
        del execs[0]
        if execs and execs[0].startswith('-'):
            # env options like -u VAR: keep it rather than guess the command
            return False
        while execs and execs[0].find("=") >= 0:
            (name, value) = execs[0].split("=", 1)
            if name == 'WINEPREFIX':
                wineprefix = value
            del execs[0]
        if not execs:
            # env with only assignments, no command; keep the launcher
            return False
        if not _launcher_exe_exists(execs[0]):
            logger.info(
                "is_broken_xdg_menu: executable '%s' does not exist in '%s'", execs[0], desktop_pathname)
            return True
        # check the Windows executable exists
        # Only C: is inside the prefix; other drives may be unmounted media
        if wineprefix and len(execs) > 1 and re.match(r'[Cc]:[\\/]', execs[1]):
            windows_exe = wine_to_linux_path(wineprefix, execs[1])
            if not os.path.exists(windows_exe):
                logger.info("is_broken_xdg_menu: Windows executable '%s' does not exist in '%s'",
                            windows_exe, desktop_pathname)
                return True
    return False


def find_available_locales():
    """Returns a list of available locales using locale -a"""
    try:
        rc, stdout, stderr = General.run_external(
            [General.resolve_exe('locale'), '-a'])
    except OSError as e:
        # musl systems may have no locale utility
        logger.warning("Failed to get available locales: %s", e)
        return []
    if rc == 0:
        return stdout.strip().split('\n')

    logger.warning("Failed to get available locales: %s", stderr)
    return []


def find_best_locale(user_locale):
    """Find closest match to available locales, preferring UTF-8

    BleachBit's code and .po files are UTF-8 and GTK 3 requires UTF-8
    for display strings, so a non-UTF-8 locale is returned only when
    UTF-8 is not available.
    """
    assert isinstance(user_locale, str)
    req = LocaleCode(user_locale)
    if not req.raw:
        return 'C'
    if req.is_special:
        return req.raw
    available_raw = find_available_locales()
    available = [LocaleCode(a) for a in available_raw]

    # Exact match if already UTF-8.
    if req.is_utf8 and req.raw in available_raw:
        return req.raw

    # Prefer current system locale if compatible and UTF-8
    # (e.g., system is 'es_MX.UTF-8' when requesting 'es').
    # Import here for mock patch.
    import locale
    lang, codeset = locale.getlocale()
    if lang and codeset and lang.startswith(req.normalized) and \
            codeset.replace('-', '').replace('_', '').lower() == 'utf8':
        return '.'.join((lang, codeset))

    # Otherwise search installed locales for UTF-8 (e.g., 'es_ES.utf8').
    for avail in available:
        if avail.normalized.startswith(req.normalized) and avail.is_utf8:
            return avail.raw

    # Fall back to exact non-UTF-8 match (e.g., 'de_DE@euro').
    for candidate in (req.raw, req.normalized):
        if candidate in available_raw:
            return candidate

    # Fall back to any installed match (e.g., 'en_US.iso88591').
    for avail in available:
        if avail.normalized.startswith(req.normalized):
            return avail.raw

    return 'C'


def get_distribution_name_version_platform_freedesktop():
    """Returns the name and version of the distribution using
    platform.freedesktop_os_release()

    Example return value: 'ubuntu 24.10' or None

    Python 3.10 added platform.freedesktop_os_release().
    """
    if hasattr(platform, 'freedesktop_os_release'):
        try:
            release = platform.freedesktop_os_release()
        except FileNotFoundError:
            return None
        dist_id = release.get('ID')
        # Arch Linux omits VERSION_ID, so fall back to BUILD_ID.
        # Ubuntu has VERSION_ID but not BUILD_ID.
        dist_version_id = release.get('VERSION_ID') or release.get('BUILD_ID')
        if dist_id and dist_version_id:
            return f"{dist_id} {dist_version_id}"
    return None


def get_distribution_name_version_distro():
    """Returns the name and version of the distribution using the distro
    package

    Example return value: 'ubuntu 24.10' or None

    distro is a third-party package recommended here:
    https://docs.python.org/3.7/library/platform.html
    """
    try:
        # Import here in case of ImportError.
        import distro
        # example 'ubuntu 24.10'
        # Arch Linux returns id='arch' and version=''.
        dist_version = distro.version()
        if dist_version:
            return distro.id() + ' ' + dist_version
    except ImportError:
        return None
    return None


def get_distribution_name_version_os_release():
    """Returns the name and version of the distribution using /etc/os-release

    Example return value: 'ubuntu 24.10' or None
    """
    if not os.path.exists('/etc/os-release'):
        return None
    try:
        with open('/etc/os-release', 'r', encoding='utf-8') as f:
            os_release = {}
            for line in f:
                if '=' in line:
                    key, value = line.rstrip().split('=', 1)
                    os_release[key] = value.strip('"\'')
    except Exception as e:
        logger.debug("Error reading /etc/os-release: %s", e)
        return None
    if 'ID' in os_release:
        dist_name = os_release['ID']
        # ArchLinux has BUILD_ID='rolling' but not VERSION_ID.
        # Ubuntu has VERSION_ID like '26.04' but does not have BUILD_ID.
        dist_version = os_release.get(
            'VERSION_ID') or os_release.get('BUILD_ID')
        if dist_version:
            return f"{dist_name} {dist_version}"
    return None


def get_distribution_name_version():
    """Returns the name and version of the distribution

    Depending on system capabilities, return value may be:
    * 'ubuntu 24.10'
    * 'Linux 6.12.3'
    * 'Linux'

    Python 3.7 had platform.linux_distribution(), but it
    was removed in Python 3.8.
    """
    for get_dist in (get_distribution_name_version_platform_freedesktop,
                     get_distribution_name_version_distro,
                     get_distribution_name_version_os_release):
        if ret := get_dist():
            return ret
    for name, get_release in (('platform.release()', platform.release),
                              ('os.uname()', lambda: os.uname().release)):
        try:
            # example '6.12.3-061203-generic'
            linux_version = get_release().split('-')[0]
            return f"Linux {linux_version}"
        except Exception as e:
            logger.debug("Error calling %s: %s", name, e)
    return "Linux"


def get_mount_points():
    """Return read-write mount points that may have trash"""
    try:
        import psutil
    except ImportError:
        logger.warning('install psutil for better trash detection')
        return []
    mount_points = []
    try:
        for partition in psutil.disk_partitions():
            mountpoint = partition.mountpoint
            if re.match(r'^/(proc|sys|dev|run|boot)(/|$)', mountpoint):
                continue
            if 'ro' in partition.opts.split(','):
                continue
            mount_points.append(mountpoint)
    except (OSError, psutil.Error) as e:
        logger.warning("Error getting mount points: %s", e)
    return mount_points


def get_purgeable_locales(locales_to_keep):
    """Returns all locales to be purged"""
    if not locales_to_keep:
        raise RuntimeError('Found no locales to keep')

    assert isinstance(locales_to_keep, list)

    # Start with all locales as potentially purgeable
    purgeable_locales = set(native_locale_names.keys())

    # Remove the locales we want to keep
    for keep in locales_to_keep:
        keep_loc = LocaleCode(keep)
        purgeable_locales.discard(keep)
        # If keeping a variant (e.g. 'en_US'), also keep the base locale (e.g. 'en')
        if keep_loc.territory:
            purgeable_locales.discard(keep_loc.language)
        # If keeping a base locale (e.g. 'en'), also keep all its variants (e.g. 'en_US')
        else:
            purgeable_locales = {locale for locale in purgeable_locales
                                 if LocaleCode(locale).language != keep_loc.language}

    return frozenset(purgeable_locales)


def _is_own_dir(path, uid):
    """Return whether path is a directory owned by uid and not a link"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == uid


def get_trash_paths():
    """Iterate over all trash on POSIX systems"""
    # Import here to avoid a circular import.
    from bleachbit import Command
    # macOS-style flat trash. list_directories=True is required so that
    # a folder sent to Trash is itself removed after its contents are
    # deleted; with False, only files inside it are yielded and the now-
    # empty folder is left behind forever.
    dirname = os.path.expanduser("~/.Trash")
    top = bleachbit.FileUtilities.pin_home_top(dirname)
    if top is None:
        logger.info('not walking a link: %s', dirname)
    else:
        for filename, _st in children_below(dirname, list_directories=True,
                                            top=top):
            yield Command.Delete(filename, top=top)
    # Freedesktop trash spec directories
    # https://specifications.freedesktop.org/trash-spec/trashspec-1.0.html
    home_trash = os.path.join(
        os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share')),
        'Trash')
    fallback_trash = os.path.expanduser('~/.local/share/Trash')
    # (trash dir, top): no link below top is followed
    trash_dirs = [(home_trash, None)]
    if home_trash != fallback_trash:
        trash_dirs.append((fallback_trash, None))
    # Snap apps store trash under ~/snap/<app>/<revision>/.local/share/Trash
    snap_dir = os.path.expanduser("~/snap")
    for d in glob.glob(os.path.join(snap_dir, "*/*/.local/share/Trash")):
        # Do not follow revision symlinks. For example, current -> 238 would match twice.
        rev_dir = os.path.dirname(os.path.dirname(os.path.dirname(d)))
        if not os.path.islink(rev_dir):
            trash_dirs.append((d, snap_dir))
    # Per-mountpoint trash (method 1: .Trash/$uid, method 2: .Trash-$uid)
    uid = os.getuid()
    for mountpoint in get_mount_points():
        # The spec only allows a sticky .Trash that is not a link
        try:
            shared_mode = os.lstat(os.path.join(mountpoint, '.Trash')).st_mode
        except OSError:
            shared_mode = 0
        if stat.S_ISDIR(shared_mode) and shared_mode & stat.S_ISVTX:
            trash_dirs.append(
                (os.path.join(mountpoint, '.Trash', str(uid)), mountpoint))
        trash_dirs.append(
            (os.path.join(mountpoint, f'.Trash-{uid}'), mountpoint))
    # Deduplicate while preserving order
    seen = set()
    for trash_dir, top in trash_dirs:
        if top is None:
            # The user's own link is followed, root follows none
            top = bleachbit.FileUtilities.pin_home_top(trash_dir)
            if top is None:
                logger.info('not walking a link: %s', trash_dir)
                continue
        elif not _is_own_dir(trash_dir, uid):
            # A snap, another user or a removable disk may control it
            continue
        elif top == snap_dir:
            # The user's own link at ~/snap is followed, root follows none
            top = bleachbit.FileUtilities.pin_home_top(top)
            if top is None:
                logger.info('not walking a link: %s', snap_dir)
                continue
        else:
            # Others write below the mount point, so keep its identity
            top = bleachbit.FileUtilities.pin_top(top)
            if top is None:
                continue
        real_path = os.path.realpath(trash_dir)
        if real_path in seen:
            continue
        seen.add(real_path)
        for subdir in ('files', 'info', 'expunged'):
            dirname = os.path.join(trash_dir, subdir)
            for filename, _st in children_below(
                    dirname, list_directories=True, top=top):
                yield Command.Delete(filename, top=top)


def is_unregistered_mime(mimetype):
    """Returns True if the MIME type is known to be unregistered. If
    registered or unknown, conservatively returns False."""
    try:
        from bleachbit.GtkShim import Gio
        # GtkShim gives None, not ImportError, without a display or PyGObject
        if Gio is None:
            return False
        if 0 == len(Gio.app_info_get_all_for_type(mimetype)):
            return True
    except ImportError:
        logger.warning(
            'error calling gio.app_info_get_all_for_type(%s)', mimetype)
    return False


def is_broken_xdg_desktop(pathname):
    """Returns whether the given XDG .desktop file is critically broken.
    Reference: https://specifications.freedesktop.org/desktop-entry/latest/"""
    # A key or group may repeat: launchers use the last value
    config = configparser.RawConfigParser(strict=False)
    # read() would hide whether the file failed to open or to read, so open
    # it here, with the same locale encoding read() uses.
    opened = False
    try:
        # pylint: disable-next=unspecified-encoding
        with open(pathname, encoding=None) as fp:
            opened = True
            config.read_file(fp, source=pathname)
    except UnicodeDecodeError:
        logger.info(
            "is_broken_xdg_menu: cannot decode file: '%s'", pathname)
        return True
    except (configparser.Error) as e:
        logger.info(
            "is_broken_xdg_menu: %s: '%s'", e, pathname)
        return True
    except OSError as e:
        if not opened:
            logger.info(
                "is_broken_xdg_menu: cannot read file: '%s'", pathname)
            # Only path and permission errors identify an unusable launcher.
            # Resource exhaustion or a temporary I/O failure can affect any file.
            return e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP,
                               errno.EISDIR, errno.EACCES, errno.EPERM)
        # An I/O error stopped reading part way, so the entry may be
        # incomplete, and before Python 3.11 its values are still lists.
        # Do not report a file broken because reading failed.
        return False
    if not config.has_section('Desktop Entry'):
        logger.info(
            "is_broken_xdg_menu: missing required section 'Desktop Entry': '%s'", pathname)
        return True
    # Hidden=true hides a system entry, so it may omit the other keys
    if config.has_option('Desktop Entry', 'Hidden') and \
            config.get('Desktop Entry', 'Hidden').strip().lower() == 'true':
        return False
    if not config.has_option('Desktop Entry', 'Type'):
        logger.info(
            "is_broken_xdg_menu: missing required option 'Type': '%s'", pathname)
        return True
    if not config.has_option('Desktop Entry', 'Name'):
        logger.info(
            "is_broken_xdg_menu: missing required option 'Name': '%s'", pathname)
        return True
    file_type = config.get('Desktop Entry', 'Type').strip().lower()
    if 'link' == file_type:
        if not config.has_option('Desktop Entry', 'URL') and \
                not config.has_option('Desktop Entry', 'URL[$e]'):
            logger.info(
                "is_broken_xdg_menu: missing required option 'URL': '%s'", pathname)
            return True
        return False
    if 'mimetype' == file_type:
        if not config.has_option('Desktop Entry', 'MimeType'):
            logger.info(
                "is_broken_xdg_menu: missing required option 'MimeType': '%s'", pathname)
            return True
        mimetype = config.get('Desktop Entry', 'MimeType').strip().lower()
        if is_unregistered_mime(mimetype):
            logger.info(
                "is_broken_xdg_menu: MimeType '%s' not registered '%s'", mimetype, pathname)
            return True
        return False
    if 'application' == file_type:
        return _is_broken_xdg_desktop_application(config, pathname)
    logger.warning("unhandled type '%s': file '%s'", file_type, pathname)
    return False


def rotated_logs():
    """Yield a list of rotated (i.e., old) logs in /var/log/

    See:
    https://bugs.launchpad.net/bleachbit/+bug/367575
    https://github.com/bleachbit/bleachbit/issues/1744
    """
    keep_lists = [re.compile(r'/var/log/(removed_)?(packages|scripts)'),
                  re.compile(r'\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}'),
                  # MySQL and MariaDB binary logs, such as mysql-bin.000003
                  re.compile(r'\.\d{6}$')]
    # Anchored so live logs like Xorg.0.log and php8.1-fpm.log are kept
    positive_re = re.compile(
        r'(\.(\d+|bz2|gz|lz4|xz|zst|old)|-\d{8}(\d{2})?)$')

    # Daemons own their own /var/log subdirectories, so walk and delete
    # through descriptors like the tmp cleaner: see Cleaner.System
    for path, st in bleachbit.FileUtilities.children_below('/var/log'):
        # A link named like a rotated log may lead to a live directory
        if stat.S_ISLNK(st.st_mode) or \
                bleachbit.FileUtilities.whitelisted(path):
            continue

        # On macOS, skip a path only if its parent dir exists and we
        # truly lack write access (a missing parent must not count as
        # 'no permission', since os.access() returns False for both).
        parent_dir = os.path.dirname(path)
        if IS_MAC and os.path.isdir(parent_dir) and not os.access(parent_dir, os.W_OK):
            continue

        if any(keep_list.search(path) for keep_list in keep_lists):
            continue
        if positive_re.search(path):
            yield path


def _orphaned_framework_version_names(versions_fd, versions_dir):
    """Find sibling directories other than the one named by Current."""
    try:
        target = os.readlink('Current', dir_fd=versions_fd).rstrip(os.sep)
        parent, current_name = os.path.split(target)
        # Chromium normally uses a relative name. Accept an absolute
        # path only if it explicitly names a child of this directory.
        if parent not in ('', os.curdir, os.path.abspath(versions_dir)) or \
                current_name in ('', os.curdir, os.pardir):
            return
        current = os.stat(current_name, dir_fd=versions_fd,
                          follow_symlinks=False)
        if not stat.S_ISDIR(current.st_mode):
            return
        entries = os.listdir(versions_fd)
    except OSError:
        return
    for name in entries:
        if name in ('Current', current_name):
            continue
        try:
            entry = os.stat(name, dir_fd=versions_fd, follow_symlinks=False)
        except OSError:
            continue
        # Compare identity so alternate spellings of the current version
        # on a case-insensitive filesystem are still kept.
        if stat.S_ISDIR(entry.st_mode) and not os.path.samestat(entry, current):
            yield name


def orphaned_framework_versions(versions_dir, search_top=None):
    """Yield (path, pinned Versions directory) for files and folders
    inside each orphaned version folder under a macOS .app's
    Contents/Frameworks/*.framework/Versions/ directory.

    Individual files are yielded rather than each orphaned folder as a
    single unit because Command.Delete sizes a directory via a single
    lstat(), reflecting only the directory inode itself (near 0 bytes)
    rather than its actual recursive disk usage.

    Chromium-based browsers on macOS (e.g. Google Chrome) keep every
    version they have ever been updated to/from inside this directory,
    with a 'Current' symlink pointing at the one actually in use.
    Google's own auto-update mechanism has never reliably cleaned up
    the old ones (a bug reported publicly since at least 2011), so
    these can accumulate to several GB over the lifetime of an
    installation.

    Only 'Current' identifies the version genuinely in use -- version
    numbers are not orderable across schemes (e.g. '152.0.7977.83' vs
    '152.1.94.117') and a folder's modification time can be misleading
    (e.g. after restoring from a backup), so both are deliberately
    ignored here. If 'Current' cannot be read as a valid symlink to an
    existing sibling directory, nothing is yielded at all, erring on
    the side of not deleting anything rather than guessing which
    version is safe to remove.
    """
    versions_dir = FileUtilities.strip_trailing_sep(versions_dir)
    try:
        if search_top is None:
            fd = os.open(versions_dir, os.O_RDONLY | os.O_DIRECTORY |
                         os.O_NOFOLLOW)
        else:
            # pylint: disable-next=protected-access
            fd = FileUtilities._open_dir_to_list(search_top, versions_dir)
    except OSError:
        return
    try:
        opened = os.fstat(fd)
        top = FileUtilities.WalkTop(versions_dir)
        top.ident = (opened.st_dev, opened.st_ino)
        names = list(_orphaned_framework_version_names(fd, versions_dir))
    finally:
        os.close(fd)
    for name in names:
        full_path = os.path.join(top, name)
        for path, _st in children_below(full_path, list_directories=True, top=top):
            yield path, top
        yield full_path, top


def wine_to_linux_path(wineprefix, windows_pathname):
    """Return a Linux pathname from an absolute Windows pathname and Wine prefix"""
    drive_letter = windows_pathname[0]
    windows_pathname = windows_pathname.replace(drive_letter + ":",
                                                "drive_" + drive_letter.lower())
    windows_pathname = windows_pathname.replace("\\", "/")
    return os.path.join(wineprefix, windows_pathname)


def run_cleaner_cmd(cmd, args, freed_space_regex=r'[\d.]+[kMGTE]?B?', error_line_regexes=None, hformat='si'):
    """Runs a specified command and returns how much space was (reportedly) freed.
    The subprocess shouldn't need any user input and the user should have the
    necessary rights.
    freed_space_regex gets applied to every output line, if the re matches,
    add values captured by the single group in the regex"""
    if not FileUtilities.exe_exists(cmd):
        raise RuntimeError(_('Executable not found: %s') % cmd)
    freed_space_regex = re.compile(freed_space_regex)
    error_line_regexes = [re.compile(regex)
                          for regex in error_line_regexes or []]

    env = General.sanitize_root_env(
        {'LC_ALL': 'C', 'PATH': os.getenv('PATH') or os.defpath})
    output = subprocess.check_output([cmd] + args, stderr=subprocess.STDOUT,
                                     universal_newlines=True, env=env)
    freed_space = 0
    for line in output.split('\n'):
        m = freed_space_regex.match(line)
        if m is not None:
            freed_space += FileUtilities.human_to_bytes(m.group(1), hformat)
        for error_re in error_line_regexes:
            if error_re.search(line):
                raise RuntimeError('Invalid output from %s: %s' % (cmd, line))

    return freed_space


def journald_clean():
    """Clean the system journals"""
    try:
        # journalctl prints 1024-based sizes such as 128.0K and 8.0M
        return run_cleaner_cmd(General.resolve_exe('journalctl'), ['--vacuum-size=1'], JOURNALD_REGEX, hformat='du')
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Error calling '{' '.join(e.cmd)}':\n{e.output}") from e


def apt_autoremove():
    """Run 'apt-get autoremove' and return the size (un-rounded, in bytes) of freed space"""

    args = ['--yes', 'autoremove']
    # After this operation, 74.7MB disk space will be freed.
    # After this operation, 44.0 kB disk space will be freed.
    # After this operation, 1234 B disk space will be freed.
    freed_space_regex = r'.*, (\d+(?:\.\d+)? ?[kMGTPE]?B) disk space will be freed.'
    try:
        return run_cleaner_cmd(General.resolve_exe('apt-get'), args, freed_space_regex, ['^E: '])
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Error calling '{' '.join(e.cmd)}':\n{e.output}") from e


def apt_autoclean():
    """Run 'apt-get autoclean' and return the size (un-rounded, in bytes) of freed space"""
    try:
        # Del foo 1.0-1 [1234 B]
        return run_cleaner_cmd(General.resolve_exe('apt-get'), ['autoclean'], r'^Del .*\[(\d+(?:\.\d+)? ?[kMGTPE]?B)\]', ['^E: '])
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Error calling '{' '.join(e.cmd)}':\n{e.output}") from e


def apt_clean():
    """Run 'apt-get clean' and return the size in bytes of freed space"""
    old_size = get_apt_size()
    try:
        run_cleaner_cmd(General.resolve_exe('apt-get'),
                        ['clean'], '^unused regex$', ['^E: '])
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Error calling '{' '.join(e.cmd)}':\n{e.output}") from e
    new_size = get_apt_size()
    return old_size - new_size


def get_apt_size():
    """Return the size of the apt cache (in bytes)"""
    (_rc, stdout, _stderr) = General.run_external(
        [General.resolve_exe('apt-get'), '-s', 'clean'])
    paths = re.findall(r'/[/a-z\.\*]+', stdout)
    return get_globs_size(paths)


def get_globs_size(paths):
    """Get the cumulative size (in bytes) of a list of globs"""
    total_size = 0
    for path in paths:
        for p in glob.iglob(path):
            try:
                total_size += FileUtilities.getsize(p)
            except FileNotFoundError:
                logger.debug('%s vanished while totalling sizes', p)
    return total_size


def yum_clean():
    """Run 'yum clean all' and return size in bytes recovered"""
    if os.path.exists('/var/run/yum.pid'):
        msg = _(
            "%s cannot be cleaned because it is currently running.  Close it, and try again.") % "Yum"
        raise RuntimeError(msg)
    # On Fedora yum is DNF5, which cleans only the user's cache when not root
    if os.geteuid() != 0:
        raise RuntimeError(
            # TRANSLATORS: %s is the package manager, such as Yum or Dnf.
            # Root privileges are system administrator permissions.
            # Do not translate variables.
            _("%s cannot be cleaned without root privileges.") % "Yum")

    old_size = FileUtilities.getsizedir('/var/cache/yum')
    args = ['--enablerepo=*', 'clean', 'all']
    invalid = ['You need to be root', 'Cannot remove rpmdb file']
    try:
        run_cleaner_cmd(General.resolve_exe('yum'),
                        args, '^unused regex$', invalid)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Error calling '{' '.join(str(part) for part in e.cmd)}':\n{e.output}") from e
    new_size = FileUtilities.getsizedir('/var/cache/yum')
    return old_size - new_size


# Fail instead of waiting for the lock; DNF5 accepts but ignores it
DNF_EXIT_ON_LOCK = '--setopt=exit_on_lock=True'


def dnf_clean():
    """Run 'dnf clean all' and return size in bytes recovered"""
    if os.path.exists('/var/run/dnf.pid'):
        msg = _(
            "%s cannot be cleaned because it is currently running.  Close it, and try again.") % "Dnf"
        raise RuntimeError(msg)
    if not FileUtilities.exe_exists(General.resolve_exe('dnf')):
        raise RuntimeError(_('Executable not found: %s') % 'dnf')
    # DNF5 permits "clean all" as a non-root user, but it then cleans the
    # per-user cache (~/.cache/libdnf5) instead of the system cache
    # (/var/cache/dnf) that this function measures. Require root so the
    # returned byte count reflects real system-cache cleaning rather than
    # silently returning 0.
    if os.geteuid() != 0:
        raise RuntimeError(
            # TRANSLATORS: %s is the package manager, such as Yum or Dnf.
            # Root privileges are system administrator permissions.
            # Do not translate variables.
            _("%s cannot be cleaned without root privileges.") % "Dnf")

    # DNF4 does not report freed space in its output, so infer effect
    # by measuring the delta in directory size.
    old_size = FileUtilities.getsizedir('/var/cache/dnf')
    args = [General.resolve_exe('dnf'), '--enablerepo=*',
            DNF_EXIT_ON_LOCK, 'clean', 'all']
    invalid = ['You need to be root', 'Cannot remove rpmdb file']
    (rc, stdout, stderr) = General.run_external(args)
    allout = stdout + stderr
    for line in allout.split('\n'):
        for error_re in invalid:
            if re.search(error_re, line):
                raise RuntimeError(f'Invalid output from dnf: {line}')
    if rc > 0:
        raise RuntimeError(f'dnf clean raised error {rc}: {stderr}')
    match = DNF5_CLEAN_ERRORS_RE.search(allout)
    if match:
        raise RuntimeError(f'dnf clean reported {match.group(1)} errors')

    # DNF5 reports the freed space directly in its summary line.
    freed_bytes = parse_dnf_freed_space(allout)
    if freed_bytes is not None:
        logger.debug('dnf_clean >> parsed freed bytes: %s', freed_bytes)
        return freed_bytes

    # DNF4 fallback: measure the cache directory.
    new_size = FileUtilities.getsizedir('/var/cache/dnf')

    return old_size - new_size


units = {"B": 1, "k": 10**3, "M": 10**6, "G": 10**9,
         "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}

_DNF_UNITS = {
    ' ': 1, 'k': 1024, 'M': 1024**2, 'G': 1024**3,
    'T': 1024**4, 'P': 1024**5, 'E': 1024**6,
    'Z': 1024**7, 'Y': 1024**8,
}

# DNF5 (a total rewrite of DNF4) uses explicit 1024-based binary unit
# symbols produced by libdnf5::cli::utils::units::to_size().
_DNF5_UNITS = {
    'B': 1,
    'KiB': 1024,
    'MiB': 1024**2,
    'GiB': 1024**3,
    'TiB': 1024**4,
    'PiB': 1024**5,
    'EiB': 1024**6,
    'ZiB': 1024**7,
    'YiB': 1024**8,
}

_DNF5_UNIT_NAMES = '|'.join(_DNF5_UNITS)

# DNF5 autoremove summary, e.g.
# "After this operation, 299 MiB will be freed (install 0 B, remove 299 MiB)."
DNF5_AUTOREMOVE_RE = re.compile(
    r'After this operation, '
    r'([0-9]+(?:\.[0-9]+)?) '
    r'(' + _DNF5_UNIT_NAMES + r') '
    r'will be freed')

# DNF5 "clean all" summary, e.g.
# "Removed 12 files, 3 directories (total of 25 MiB). 0 errors occurred."
DNF5_CLEAN_RE = re.compile(
    r'Removed \d+ files, \d+ directories '
    r'\(total of ([0-9]+(?:\.[0-9]+)?) '
    r'(' + _DNF5_UNIT_NAMES + r')\)')

DNF5_CLEAN_ERRORS_RE = re.compile(
    r'Removed \d+ files, \d+ directories '
    r'\(total of [0-9]+(?:\.[0-9]+)? '
    r'(?:' + _DNF5_UNIT_NAMES + r')\)\. '
    r'([1-9]\d*) errors occurred\.')


def parse_size(size):
    """Parse the size returned when cleaning pacman cache"""
    number, unit = [string.strip() for string in size.split()]
    return int(float(number) * units[unit])


def dnf_autoremove():
    """Run 'dnf autoremove' and return size in bytes recovered."""
    if os.path.exists('/var/run/dnf.pid'):
        msg = _(
            "%s cannot be cleaned because it is currently running.  Close it, and try again.") % "Dnf"
        raise RuntimeError(msg)
    if not FileUtilities.exe_exists(General.resolve_exe('dnf')):
        raise RuntimeError(_('Executable not found: %s') % 'dnf')
    # dnf4 and dnf5 both refuse autoremove for non-root, with wording that
    # changed between versions
    if os.geteuid() != 0:
        raise RuntimeError(
            # TRANSLATORS: %s is the package manager, such as Yum or Dnf.
            # Root privileges are system administrator permissions.
            # Do not translate variables.
            _("%s cannot be cleaned without root privileges.") % "Dnf")
    cmd = [General.resolve_exe('dnf'), '-y', DNF_EXIT_ON_LOCK, 'autoremove']
    (rc, stdout, stderr) = General.run_external(cmd)
    freed_bytes = 0
    allout = stdout + stderr
    if rc > 0:
        raise RuntimeError(f'dnf autoremove raised error {rc}: {stderr}')

    freed_bytes = parse_dnf_freed_space(allout) or 0
    logger.debug(
        'dnf_autoremove >> total freed bytes: %s', freed_bytes)
    return freed_bytes


def parse_dnf_freed_space(output):
    """Parse dnf output for the freed-space line and return bytes freed.

    Handles both DNF4 and DNF5:

    DNF4 autoremove ("Freed space: 299 M"):
    - dnf's format_number() divides by 1024 and uses unit symbols
      ' ' (bytes), k, M, G, T, P, E, Z, Y.  The byte tier uses a literal
      space as the symbol, so byte values print with two trailing spaces.

    DNF5 autoremove ("After this operation, 299 MiB will be freed "
    "(install 0 B, remove 299 MiB).") reports the net installed size of
    removed RPMs (remove - install).

    DNF5 "clean all" ("Removed 12 files, 3 directories (total of 25 MiB). "
    "0 errors occurred.") reports the apparent size of deleted cache files.

    DNF5 uses 1024-based binary units (B, KiB, MiB, ...).

    Returns None when no freed-space line is found.
    """
    # DNF4 autoremove
    match = re.search(
        r"Freed space: (\d+(?:\.\d+)?) ([ kMGTPEZY])", output)
    if match:
        return int(float(match.group(1)) * _DNF_UNITS[match.group(2)])

    # DNF5 autoremove
    match = DNF5_AUTOREMOVE_RE.search(output)
    if match:
        return int(float(match.group(1)) * _DNF5_UNITS[match.group(2)])

    # DNF5 clean all
    match = DNF5_CLEAN_RE.search(output)
    if match:
        return int(float(match.group(1)) * _DNF5_UNITS[match.group(2)])

    return None


def pacman_cache():
    """Clean cache in pacman"""
    if os.path.exists('/var/lib/pacman/db.lck'):
        msg = _(
            "%s cannot be cleaned because it is currently running.  Close it, and try again.") % "pacman"
        raise RuntimeError(msg)
    paccache = General.resolve_exe('paccache')
    if not exe_exists(paccache):
        raise RuntimeError('paccache not found')
    cmd = [paccache, '-rk0']
    (rc, stdout, stderr) = General.run_external(cmd)
    if rc > 0:
        raise RuntimeError(f'paccache raised error {rc}: {stderr}')
    # parse line like this: "==> finished: 3 packages removed (disk space saved: 42.31 MiB)"
    cregex = re.compile(
        r"==> finished: \d+ packages removed \(disk space saved: ([\d.]+\s+(?:[KMGT]iB|B))\)")
    match = cregex.search(stdout)
    if match:
        return parse_size(match.group(1))
    return 0


def snap_parse_list(stdout):
    """Parse output of `snap list --all`"""
    disabled_snaps = []
    lines = stdout.strip().split('\n')
    if not lines:
        return disabled_snaps
    # Example output: "No snaps are installed yet. Try 'snap install hello-world'."
    raw_header = lines[0]
    header = raw_header.lower()
    if 'no snaps' in header and 'install' in header:
        return disabled_snaps
    if "name" not in header or "rev" not in header or "notes" not in header:
        logger.warning(
            "Unexpected 'snap list --all' output; returning 0. First line: %r", raw_header)
        return disabled_snaps
    for line in lines[1:]:  # Skip header line
        parts = line.split()
        if len(parts) >= 4 and 'disabled' in line:
            snapname = parts[0]
            revision = parts[2]
            disabled_snaps.append((snapname, revision))
    return disabled_snaps


def snapd_is_active():
    """Return True if snap is installed and snapd is active.

    The result is cached in a module-level variable to avoid repeated
    systemctl calls during a single BleachBit run.
    """
    def check_snapd():
        if not exe_exists(General.resolve_exe('snap')):
            return False
        if not exe_exists(General.resolve_exe('systemctl')):
            return False
        # When snap is installed but snapd is inactive, then `snap list --all`
        # or `snap version` may have a long delay, so we check the service status first
        try:
            (rc, _stdout, _stderr) = General.run_external(
                [General.resolve_exe('systemctl'), 'is-active',
                 '--quiet', 'snapd.socket'],
                timeout=5)
        except subprocess.TimeoutExpired:
            logger.warning(
                'systemctl is-active snapd.socket timed out: it seems snap is installed but snapd is inactive')
            return False
        except (FileNotFoundError, OSError) as exc:
            logger.warning('systemctl is-active snapd.socket failed: %s', exc)
            return False
        return rc == 0

    global _snapd_is_active_cache  # pylint: disable=global-statement
    if _snapd_is_active_cache is None:
        _snapd_is_active_cache = check_snapd()
    return _snapd_is_active_cache


def clear_snapd_cache():
    """Clear the snapd_is_active() cache."""
    global _snapd_is_active_cache  # pylint: disable=global-statement
    _snapd_is_active_cache = None


def snap_disabled_full(really_delete):
    """Remove disabled snaps"""
    assert isinstance(really_delete, bool)
    if not snapd_is_active():
        raise RuntimeError('snap not found or snapd is not active')

    # Get list of all snaps.
    cmd = [General.resolve_exe('snap'), 'list', '--all']
    try:
        (rc, stdout, stderr) = General.run_external(
            cmd, clean_env=True, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            'snap list --all timed out after 15 seconds; is snapd running?') from exc
    if rc > 0:
        raise RuntimeError(f'snap list raised error {rc}: {stderr}')

    # Parse output to find disabled snaps.
    disabled_snaps = snap_parse_list(stdout)
    if not disabled_snaps:
        return 0

    # Remove disabled snaps.
    total_freed = 0
    for snapname, revision in disabled_snaps:
        # `snap info` returns info only about active snaps.
        # Instead, get size from the snap file directly.
        snap_file = f'/var/lib/snapd/snaps/{snapname}_{revision}.snap'
        try:
            snap_size = os.path.getsize(snap_file)
            logger.debug('Found snap file: %s, size: %s',
                         snap_file, f"{snap_size:,}")
        except OSError as e:
            if e.errno == errno.ENOENT:
                logger.warning('Could not find snap file: %s', snap_file)
            else:
                logger.warning('Could not measure snap file %s: %s',
                               snap_file, e)
            snap_size = 0

        # Remove the snap revision
        if really_delete:
            # Consider there may be a slow system with a large snap.
            remove_cmd = [General.resolve_exe('snap'), 'remove',
                          snapname, f'--revision={revision}']
            try:
                (rc, _, remove_stderr) = General.run_external(
                    remove_cmd, clean_env=True, timeout=60)
            except subprocess.TimeoutExpired:
                logger.error(
                    'Timeout removing snap %s revision %s', snapname, revision)
                break
            if rc > 0:
                logger.error(
                    'Failed to remove snap %s revision %s: %s', snapname, revision, remove_stderr)
                break
            total_freed += snap_size
            logger.debug(
                'Removed snap %s revision %s, freed %s bytes', snapname, revision, snap_size)
        else:
            total_freed += snap_size

    return total_freed


def snap_disabled_clean():
    """Remove disabled snaps"""
    return snap_disabled_full(True)


def snap_disabled_preview():
    """Preview snaps that would be removed"""
    return snap_disabled_full(False)


def is_unix_display_protocol_wayland():
    """Return True if the display protocol is Wayland."""
    assert IS_POSIX
    if 'XDG_SESSION_TYPE' in os.environ:
        # If not wayland, then x11, mir, etc.
        return os.environ['XDG_SESSION_TYPE'] == 'wayland'
    if 'WAYLAND_DISPLAY' in os.environ:
        return True
    # Ubuntu 24.10 showed "ubuntu-xorg".
    # openSUSE Tumbleweed and Fedora 41 showed "gnome".
    # Fedora 41 also showed "plasma".
    if os.environ.get('DESKTOP_SESSION') in ('ubuntu-xorg', 'gnome', 'plasma'):
        return False
    # Wayland (Ubuntu 23.10) sets DISPLAY=:0 like x11, so do not check DISPLAY.
    try:
        (rc, stdout, _stderr) = General.run_external(
            [General.resolve_exe('loginctl')])
    except FileNotFoundError:
        return False
    if rc != 0:
        logger.warning('logintctl returned rc %s', rc)
        return False
    try:
        session = stdout.split('\n')[1].strip().split(' ')[0]
    except (IndexError, ValueError):
        logger.warning('unexpected output from loginctl: %s', stdout)
        return False
    if not session.isdigit():
        logger.warning('unexpected session loginctl: %s', session)
        return False
    result = General.run_external(
        [General.resolve_exe('loginctl'), 'show-session', session, '-p', 'Type'])
    return 'wayland' in result[1].lower()


def root_is_not_allowed_to_X_session():
    """Return True if root is not allowed to X session.

    This function is called only with root on Wayland.
    """
    assert IS_POSIX
    try:
        result = General.run_external(
            [General.resolve_exe('xhost')], clean_env=False)
        xhost_returned_error = result[0] == 1
        return xhost_returned_error
    except (FileNotFoundError, OSError) as exc:
        logger.debug(
            'xhost check failed (%s); assuming root is not allowed to X session', exc)
        return True


def is_display_protocol_wayland_and_root_not_allowed():
    """Return True if the display protocol is Wayland and root is not allowed to X session"""
    try:
        is_wayland = bleachbit.Unix.is_unix_display_protocol_wayland()
    except Exception as e:
        logger.exception(e)
        return False
    return (
        is_wayland and
        os.environ.get('USER') == 'root' and
        bleachbit.Unix.root_is_not_allowed_to_X_session()
    )


def _dns_flush_command():
    """Return the command to flush the DNS resolver cache, or None if there is none"""
    for exe, arg in (('resolvectl', 'flush-caches'),
                     ('systemd-resolve', '--flush-caches')):
        path = General.resolve_exe(exe)
        if exe_exists(path):
            return [path, arg]
    return None


def can_flush_dns():
    """Return whether the DNS resolver cache can be flushed"""
    return _dns_flush_command() is not None


def flush_dns():
    """Flush the DNS resolver cache

    Returns 0 on success.
    Raises RuntimeError on failure.
    """
    args = _dns_flush_command()
    if args is None:
        raise RuntimeError('Neither resolvectl nor systemd-resolve found')
    (rc, stdout, stderr) = General.run_external(args)
    if 0 != rc:
        # If service is not found, then there may be nothing to flush.
        if 'Unit dbus-org.freedesktop.resolve1.service not found' in stderr:
            logger.warning(stderr)
            return 0
        raise RuntimeError(
            f'Command: {args}\nReturn code: {rc}\nStdout: {stdout}\nStderr: {stderr}')
    return 0


locales = Locales()
