# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Import Winapp2.ini files
"""

import configparser
import fnmatch
import glob
import logging
import os
import re
import time

import bleachbit
from bleachbit import Cleaner, IS_WINDOWS, Windows
from bleachbit.Action import _NT_VAR_RE, Delete, Winreg, has_empty_var
from bleachbit.CleanerML import reject_world_writable
from bleachbit.FileUtilities import detect_encoding
from bleachbit.Language import get_text as _

logger = logging.getLogger(__name__)


langsecref_map = {
    '3001': ('winapp2_internet_explorer', 'Internet Explorer'),
    '3005': ('winapp2_edge_classic', 'Microsoft Edge'),
    '3006': ('winapp2_edge_chromium', 'Microsoft Edge'),
    '3021': ('winapp2_applications', 'Applications'),
    '3022': ('winapp2_internet', 'Internet'),
    '3023': ('winapp2_multimedia', 'Multimedia'),
    '3024': ('winapp2_utilities', 'Utilities'),
    '3025': ('winapp2_windows', 'Microsoft Windows'),
    '3026': ('winapp2_mozilla', 'Firefox/Mozilla'),
    '3027': ('winapp2_opera', 'Opera'),
    '3028': ('winapp2_safari', 'Safari'),
    '3029': ('winapp2_google_chrome', 'Google Chrome'),
    '3030': ('winapp2_thunderbird', 'Thunderbird'),
    '3031': ('winapp2_windows_store', 'Windows Store'),
    '3033': ('winapp2_vivaldi', 'Vivaldi'),
    '3034': ('winapp2_brave', 'Brave'),
    # Section=Games (technically not langsecref)
    'Games': ('winapp2_games', 'Games')}


def _translated_category_names():
    """Return the translated langsecref_map names, keyed by cleaner ID"""
    return {
        # TRANSLATORS: This is cleaner name for cleaners imported from winapp2.ini
        'winapp2_applications': _('Applications'),
        # TRANSLATORS: This is cleaner name for cleaners imported from winapp2.ini
        'winapp2_internet': _('Internet'),
        # TRANSLATORS: This is cleaner name for cleaners imported from winapp2.ini
        'winapp2_multimedia': _('Multimedia'),
        # TRANSLATORS: This is cleaner name for cleaners imported from winapp2.ini
        'winapp2_utilities': _('Utilities'),
        # TRANSLATORS: Cleaner category name for games imported from winapp2.ini.
        'winapp2_games': _('Games')}


# Compiled once; these run for every section/filekey when importing winapp2.ini
_S2O_NONALNUM = re.compile(r'[^a-z0-9]')
_S2O_UNDERSCORES = re.compile(r'_+')
_S2O_EDGE_UNDERSCORE = re.compile(r'(^_|_$)')
_FNMATCH_END = re.compile(r'\\[Zz](\(\?ms\))?$')
_EXCLUDEKEY_TRAILING_SEP = re.compile(r'\\\\((?:\))?)$')
_WINAPP_VAR_SUBS = (
    (re.compile('%ProgramFiles%', re.IGNORECASE),
     ('%ProgramW6432%', '%ProgramFiles(x86)%')),
    (re.compile('%CommonProgramFiles%', re.IGNORECASE),
     ('%CommonProgramW6432%', '%CommonProgramFiles(x86)%')),
)


class _ActionNode:
    """Stand-in for a minidom <action> node, without the parse per key"""

    def __init__(self, attrs):
        self._attrs = attrs

    def getAttribute(self, name):
        return self._attrs.get(name, '')

    def hasAttribute(self, name):
        return name in self._attrs


def section2option(s):
    """Normalize section name to appropriate option name"""
    ret = _S2O_NONALNUM.sub('_', s.lower())
    ret = _S2O_UNDERSCORES.sub('_', ret)
    ret = _S2O_EDGE_UNDERSCORE.sub('', ret)
    return ret


def _langsecref_to_cleanerid(langsecref):
    """Return the BleachBit cleaner ID for a langsecref (or section name)"""
    # pre-defined, such as 3021
    if langsecref in langsecref_map:
        return langsecref_map[langsecref][0]
    # custom, such as games
    return 'winapp2_' + section2option(langsecref)


def _split_sections(lines):
    """Group lines so that each group after the first starts at a header"""
    chunk = []
    for line in lines:
        if line.startswith('[') and chunk:
            yield chunk
            chunk = []
        chunk.append(line)
    if chunk:
        yield chunk


def _noop_progress(_fraction):
    """Default progress callback used when one is not provided."""
    return None


# Longest a winapp2.ini load runs before yielding to the GUI main loop
_YIELD_SECONDS = 0.05


def detectos(required_ver, mock=False):
    """Returns boolean whether the detectos is compatible with the
    current operating system, or the mock version, if given."""
    # Do not compare as string because Windows 10 (build 10.0) comes after
    # Windows 8.1 (build 6.3).
    assert isinstance(required_ver, str)
    current_os = mock or Windows.parse_windows_build()
    required_ver = required_ver.strip()
    if '|' not in required_ver:
        # Exact version
        return Windows.parse_windows_build(required_ver) == current_os
    # Format of min|max
    req_parts = required_ver.split('|')
    req_min = req_parts[0]
    req_max = req_parts[1]
    if req_min and current_os < Windows.parse_windows_build(req_min):
        return False
    if req_max and current_os > Windows.parse_windows_build(req_max):
        return False
    return True


def winapp_expand_vars(pathname, skip_empty=False):
    """Expand environment variables using special Winapp2.ini rules

    Returns the list of candidate paths to try, at most three long. With
    skip_empty, a candidate that uses an empty variable is left out.
    """
    candidates = [pathname]
    # Winapp2.ini expands %ProgramFiles% to both Program Files folders
    for pattern, sub_repls in _WINAPP_VAR_SUBS:
        if pattern.match(pathname):
            candidates.extend(pattern.sub(sub_repl, pathname)
                              for sub_repl in sub_repls)
            break
    expanded = []
    for candidate in candidates:
        if skip_empty and has_empty_var(candidate):
            logger.debug('Skipping path with an empty variable: %s',
                         candidate)
            continue
        path = os.path.expandvars(candidate)
        # Skip a variable unset on 32-bit Windows, and the folder this
        # process already sees as %ProgramFiles%
        if path in expanded or \
                (candidate != pathname and path.startswith('%')):
            continue
        expanded.append(path)
    return expanded


def _has_unset_var(pathname):
    """Whether pathname has a %name% that is not set, as $name can be a folder"""
    for percent, _dollar in _NT_VAR_RE.findall(pathname):
        name = percent[:-1]
        if name and percent[-1] == '%' and os.environ.get(name) is None \
                and '\\' not in name and '/' not in name:
            return True
    return False


def detect_file(pathname):
    """Check whether a path exists for DetectFile#="""
    for expanded in winapp_expand_vars(pathname, skip_empty=True):
        for _i in glob.iglob(expanded):
            return True
    return False


def special_detect(code):
    """Check whether the SpecialDetect== software exists"""
    # The last two are used only for testing
    sd_keys = {'DET_CHROME': r'HKCU\Software\Google\Chrome',
               'DET_MOZILLA': r'HKCU\Software\Mozilla\Firefox',
               'DET_OPERA': r'HKCU\Software\Opera Software',
               'DET_THUNDERBIRD': r'HKLM\SOFTWARE\Clients\Mail\Mozilla Thunderbird',
               'DET_WINDOWS': r'HKCU\Software\Microsoft',
               'DET_SPACE_QUEST': r'HKCU\Software\Sierra Games\Space Quest'}
    if code in sd_keys:
        return Windows.detect_registry_key(sd_keys[code])
    logger.error('Unknown SpecialDetect=%s', code)
    return False


# fnmatch.translate() only got atomic groups (avoiding catastrophic
# regex backtracking) in Python 3.11, but BleachBit supports 3.8+, so
# cap the wildcard count instead of trusting the stdlib on older versions.
# TODO: drop this once the minimum supported Python is 3.11+
MAX_GLOB_WILDCARDS = 10


def _check_wildcard_count(pattern):
    """Raise if pattern has enough wildcards to risk a regex backtracking blowup"""
    wildcard_count = pattern.count('*') + pattern.count('?')
    if wildcard_count > MAX_GLOB_WILDCARDS:
        raise ValueError(f'too many wildcards in pattern: {pattern!r}')


def fnmatch_translate(pattern):
    """Same as the original without the end"""
    _check_wildcard_count(pattern)
    ret = fnmatch.translate(pattern)
    if ret.endswith('$'):
        return ret[:-1]
    # fnmatch.translate ends the regex with \Z before Python 3.14 and \z after
    return _FNMATCH_END.sub('', ret)


class Winapp:

    """Create cleaners from a Winapp2.ini-style file"""

    def __init__(self, pathname, cb_progress=_noop_progress, load_now=True,
                 option_ids=None):
        """Create cleaners from a Winapp2.ini-style file

        Pass load_now=False to drive load_sections() yourself, which lets a
        GUI caller keep painting between sections.

        Pass the option_ids of a file loaded earlier to keep the option IDs
        of its sections, so the cleaners of both can be merged by ID.
        """

        self.cleaners = {}
        self.cleaner_ids = []
        translated_names = _translated_category_names()
        for cleaner_id, name in set(langsecref_map.values()):
            self.add_section(
                cleaner_id, translated_names.get(cleaner_id, name))
        self.errors = 0
        self.parser = configparser.RawConfigParser()
        encoding = detect_encoding(pathname) or 'utf_8_sig'
        try:
            self.parser.read(pathname, encoding=encoding)
        except configparser.Error:
            self.parser = self._read_by_section(pathname, encoding)
        self.re_detect = re.compile(r'^detect(\d+)?$')
        self.re_detectfile = re.compile(r'^detectfile(\d+)?$')
        self.re_excludekey = re.compile(r'^excludekey(\d+)?$')
        # An app's sections repeat Detect keys; cache the probes for this load
        self._detect_cache = {}
        self.option_ids = self._assign_option_ids(option_ids or {})
        if not load_now:
            return
        for _dummy in self.load_sections(cb_progress):
            pass

    def _read_by_section(self, pathname, encoding):
        """Parse each section on its own, skipping the ones that fail

        Used when a duplicate or a stray line fails the whole-file parse.
        """
        parser = configparser.RawConfigParser()
        with open(pathname, encoding=encoding) as ini:
            for chunk in _split_sections(ini):
                chunk_parser = configparser.RawConfigParser()
                try:
                    chunk_parser.read_file(chunk, chunk[0].strip())
                except configparser.Error as e:
                    self.errors += 1
                    logger.error('skipping section in %s: %s', pathname, e)
                    continue
                for section in chunk_parser.sections():
                    if parser.has_section(section):
                        # Merging could pair one entry's Detect with the
                        # other's FileKeys, so keep the first
                        self.errors += 1
                        logger.error('skipping duplicate section %s in %s',
                                     section, pathname)
                        continue
                    parser.add_section(section)
                    for option, value in chunk_parser.items(section):
                        parser.set(section, option, value)
        return parser

    def _assign_option_ids(self, option_ids):
        """Map each (cleaner ID, section) to an option ID unique in its cleaner

        Undetected sections count too, so IDs ignore what is installed.
        A section already in option_ids keeps its ID.
        """
        option_ids = dict(option_ids)
        taken = {(lid, option_id)
                 for ((lid, _section), option_id) in option_ids.items()}
        for section in self.parser.sections():
            langsecref = self._langsecref(section)
            if langsecref is None:
                continue
            lid = _langsecref_to_cleanerid(langsecref)
            if (lid, section) in option_ids:
                continue
            base_id = option_id = section2option(section)
            suffix = 2
            while (lid, option_id) in taken:
                # as 'Notepad++ *' after 'Notepad *'; section2option() never
                # yields '__', so 'Notepad 2 *' keeps notepad_2
                option_id = f'{base_id}__{suffix}'
                suffix += 1
            taken.add((lid, option_id))
            option_ids[(lid, section)] = option_id
        return option_ids

    def _langsecref(self, section):
        """Return the langsecref (or section name) of a section, or None"""
        # there are two ways to specify sections: langsecref= and section=
        if self.parser.has_option(section, 'langsecref'):
            return self.parser.get(section, 'langsecref')
        if self.parser.has_option(section, 'section'):
            return self.parser.get(section, 'section')
        return None

    def load_sections(self, cb_progress=_noop_progress):
        """Parse each section, yielding so a GUI caller can keep painting"""
        sections = self.parser.sections()
        section_total_count = len(sections)
        section_done_count = 0
        deadline = time.monotonic() + _YIELD_SECONDS
        for section in sections:
            try:
                self.handle_section(section)
            except Exception:
                self.errors += 1
                logger.exception('parsing error in section %s', section)
            else:
                section_done_count += 1
                cb_progress(1.0 * section_done_count / section_total_count)
            if time.monotonic() >= deadline:
                yield True
                deadline = time.monotonic() + _YIELD_SECONDS

    def add_section(self, cleaner_id, name):
        """Add a section (cleaners)"""
        self.cleaner_ids.append(cleaner_id)
        self.cleaners[cleaner_id] = Cleaner.Cleaner()
        self.cleaners[cleaner_id].id = cleaner_id
        self.cleaners[cleaner_id].name = name
        assert name.strip() == name
        # TRANSLATORS: Description shown for a cleaner imported from winapp2.ini,
        # which is a database of cleaning definitions.
        self.cleaners[cleaner_id].description = _('Imported from winapp2.ini')
        # The detect() function in this module effectively does what
        # auto_hide() does, so this avoids redundant, slow processing.
        self.cleaners[cleaner_id].auto_hide_supported = False

    def section_to_cleanerid(self, langsecref):
        """Given a langsecref (or section name), find the internal
        BleachBit cleaner ID."""
        cleanerid = _langsecref_to_cleanerid(langsecref)
        if cleanerid not in self.cleaners:
            # never seen before
            self.add_section(cleanerid, langsecref)
        return cleanerid

    def excludekey_to_nwholeregex(self, excludekey):
        r"""Translate one ExcludeKey to CleanerML nwholeregex or return None for REG

        Supported examples
        FILE=%LocalAppData%\BleachBit\BleachBit.ini
        FILE=%LocalAppData%\BleachBit\|BleachBit.ini
        FILE=%LocalAppData%\BleachBit\|*.ini
        FILE=%LocalAppData%\BleachBit\|*.ini;*.bak
        PATH=%LocalAppData%\BleachBit\
        PATH=%LocalAppData%\BleachBit\|*.*
        REG|HKCU\Software\BleachBit
        """
        parts = excludekey.split('|')
        parts[0] = parts[0].upper()
        if parts[0] == 'REG':
            return None  # REG exclusions are handled separately

        # It would match nothing, and the files it should keep be deleted
        if has_empty_var(parts[1]) or _has_unset_var(parts[1]):
            raise ValueError(
                f'unresolved variable in ExcludeKey: {excludekey!r}')

        # the last part contains the filename(s)
        files = None
        files_regex = ''
        if len(parts) == 3:
            files = parts[2].split(';')
            if len(files) == 1:
                # one file pattern like *.* or *.log
                if files[0] == '*.*':
                    # exclude the whole folder, matching __make_file_provider
                    files = None
                else:
                    files_regex = fnmatch_translate(files[0])
            elif len(files) > 1:
                # multiple file patterns like *.log;*.bak
                files_regex = f"({'|'.join(fnmatch_translate(f) for f in files)})"

        # the middle part contains the file
        regexes = []
        for expanded in winapp_expand_vars(parts[1]):
            if IS_WINDOWS and expanded:
                # Spelled like the paths found, without doubled backslashes
                sep = '\\' if expanded.endswith(('\\', '/')) else ''
                expanded = os.path.normpath(expanded + '\\').rstrip('\\') + sep
            if files:
                # match one or more file types, directly in this tree or in any
                # sub folder
                regex = r'%s\\%s' % (
                    _EXCLUDEKEY_TRAILING_SEP.sub(r'\1', fnmatch_translate(expanded)), files_regex)
            else:
                # There is no third part, so this is either just a folder,
                # or sometimes the file is specified directly.
                regex = fnmatch_translate(expanded)
            regexes.append(regex)

        if len(regexes) == 1:
            return regexes[0]
        return f"({'|'.join(regexes)})"

    def _detect_cached(self, kind, probe, key):
        """Run a Detect probe, reusing the result within this load"""
        cache_key = (kind, key)
        if cache_key not in self._detect_cache:
            self._detect_cache[cache_key] = probe(key)
        return self._detect_cache[cache_key]

    def detect(self, section):
        """Check whether to show the section

        The logic:
        If the DetectOS does not match, the section is inactive.
        If any Detect or DetectFile matches, the section is active.
        If neither Detect or DetectFile was given, the section is active.
        Otherwise, the section is inactive.
        """
        if self.parser.has_option(section, 'detectos'):
            required_ver = self.parser.get(section, 'detectos')
            if not detectos(required_ver):
                return False
        any_detect_option = False
        if self.parser.has_option(section, 'specialdetect'):
            any_detect_option = True
            sd_code = self.parser.get(section, 'specialdetect')
            if special_detect(sd_code):
                return True
        for option in self.parser.options(section):
            if self.re_detect.match(option):
                # Detect= checks for a registry key
                any_detect_option = True
                key = self.parser.get(section, option)
                if self._detect_cached('reg', Windows.detect_registry_key, key):
                    return True
            elif self.re_detectfile.match(option):
                # DetectFile= checks for a file
                any_detect_option = True
                key = self.parser.get(section, option)
                if self._detect_cached('file', detect_file, key):
                    return True
        return not any_detect_option

    def handle_section(self, section):
        """Parse a section"""
        # check whether the section is active (i.e., whether it will be shown)
        if not self.detect(section):
            return
        # langsecref_num is 3021, games, etc.
        langsecref_num = self._langsecref(section)
        if langsecref_num is None:
            logger.error(
                'neither option LangSecRef nor Section found in section %s', section)
            return
        # find the BleachBit internal cleaner ID
        lid = self.section_to_cleanerid(langsecref_num)
        option_id = self.option_ids[(lid, section)]
        option_name = section.replace('*', '').strip()
        # Before the ExcludeKeys: if one fails, the option still keeps
        # load_cleaners() from using the system file's section instead
        self.cleaners[lid].add_option(option_id, option_name, '')
        # excludekeys ignores a file, path, or registry key
        # FILE/PATH exclusions use regex patterns for file matching
        # REG exclusions are handled separately as registry key patterns
        file_excludekeys = []
        reg_excludekeys = []
        section_options = self.parser.options(section)
        for option in section_options:
            if self.re_excludekey.match(option):
                excludekey_val = self.parser.get(section, option)
                nwholeregex = self.excludekey_to_nwholeregex(excludekey_val)
                if nwholeregex is None:
                    # REG exclusion: extract the registry path
                    parts = excludekey_val.split('|')
                    if len(parts) >= 2:
                        # allow a trailing backslash, as FILE and PATH do
                        reg_excludekeys.append(parts[1].rstrip('\\'))
                else:
                    file_excludekeys.append(nwholeregex)
        for option in section_options:
            if (
                option
                in {
                    "default",
                    "langsecref",
                    "section",
                    "detectos",
                    "specialdetect",
                }
                or self.re_detect.match(option)
                or self.re_detectfile.match(option)
                or self.re_excludekey.match(option)
            ):
                continue
            if option.startswith('filekey'):
                self.handle_filekey(
                    lid, section, option, file_excludekeys, option_id)
            elif option.startswith('regkey'):
                self.handle_regkey(
                    lid, section, option, reg_excludekeys, option_id)
            elif option == 'warning':
                self.cleaners[lid].set_warning(
                    option_id, self.parser.get(section, 'warning'))
            else:
                logger.warning(
                    'unknown option %s in section %s', option, section)

    def __make_file_provider(self, dirname, filename, recurse, removeself, excludekeys):
        """Change parsed FileKey to action provider"""
        attrs = {'command': 'delete'}
        dotfiles_path = None
        if recurse:
            search = 'walk.files'
            path = dirname
            if filename == '*.*':
                if removeself:
                    search = 'walk.all'
            else:
                attrs['regex'] = f'^{fnmatch_translate(filename)}$'
        else:
            search = 'glob'
            if filename == '*.*':
                # Windows matches every file, but glob wants a dot in the
                # name and skips names that start with one
                path = os.path.join(dirname, '*')
                dotfiles_path = os.path.join(dirname, '.*')
                attrs['type'] = 'f'
            else:
                path = os.path.join(dirname, filename)
            if path.find('*') == -1:
                search = 'file'
        if excludekeys:
            if len(excludekeys) > 1:
                # multiple
                exclude_str = f"({'|'.join(excludekeys)})"
            else:
                # just one
                exclude_str = excludekeys[0]
            attrs['nwholeregex'] = exclude_str
        attrs['search'] = search
        attrs['path'] = path
        yield Delete(_ActionNode(attrs))
        if dotfiles_path:
            yield Delete(_ActionNode({**attrs, 'path': dotfiles_path}))
        if removeself:
            search = 'file'
            if dirname.find('*') > -1:
                search = 'glob'
            yield Delete(_ActionNode({'command': 'delete', 'search': search,
                                      'path': dirname, 'type': 'd'}))

    def handle_filekey(self, lid, ini_section, ini_option, excludekeys, option_id):
        """Parse a FileKey# option.

        Section is [Application Name] and option is the FileKey#"""
        elements = self.parser.get(
            ini_section, ini_option).strip().split('|')
        # Expanded here, so Action can no longer see an empty variable
        dirnames = winapp_expand_vars(elements.pop(0), skip_empty=True)
        # An empty folder would become the root below
        dirnames = [dirname for dirname in dirnames if dirname]
        filenames = ""
        if elements:
            filenames = elements.pop(0)
        recurse = False
        removeself = False
        for element in elements:
            element = element.upper()
            if element == 'RECURSE':
                recurse = True
            elif element == 'REMOVESELF':
                recurse = True
                removeself = True
            else:
                logger.warning(
                    'unknown file option %s in section %s', element, ini_section)
        for filename in filenames.split(';'):
            for dirname in dirnames:
                # If dirname is a drive letter it needs a special treatment on Windows:
                # https://www.reddit.com/r/learnpython/comments/gawqne/why_cant_i_ospathjoin_on_a_drive_letterc/
                if os.path.splitdrive(dirname)[0] == dirname:
                    dirname = f'{dirname}{os.path.sep}'
                for provider in self.__make_file_provider(dirname, filename, recurse, removeself, excludekeys):
                    self.cleaners[lid].add_action(option_id, provider)

    def handle_regkey(self, lid, ini_section, ini_option, reg_excludekeys, option_id):
        """Parse a RegKey# option"""
        elements = self.parser.get(
            ini_section, ini_option).strip().split('|')
        # A trailing backslash would keep the subkeys from matching below
        path = elements[0].rstrip('\\')

        # Check if this registry key is excluded (exact match or starts with exclusion)
        normalized_path = path.upper().replace('\\', '\\\\')
        for exclude_path in reg_excludekeys:
            # Normalize paths for comparison
            normalized_exclude = exclude_path.upper().replace('\\', '\\\\')
            # Check if the path matches the exclusion (exact match or starts with exclusion)
            if normalized_path == normalized_exclude or \
               normalized_path.startswith(normalized_exclude + '\\\\'):
                logger.debug('Skipping excluded registry key: %s', path)
                return

        attrs = {'command': 'winreg', 'path': path}
        if len(elements) == 2:
            attrs['name'] = elements[1]
        provider = Winreg(_ActionNode(attrs))
        provider.excludekeys = reg_excludekeys
        self.cleaners[lid].add_action(option_id, provider)

    def get_cleaners(self):
        """Return the created cleaners"""
        for cleaner_id in self.cleaner_ids:
            if self.cleaners[cleaner_id].is_usable():
                yield self.cleaners[cleaner_id]


def list_winapp_files():
    """List winapp2.ini files"""
    check_world_writable = not IS_WINDOWS
    for dirname in (bleachbit.personal_cleaners_dir, bleachbit.system_cleaners_dir):
        fname = os.path.join(dirname, 'winapp2.ini')
        if not os.path.exists(fname):
            continue
        if check_world_writable and reject_world_writable(fname):
            continue
        yield fname


def _merge_cleaner(cleaner, other):
    """Add to cleaner the options of other that it does not have yet"""
    added = set(other.options) - set(cleaner.options)
    for option_id in added:
        (name, description) = other.options[option_id]
        cleaner.add_option(option_id, name, description)
        warning = other.get_warning(option_id)
        if warning:
            cleaner.set_warning(option_id, warning)
    for (option_id, action) in other.actions:
        if option_id in added:
            cleaner.add_action(option_id, action)


def load_cleaners(cb_progress=_noop_progress):
    """Scan for winapp2.ini files and load them"""
    cb_progress(0.0)
    loaded = {}
    option_ids = {}
    for pathname in list_winapp_files():
        try:
            inicleaner = Winapp(
                pathname, load_now=False, option_ids=option_ids)
            option_ids = inicleaner.option_ids
            yield True
            yield from inicleaner.load_sections(cb_progress)
        except Exception:
            logger.exception(
                "Error reading winapp2.ini cleaner '%s'", pathname)
        else:
            for cleaner_id, cleaner in inicleaner.cleaners.items():
                # The personal file comes first, so its entries win,
                # even the ones left without actions
                if cleaner_id in loaded:
                    _merge_cleaner(loaded[cleaner_id], cleaner)
                else:
                    loaded[cleaner_id] = cleaner
                if loaded[cleaner_id].is_usable():
                    Cleaner.backends[cleaner_id] = loaded[cleaner_id]
        yield True
