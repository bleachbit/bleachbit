# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Integration specific to macOS
"""

import ctypes
import ctypes.util
import errno
import glob
import logging
import os
import platform
import plistlib
import subprocess
import xml.parsers.expat
from pathlib import Path

from bleachbit import APP_NAME, FileUtilities, IS_MAC
from bleachbit.General import (_path_is_root_safe, resolve_exe,
                               sanitize_root_env)
from bleachbit.Language import get_text as _, normalize_locale_code

logger = logging.getLogger(__name__)

# Shared between the Safari BinaryCookies reader and writer, so the
# reader can validate that a page's structure actually matches what
# the writer (and real Safari) produces before trusting cookie_count.
SAFARI_PAGE_MARKER = b"\x00\x00\x01\x00"
SAFARI_END_OF_TABLE_MARKER = b"\x00\x00\x00\x00"

# macOS 10.0-10.15 (Cheetah..Catalina) used '10.x' with the release
# identified by the SECOND component (the old scheme this dict was
# originally written for). Since macOS 11 (Big Sur), Apple dropped
# the '10.' prefix and the release is identified by the FIRST
# component instead (11, 12, ..., 26); using split('.')[1] against a
# modern version string reads the minor/patch number instead of the
# release identifier, so e.g. '26.6.2' incorrectly looked up '6' and
# showed 'Snow Leopard'. Two separate dicts, keyed by the field that
# actually identifies the release in each scheme.
MACOSX_DICT_LEGACY = {
    '5': 'Leopard',
    '6': 'Snow Leopard',
    '7': 'Lion',
    '8': 'Mountain Lion',
    '9': 'Mavericks',
    '10': 'Yosemite',
    '11': 'El Capitan',
    '12': 'Sierra',
    '13': 'High Sierra',
    '14': 'Mojave',
    '15': 'Catalina',
}
MACOSX_DICT_MODERN = {
    '11': 'Big Sur',
    '12': 'Monterey',
    '13': 'Ventura',
    '14': 'Sonoma',
    '15': 'Sequoia',
    '26': 'Tahoe',
    '27': 'Golden Gate',
}


def _read_global_preferences_plist():
    """Return the parsed contents of ~/Library/Preferences/
    .GlobalPreferences.plist as a dict, or None if it cannot be read
    or does not parse to a dictionary."""
    path = os.path.expanduser(
        '~/Library/Preferences/.GlobalPreferences.plist')
    try:
        with open(path, 'rb') as f:
            data = plistlib.load(f)
            if isinstance(data, dict):
                return data
            logger.debug('unexpected non-dict root in %s: %r',
                         path, type(data))
            return None
    except (OSError, ValueError, xml.parsers.expat.ExpatError) as e:
        logger.debug('failed to read %s: %s', path, e)
        return None


def _get_apple_locale_via_defaults():
    """Return AppleLocale by shelling out to `defaults read -g
    AppleLocale`, or None on any failure.

    This is the fallback path: reliable when tested from a terminal,
    but observed to consistently fail (falling through to the 'C'
    locale) when the app is launched via an actual Finder double-click
    rather than a terminal or `open` -- `_read_global_preferences_plist`
    above does not depend on spawning a subprocess at all, so it is
    unaffected by whatever session/TCC context differs between those
    two launch paths, and is tried first.
    """
    try:
        result = subprocess.run(
            [resolve_exe('defaults', '/usr/bin/defaults'),
             'read', '-g', 'AppleLocale'],
            capture_output=True, text=True, timeout=2, check=False,
            env=sanitize_root_env(dict(os.environ)))
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        # SubprocessError covers TimeoutExpired, which is not an OSError.
        logger.debug('failed to read AppleLocale: %s', e)
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def get_macos_locale():
    """Return the user's preferred locale on macOS, e.g. 'es_ES'.

    On macOS, locale.getlocale() reflects POSIX environment variables
    (LANG/LC_ALL), which are not set when the app is launched from
    Finder (as opposed to a terminal) and can be stale or inconsistent
    with the user's actual System Settings > General > Language & Region
    preference. AppleLocale reflects the real system preference
    regardless of how the app was launched.

    Prefer reading AppleLocale directly from .GlobalPreferences.plist
    (pure file I/O, no subprocess); if AppleLocale is absent from the
    plist, fall back to the first entry of AppleLanguages in the same
    plist, and finally to `defaults read -g AppleLocale` if the plist
    itself cannot be read.
    """
    value = None
    prefs = _read_global_preferences_plist()
    if isinstance(prefs, dict):
        apple_locale = prefs.get('AppleLocale')
        if isinstance(apple_locale, str) and apple_locale:
            value = apple_locale
        else:
            languages = prefs.get('AppleLanguages')
            if isinstance(languages, (list, tuple)) and languages:
                first_lang = languages[0]
                if isinstance(first_lang, str) and first_lang:
                    # AppleLanguages uses hyphens ('es-ES'); AppleLocale and
                    # everywhere else in this codebase use underscores.
                    value = first_lang.replace('-', '_')

    if not value or not isinstance(value, str):
        value = _get_apple_locale_via_defaults()

    if not isinstance(value, str) or not value:
        return None
    # AppleLocale can include a variant suffix like 'es_ES@currency=EUR'.
    value = normalize_locale_code(value)
    return value or None


def bind_libintl_domain(text_domain, locale_dir):
    """Bind the gettext text domain through GNU libintl using ctypes.

    Gtk.Builder translates .ui files (such as the hamburger menu) with the
    C library libintl, not with Python's gettext. Python builds for macOS
    (Homebrew, python.org) lack locale.bindtextdomain(), so without this
    call the .mo files are never found and these strings stay in English.

    The candidates are tried in order, so that the libintl that GTK uses
    is found first (inside an app bundle, DYLD_LIBRARY_PATH can point to
    the bundled copy).

    Returns True if the domain was bound.
    """
    # dlopen() of a bare name searches the working directory, so only
    # absolute paths, the bundle's DYLD directories first
    candidates = []
    for var in ('DYLD_LIBRARY_PATH', 'DYLD_FALLBACK_LIBRARY_PATH'):
        for lib_dir in os.environ.get(var, '').split(':'):
            if os.path.isabs(lib_dir):
                candidates.append(os.path.join(lib_dir, 'libintl.8.dylib'))
    found = ctypes.util.find_library('intl')
    if found and os.path.isabs(found) and found not in candidates:
        candidates.append(found)
    candidates.extend((
        '/opt/homebrew/lib/libintl.8.dylib',  # Homebrew on Apple silicon
        '/usr/local/lib/libintl.8.dylib',  # Homebrew on Intel
        '/opt/local/lib/libintl.8.dylib',  # MacPorts
    ))
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        # find_library() looks in ~/lib first, which under sudo is the
        # user's; Homebrew's prefix is the installing user's too
        candidates = [name for name in candidates
                      if _path_is_root_safe(name, regular_file=True)]
    libintl = None
    for name in candidates:
        try:
            libintl = ctypes.CDLL(name)
            break
        except OSError as e:
            logger.debug('could not load %s: %s', name, e)
    if libintl is None:
        logger.warning(
            'internationalization library (libintl) was not found, '
            'so translations will not work.')
        return False
    try:
        libintl.libintl_bindtextdomain.argtypes = [
            ctypes.c_char_p, ctypes.c_char_p]
        libintl.libintl_bindtextdomain.restype = ctypes.c_char_p
        libintl.libintl_bind_textdomain_codeset.argtypes = [
            ctypes.c_char_p, ctypes.c_char_p]
        libintl.libintl_bind_textdomain_codeset.restype = ctypes.c_char_p
        libintl.libintl_textdomain.argtypes = [ctypes.c_char_p]
        libintl.libintl_textdomain.restype = ctypes.c_char_p
        encoded_domain = text_domain.encode('utf-8')
        if libintl.libintl_bindtextdomain(
                encoded_domain, os.fsencode(locale_dir)) is None:
            logger.warning('libintl_bindtextdomain() failed.')
            return False
        libintl.libintl_bind_textdomain_codeset(encoded_domain, b'UTF-8')
        libintl.libintl_textdomain(encoded_domain)
    except AttributeError as e:
        logger.warning('libintl does not export the expected functions: %s', e)
        return False
    logger.debug('libintl text domain %s bound to %s', text_domain, locale_dir)
    return True


def notify_macos(msg):
    """Show a pop-up notification on macOS via osascript.

    The macOS GTK stack ships no libnotify typelib, so route the message
    through AppleScript's ``display notification``, which posts it to the
    system Notification Center.
    """
    if not IS_MAC:
        raise RuntimeError("notify_macos() is only for macOS")

    def _escape(text):
        # AppleScript string literals: escape backslash then double quote.
        return text.replace('\\', '\\\\').replace('"', '\\"')

    script = 'display notification "{}" with title "{}"'.format(
        _escape(msg), _escape(APP_NAME))
    try:
        subprocess.run([resolve_exe('osascript', '/usr/bin/osascript'),
                        '-e', script], capture_output=True, timeout=5,
                       check=False, env=sanitize_root_env(dict(os.environ)))
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug('osascript notification failed: %s', e)


def empty_trash_with_finder():
    """Empty the trash through Finder, without Full Disk Access

    macOS asks once for permission to control Finder. Finder empties the
    trash of every mounted volume, as its own menu does.
    """
    script = ('tell application "Finder"\n'
              'with timeout of 900 seconds\n'
              'if (count of items of trash) > 0 then empty trash\n'
              'end timeout\n'
              'end tell')
    result = subprocess.run(
        [resolve_exe('osascript', '/usr/bin/osascript'), '-e', script],
        capture_output=True, text=True, timeout=960, check=False,
        env=sanitize_root_env(dict(os.environ)))
    if result.returncode != 0:
        logger.info('Finder did not empty the trash: %s',
                    result.stderr.strip())
        raise PermissionError(errno.EPERM, 'Finder did not empty the trash',
                              os.path.expanduser('~/.Trash'))
    return 0


# Finder does not count the hidden files in a folder or look inside a
# package, such as an application. So the size is known only when the trash
# has nothing but plain files. The answer is in kilobytes because
# AppleScript writes large numbers with an exponent and a local comma.
_MEASURE_TRASH = '''
set byteTotal to 0
set fileTotal to 0
set allKnown to 1
tell application "Finder"
with timeout of 30 seconds
set theClasses to class of every item of trash
set theSizes to size of every item of trash
if class of theClasses is not list then set theClasses to {theClasses}
if class of theSizes is not list then set theSizes to {theSizes}
set entryTotal to count of theClasses
repeat with i from 1 to entryTotal
set oneSize to item i of theSizes
if (item i of theClasses) is document file and oneSize is not missing value then
set fileTotal to fileTotal + 1
set byteTotal to byteTotal + oneSize
else
set allKnown to 0
end if
end repeat
end timeout
end tell
return (entryTotal as text) & " " & (fileTotal as text) & " " & ((byteTotal div 1024) as text) & " " & (allKnown as text)
'''


def measure_trash_with_finder():
    """Ask Finder what is in the trash, without Full Disk Access

    Returns (entries, files, bytes, whether all of it was measured), or
    None when Finder does not answer.
    """
    try:
        result = subprocess.run(
            [resolve_exe('osascript', '/usr/bin/osascript'), '-e',
             _MEASURE_TRASH],
            capture_output=True, text=True, timeout=120, check=False,
            env=sanitize_root_env(dict(os.environ)))
        entries, files, kilobytes, known = (
            int(part) for part in result.stdout.split())
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        logger.info('Finder did not measure the trash: %s', e)
        return None
    return entries, files, kilobytes * 1024, bool(known)


def finder_trash_paths():
    """Return the trash folders that Finder empties: one for each volume"""
    paths = [os.path.expanduser('~/.Trash')]
    for volume in sorted(glob.glob('/Volumes/*')):
        # The name of the startup volume is a link to /
        if os.path.islink(volume):
            continue
        path = os.path.join(volume, '.Trashes', str(os.getuid()))
        try:
            os.lstat(path)
        except OSError as e:
            # A refusal does not tell whether the folder exists.
            if e.errno not in (errno.EPERM, errno.EACCES):
                continue
        paths.append(path)
    return paths


class EmptyTrash:
    """Command to empty the trash through Finder, with its size"""

    def __init__(self):
        self.paths = finder_trash_paths()
        # Show every folder because Finder cannot empty only one.
        self.path = ', '.join(self.paths)

    def __str__(self):
        return 'Command to empty the trash through Finder'

    def execute(self, really_delete):
        """Make changes and return results"""
        # Import here to avoid a circular import.
        from bleachbit import Command
        from bleachbit.Options import options
        kept = [path for _type, path in options.get_whitelist_paths()]
        # Finder empties everything, so it cannot spare one file.
        if any(FileUtilities.whitelisted(trash) or
               any(path.startswith(trash + os.sep) for path in kept)
               for trash in self.paths):
            yield Command.ret_keep_list(self.path)
            return
        measured = measure_trash_with_finder()
        if measured and not measured[0]:
            return
        if really_delete:
            empty_trash_with_finder()
            left = measure_trash_with_finder()
            if left and left[0]:
                raise PermissionError(
                    errno.EPERM, 'Finder did not empty all of the trash',
                    self.path)
        # TRANSLATORS: Trash is a noun.
        label = _('Trash')
        if measured is None or not measured[3]:
            # An unknown size is better than one that is too small.
            yield {'label': label, 'n_deleted': 0, 'n_special': 1,
                   'path': self.path, 'size': None}
            return
        yield {'label': label, 'n_deleted': measured[1], 'n_special': 0,
               'path': self.path, 'size': measured[2]}


# Paths that macOS guards with TCC (Transparency, Consent and Control)
# when Full Disk Access is not granted to the calling process. Each is
# TCC-protected and expected to exist on a typical macOS install, so an
# EPERM when scanning one of them is a strong signal that FDA is off.
_FDA_PROBE_PATHS = (
    '~/Library/Safari/',
    '~/Library/Caches/com.apple.Safari/',
    '~/Library/Containers/com.apple.Safari/',
)


def is_full_disk_access_enabled():
    """Detect whether Full Disk Access is enabled on macOS.

    Returns False if a TCC-protected probe path is blocked with EPERM.
    Returns True on non-macOS, when no probe exists, or when accessible.
    """
    if not IS_MAC:
        return True
    for probe in _FDA_PROBE_PATHS:
        path = os.path.expanduser(probe)
        if not os.path.exists(path):
            logger.debug('FDA probe skipped: %s (does not exist)', path)
            continue
        try:
            # Consume the iterator so the scandir() call actually opens
            # the directory and triggers the TCC check.
            list(os.scandir(path))
        except OSError as e:
            if e.errno == errno.EPERM:
                logger.debug('FDA probe blocked: %s', path)
                return False
            # EACCES is a normal Unix mode issue, not a TCC guard.
            # Any other OSError is also not a TCC signal.
            logger.debug('FDA probe skipped %s: %s', path, e)
    return True


def macos_version_name(version=None):
    """Return the marketing/release name for a macOS version string, e.g. 'Tahoe'."""
    if version is None:
        if not hasattr(platform, 'mac_ver'):
            return None
        version = platform.mac_ver()[0]
    if not version:
        return None
    version_parts = version.split('.')
    version_major = version_parts[0]
    name = MACOSX_DICT_MODERN.get(version_major)
    if name is None and version_major == '10' and len(version_parts) > 1:
        name = MACOSX_DICT_LEGACY.get(version_parts[1])
    return name


def _get_cookie_disk_size(path):
    """Return total on-disk footprint for a cookie file."""
    if not os.path.exists(path):
        return 0
    try:
        return FileUtilities.getsize(path)
    except OSError as exc:
        logger.debug('Failed to get size for %s: %s', path, exc)
        return 0


def is_safari_binarycookies(path):
    """Return True if path is a Safari Binary Cookies database."""
    try:
        with open(path, 'rb') as f:
            return f.read(4) == b'cook'
    except OSError:
        return False


def list_safari_cookies(path):
    """List unique cookie domains from a Safari Binary Cookies database."""
    import struct

    with open(path, 'rb') as f:
        data = f.read()

    if len(data) < 8 or data[:4] != b'cook':
        raise ValueError(f"invalid Safari cookies file: {path}")

    # Binary Cookies file header:
    #   4 bytes: magic "cook"
    #   4 bytes: page count (big endian)
    #   4 * page_count: page sizes (big endian)
    page_count = struct.unpack_from(">I", data, 4)[0]

    if page_count == 0:
        return []

    page_table_end = 8 + (page_count * 4)

    if page_table_end > len(data):
        raise ValueError(f"invalid Safari cookies page table: {path}")

    page_sizes = struct.unpack_from(
        f">{page_count}I", data, 8)

    domains = set()
    offset = page_table_end

    for page_size in page_sizes:
        if page_size < 8 or offset + page_size > len(data):
            raise ValueError(f"invalid Safari cookies page size: {path}")

        page = data[offset:offset + page_size]

        # Safari BinaryCookies page header is little endian:
        #   +0: page marker (constant)
        #   +4: cookie count
        #   +8: cookie record offsets
        if page[0:4] != SAFARI_PAGE_MARKER:
            raise ValueError(f"invalid Safari cookies page marker: {path}")

        cookie_count = struct.unpack_from("<I", page, 4)[0]

        offsets_end = 8 + (cookie_count * 4)

        if offsets_end > len(page):
            raise ValueError(f"invalid Safari cookie offsets: {path}")

        if page[offsets_end:offsets_end + 4] != SAFARI_END_OF_TABLE_MARKER:
            raise ValueError(
                f"invalid Safari cookies end-of-table marker: {path}")

        for i in range(cookie_count):
            cookie_offset = struct.unpack_from(
                "<I", page, 8 + (i * 4))[0]

            if cookie_offset + 20 > len(page):
                continue

            cookie_size = struct.unpack_from(
                "<I", page, cookie_offset)[0]

            if cookie_size < 20 or cookie_offset + cookie_size > len(page):
                continue

            # Cookie record:
            #   +0  size
            #   +4  unknown
            #   +8  flags
            #   +12 unknown
            #   +16 domain string offset
            #   +20 name string offset
            #   +24 path string offset
            #   +28 value string offset
            domain_offset = struct.unpack_from(
                "<I", page, cookie_offset + 16)[0]

            domain_pos = cookie_offset + domain_offset

            if domain_pos >= len(page):
                continue

            end = page.find(b'\x00', domain_pos)

            if end == -1:
                continue

            domain = page[domain_pos:end].decode(
                'utf-8', errors='ignore').strip().lower()

            if domain:
                domains.add(domain.lstrip('.'))

        offset += page_size

    return sorted(domains)


def _safari_cookie_checksum(pages):
    """Return the checksum Safari writes after the pages.

    It is the sum of every fourth byte of each page.
    """
    return sum(sum(page[::4]) for page in pages) & 0xffffffff


def _read_safari_cookie_records(path):
    """Read Safari BinaryCookies and return pages with cookie records.

    Returns (pages, trailer). The trailer is what follows the pages: a
    checksum, a footer and a metadata plist. It is b'' when absent and
    None when its checksum does not match, so it cannot be rewritten.
    """
    import struct

    with open(path, 'rb') as f:
        data = f.read()

    if len(data) < 8 or data[:4] != b'cook':
        raise ValueError(f"invalid Safari cookies file: {path}")

    page_count = struct.unpack_from(">I", data, 4)[0]
    page_table_end = 8 + (page_count * 4)

    if page_table_end > len(data):
        raise ValueError(f"invalid Safari cookies page table: {path}")

    page_sizes = struct.unpack_from(
        f">{page_count}I", data, 8)

    pages = []
    raw_pages = []
    offset = page_table_end

    for page_size in page_sizes:
        if page_size < 8 or offset + page_size > len(data):
            raise ValueError(f"invalid Safari cookies page size: {path}")

        page = data[offset:offset + page_size]
        raw_pages.append(page)

        # The page marker and end-of-table marker are constants the
        # writer always emits (see safari_pages_to_bytes below); the
        # writer always produces both correctly, so relying only on
        # cookie_count without checking them would silently trust a
        # page that a hand-crafted or corrupted file never actually
        # laid out this way.
        if page[0:4] != SAFARI_PAGE_MARKER:
            raise ValueError(f"invalid Safari cookies page marker: {path}")

        cookie_count = struct.unpack_from("<I", page, 4)[0]
        offsets_end = 8 + (cookie_count * 4)

        if offsets_end > len(page):
            raise ValueError(f"invalid Safari cookie offsets: {path}")

        if page[offsets_end:offsets_end + 4] != SAFARI_END_OF_TABLE_MARKER:
            raise ValueError(
                f"invalid Safari cookies end-of-table marker: {path}")

        records = []

        for i in range(cookie_count):
            cookie_offset = struct.unpack_from(
                "<I", page, 8 + (i * 4))[0]

            if cookie_offset + 20 > len(page):
                continue

            cookie_size = struct.unpack_from(
                "<I", page, cookie_offset)[0]

            if cookie_size < 20:
                continue

            if cookie_offset + cookie_size > len(page):
                continue

            record = page[cookie_offset:cookie_offset + cookie_size]

            domain_offset = struct.unpack_from(
                "<I", record, 16)[0]

            domain_pos = domain_offset

            if domain_pos >= len(record):
                continue

            end = record.find(b'\x00', domain_pos)

            if end == -1:
                continue

            domain = record[domain_pos:end].decode(
                'utf-8', errors='ignore').strip().lower()

            if domain:
                records.append((domain.lstrip('.'), record))

        # Not preserved: the real per-page layout is
        #   +0  4 bytes  page marker constant 0x00000100
        #   +4  4 bytes  cookie count
        #   +8  N*4      offset table
        #   +8+N*4  4    end-of-table marker 0x00000000
        #   ...          cookie records
        # There is no meaningful "unknown" field at +8: on write, the
        # marker and offset table are always regenerated from scratch.
        pages.append({
            "records": records,
        })

        offset += page_size

    trailer = data[offset:]
    if trailer and trailer[:4] != struct.pack(
            ">I", _safari_cookie_checksum(raw_pages)):
        trailer = None

    return pages, trailer


def _serialize_safari_cookie_records(pages, trailer=b''):
    """Serialize Safari BinaryCookies pages to bytes.

    Per-page layout (all fields little endian), confirmed against
    independent implementations of the format:
        +0          4 bytes  page marker, constant 0x00000100
        +4          4 bytes  cookie count (N)
        +8          N*4      offset table (absolute, page-relative)
        +8+N*4      4 bytes  end-of-table marker, constant 0x00000000
        +12+N*4     ...      cookie records, back to back

    Note this does NOT store the page's own size inside the page: the
    size of each page is only recorded in the file-level page-size
    table (see the caller), exactly as real Safari-written files do.

    trailer comes from _read_safari_cookie_records(); its checksum is
    recomputed for the new pages and the rest is kept as is.
    """
    import struct

    if trailer is None:
        raise ValueError("unrecognized Safari cookies trailer")

    output_pages = []

    for page in pages:
        records = page["records"]

        header = bytearray()

        # Page marker (constant, NOT a page-size field).
        header.extend(SAFARI_PAGE_MARKER)

        # Cookie count.
        header.extend(struct.pack("<I", len(records)))

        # Cookie records start right after: marker(4) + count(4) +
        # offset table (4*N) + end-of-table marker (4).
        record_offset = 8 + (len(records) * 4) + 4

        for _, record in records:
            header.extend(struct.pack("<I", record_offset))
            record_offset += len(record)

        # End-of-table marker, required before the first record.
        header.extend(SAFARI_END_OF_TABLE_MARKER)

        for _, record in records:
            header.extend(record)

        output_pages.append(bytes(header))

    data = bytearray()
    data.extend(b'cook')
    data.extend(struct.pack(">I", len(output_pages)))

    for page in output_pages:
        data.extend(struct.pack(">I", len(page)))

    for page in output_pages:
        data.extend(page)

    if trailer:
        data.extend(struct.pack(">I", _safari_cookie_checksum(output_pages)))
        data.extend(trailer[4:])

    return bytes(data)


def _write_safari_cookie_records(path, pages, trailer=b''):
    """Rewrite a Safari BinaryCookies database with selected records."""
    import tempfile

    data = _serialize_safari_cookie_records(pages, trailer)

    directory = str(Path(path).parent)

    fd, temp_path = tempfile.mkstemp(
        prefix=".Cookies.binarycookies.",
        dir=directory
    )

    try:
        with open(fd, 'wb', closefd=True) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

        os.replace(temp_path, path)

    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass  # best-effort cleanup, original error takes priority
        raise


def _cookie_result(total_deleted, total_kept, skipped, whole_file_deleted,
                   file_size_reduction, method=None, ratio=None, in_memory=None):
    """Build a Safari cookie deletion result dict with a stable schema.

    Every branch returns the same set of keys; estimation fields default
    to None when not applicable (e.g. whole-file delete).
    """
    return {
        "total_deleted": total_deleted,
        "total_kept": total_kept,
        "skipped": skipped,
        "whole_file_deleted": whole_file_deleted,
        "file_size_reduction": file_size_reduction,
        "file_size_estimation_method": method,
        "file_size_reduction_ratio": ratio,
        "file_size_reduction_in_memory": in_memory,
    }


def _filter_safari_cookie_records(pages, keep_domains):
    """Split cookie records into kept and deleted sets by domain.

    A record is kept when its domain equals or is a subdomain of any
    domain in keep_domains.

    Returns (new_pages, total_before, kept_count, deleted_count).
    """
    total_before = 0
    kept_count = 0
    deleted_count = 0
    new_pages = []

    for page in pages:
        new_records = []
        for domain, record in page["records"]:
            total_before += 1
            keep = any(
                domain == d or domain.endswith("." + d)
                for d in keep_domains
            )
            if keep:
                kept_count += 1
                new_records.append((domain, record))
            else:
                deleted_count += 1
        # Safari never writes an empty page
        if new_records:
            new_pages.append({"records": new_records})

    return new_pages, total_before, kept_count, deleted_count


def _preview_safari_cookie_deletion(deleted_count, kept_count, total_before,
                                    original_size):
    """Build a preview result dict without modifying the file."""
    if kept_count == 0 and deleted_count > 0:
        return _cookie_result(
            total_deleted=deleted_count,
            total_kept=0,
            skipped=False,
            whole_file_deleted=True,
            file_size_reduction=original_size,
            method="whole_file",
        )

    ratio_estimate = 0
    if total_before > 0:
        ratio_estimate = int((deleted_count / total_before) * original_size)

    return _cookie_result(
        total_deleted=deleted_count,
        total_kept=kept_count,
        skipped=False,
        whole_file_deleted=False,
        file_size_reduction=ratio_estimate,
        method="ratio",
        ratio=ratio_estimate,
    )


def _apply_safari_cookie_deletion(path, new_pages, kept_count, deleted_count,
                                  original_size, shred_enabled, trailer):
    """Perform real deletion and return a result dict."""
    if deleted_count == 0:
        return _cookie_result(
            total_deleted=0,
            total_kept=kept_count,
            skipped=False,
            whole_file_deleted=False,
            file_size_reduction=0,
            method="actual",
        )

    if kept_count == 0:
        FileUtilities.delete(path, shred_enabled)
        return _cookie_result(
            total_deleted=deleted_count,
            total_kept=0,
            skipped=False,
            whole_file_deleted=True,
            file_size_reduction=original_size,
        )

    _write_safari_cookie_records(path, new_pages, trailer)

    new_size = _get_cookie_disk_size(path)
    return _cookie_result(
        total_deleted=deleted_count,
        total_kept=kept_count,
        skipped=False,
        whole_file_deleted=False,
        file_size_reduction=max(0, original_size - new_size),
        method="actual",
    )


def delete_safari_cookies(path, keep_list, really_delete=False):
    """Process Safari cookies with optional deletion based on keep list

    Args:
        path (str): Path to the cookies database file
        keep_list (set): Set of hosts to preserve (must not be empty)
        really_delete (bool): If True, perform actual deletion. If False, only preview.

    Returns:
        dict: Results dictionary with deletion statistics

    Raises:
        ValueError: If keep_list is empty
    """
    if not keep_list:
        raise ValueError("keep_list must not be empty")
    assert isinstance(keep_list, set)

    from bleachbit.Options import options
    shred_enabled = options.get('shred')

    original_size = _get_cookie_disk_size(path)
    if original_size <= 0:
        raise RuntimeError(
            f"cookies database is empty: {path}")

    pages, trailer = _read_safari_cookie_records(path)
    keep_domains = [str(d).lstrip('.').lower() for d in keep_list]

    new_pages, total_before, kept_count, deleted_count = \
        _filter_safari_cookie_records(pages, keep_domains)

    # Only a partial rewrite needs the trailer
    if trailer is None and kept_count and deleted_count:
        raise ValueError("unrecognized Safari cookies trailer")

    if not really_delete:
        return _preview_safari_cookie_deletion(
            deleted_count, kept_count, total_before, original_size)

    return _apply_safari_cookie_deletion(
        path, new_pages, kept_count, deleted_count,
        original_size, shred_enabled, trailer)
