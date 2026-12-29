# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Actions that perform cleaning
"""

# standard imports
import glob
import logging
import os
import posixpath
import re
from itertools import product

# first party imports
import bleachbit
from bleachbit import Command, FileUtilities, General, Special, DeepScan, Cookie as CookieMod, Process as ProcessMod  # mod=module
from bleachbit import FS_SCAN_RE_FLAGS, IS_MAC, IS_POSIX, IS_WINDOWS
from bleachbit.Constant import clean_file_label
from bleachbit.Cookie import load_keep_list
from bleachbit.Language import get_text as _

if IS_POSIX:
    from bleachbit import Unix

if IS_WINDOWS:
    from bleachbit import Windows

logger = logging.getLogger(__name__)

_GLOB_CHARS_RE = re.compile(r'[?*\[\]]')
_MULTI_VAR_RE = re.compile(r'\$\$[^$/\\]+\$\$')
# The tokens of ntpath.expandvars(): a quoted span, %%, %var%, $$, $var, ${var}
_NT_VAR_RE = re.compile(
    r"'[^']*'?|%(%|[^%]*%?)|\$(\$|[-\w]+|\{[^}]*\}?)", re.ASCII)
# posixpath's own pattern if it has one, point releases differ on an unclosed ${
_POSIX_VAR_RE = re.compile(
    getattr(posixpath, '_varpattern', r'\$(\w+|\{[^}]*\})'), re.ASCII)


def has_glob(s):
    """Checks whether the string contains any glob characters"""
    return _GLOB_CHARS_RE.search(s) is not None


def has_empty_var(path, nt=IS_WINDOWS):
    """Whether os.path.expandvars() reads a set but empty variable in path"""
    if '$' not in path and '%' not in path:
        return False
    for token in (_NT_VAR_RE if nt else _POSIX_VAR_RE).findall(path):
        percent, name = token if nt else ('', token)
        if percent:
            # %% is a literal %, and %var needs its closing %
            if percent == '%' or percent[-1] != '%':
                continue
            name = percent[:-1]
        elif name == '$':
            # $$ is a literal $, but ${$} is a variable
            continue
        elif name[:1] == '{':
            if name[-1] != '}':
                continue
            name = name[1:-1]
        if name and os.environ.get(name) == '':
            return True
    return False


def has_empty_home(path, nt=IS_WINDOWS):
    """Whether os.path.expanduser() reads a set but empty home in path"""
    if path[:1] != '~':
        return False
    if nt:
        name = 'USERPROFILE' if 'USERPROFILE' in os.environ else 'HOMEPATH'
    elif path[1:2] in ('', '/'):
        name = 'HOME'
    else:
        # ~user comes from the passwd database
        return False
    return os.environ.get(name) == ''


def expand_multi_var(s, variables):
    """Expand strings with potentially-multiple values.

    The placeholder is written in the format $$foo$$.

    The function always returns a list of one or more strings.
    """
    if not variables or s.find('$$') == -1:
        # The input string is missing $$ or no variables are given.
        return (s,)
    var_keys_used = []
    ret = []
    for var_key in variables.keys():
        sub = f'$${var_key}$$'
        if s.find(sub) > -1:
            var_keys_used.append(var_key)
    if not var_keys_used:
        # No matching variables used, so return input string unmodified.
        return (s,)
    # filter the dictionary to the keys used
    vars_used = {key: value for key,
                 value in variables.items() if key in var_keys_used}
    # create a product of combinations
    vars_product = (dict(zip(vars_used, x))
                    for x in product(*vars_used.values()))
    for var_set in vars_product:
        ms = s  # modified version of input string
        for var_key, var_value in var_set.items():
            sub = f'$${var_key}$$'
            ms = ms.replace(sub, var_value)
        ret.append(ms)
    if ret:
        return ret
    # The string has $$, but it did not match anything
    return (s,)

#
# Plugin framework
# https://martyalchin.com/2008/jan/10/simple-plugin-framework/
#


class PluginMount(type):

    """A simple plugin framework"""

    def __init__(cls, _name, _bases, _attrs):
        if not hasattr(cls, 'plugins'):
            cls.plugins = []
            cls.plugins_by_key = {}
        else:
            cls.plugins.append(cls)
            # Indexed here, not on demand: Cleaner and tests register later.
            action_key = getattr(cls, 'action_key', None)
            if action_key is not None:
                cls.plugins_by_key[action_key] = cls


class ActionProvider(metaclass=PluginMount):

    """Abstract base class for performing individual cleaning actions"""

    def __init__(self, action_node, path_vars=None):
        """Create ActionProvider from CleanerML <action>"""

    def get_deep_scan(self):
        """Return an iterable of deep scan searches (empty by default)"""
        return ()

    def get_commands(self):
        """Yield each command (which can be previewed or executed)"""


#
# base class
#
class FileActionProvider(ActionProvider):

    """Base class for providers which work on individual files"""
    action_key = '_file'
    CACHEABLE_SEARCHERS = ('walk.files',)
    # global cache <search_type, path, list_of_entries, complete>
    cache = ('nothing', '', tuple(), False)

    def __init__(self, action_element, path_vars=None):
        """Initialize file search"""
        ActionProvider.__init__(self, action_element, path_vars)
        self.regex = action_element.getAttribute('regex')
        assert (isinstance(self.regex, (str, type(None))))
        self.nregex = action_element.getAttribute('nregex')
        assert (isinstance(self.nregex, (str, type(None))))
        self.wholeregex = action_element.getAttribute('wholeregex')
        assert (isinstance(self.wholeregex, (str, type(None))))
        self.nwholeregex = action_element.getAttribute('nwholeregex')
        assert (isinstance(self.nwholeregex, (str, type(None))))
        self.search = action_element.getAttribute('search')
        self.object_type = action_element.getAttribute('type')
        if self.object_type not in ('', 'f', 'd') or (
                self.object_type == '' and action_element.hasAttribute('type') is True):
            raise RuntimeError(f"Invalid type='{self.object_type}'")
        self._set_paths(action_element.getAttribute('path'), path_vars)
        self.ds = None
        skip_open = action_element.getAttribute('skip_open')
        has_skip_open = bool(skip_open) or (
            action_element.hasAttribute('skip_open') is True)
        if 'deep' == self.search:
            if self.paths:
                self.ds = (self.paths[0], DeepScan.Search(
                    command=action_element.getAttribute('command'),
                    regex=self.regex, nregex=self.nregex,
                    wholeregex=self.wholeregex, nwholeregex=self.nwholeregex,
                    skip_open=General.boolstr_to_bool(skip_open) if has_skip_open else False))
            if len(self.paths) > 1:
                logger.warning(
                    # TRANSLATORS: Multi-value variables are explained
                    # in the online documentation. Basically, they are like
                    # an environment variable, but each multi-value variable
                    # can have multiple values. They're a way to make CleanerML
                    # files more concise.
                    _("Deep scan does not support multi-value variables."))
        elif has_skip_open:
            raise RuntimeError(
                "skip_open is only supported with search='deep'")
        # If the filter is not needed, bypass it for speed.
        self._use_fast_path = not any([self.object_type, self.regex, self.nregex,
                                       self.wholeregex, self.nwholeregex])

    def _set_paths(self, raw_path, path_vars):
        """Set the list of paths to work on"""
        if not raw_path:
            # A deep scan without a path starts at the home folder (Worker)
            self.paths = ['']
            return
        self.paths = []
        # expand special $$foo$$ which may give multiple values
        for path2 in expand_multi_var(raw_path, path_vars):
            # Check before expandvars(), which turns $$ into $ on Windows
            if _MULTI_VAR_RE.search(path2):
                logger.debug('Skipping path with an unresolved variable: %s',
                             path2)
                continue
            if IS_WINDOWS:
                paths = Windows.expand_windows_system_vars(path2)
            else:
                paths = (path2, )
            for path3 in paths:
                # An empty variable turns $FOO/cache into /cache
                if has_empty_var(path3) or has_empty_home(
                        expanded := os.path.expandvars(path3)):
                    logger.debug('Skipping path with an empty variable: %s',
                                 path3)
                    continue
                path3 = os.path.expanduser(expanded)
                # An unset variable leaves a relative path, which would
                # resolve against the working directory
                if not os.path.isabs(path3):
                    logger.debug('Skipping path with an unresolved variable: %s',
                                 path3)
                    continue
                if IS_WINDOWS:
                    # convert forward slash to backslash for compatibility with getsize()
                    # and for display
                    path3 = os.path.normpath(path3)
                # $XDG_CONFIG_HOME/foo and ~/.config/foo are usually the same
                if path3 not in self.paths:
                    self.paths.append(path3)

    @classmethod
    def invalidate_cache(cls):
        """Forget cached listings, which each subclass stores separately"""
        for plugin in cls.plugins:
            if issubclass(plugin, FileActionProvider):
                plugin.cache = FileActionProvider.cache

    def get_deep_scan(self):
        if self.ds is None:
            return
        yield self.ds

    def get_paths(self):
        """Yield each path the search finds"""
        for path, _top in self.get_paths_with_top():
            yield path

    def get_paths_with_top(self):
        """Yield (path, top), with top the directory walked, for delete()"""
        if self._use_fast_path:
            yield from self._get_paths()
        else:
            yield from self._get_paths_filtered()

    def _get_paths_filtered(self):
        """Process the filters: regex, nregex, type

        If a filter is defined and it fails to match, this function
        returns False. Otherwise, this function returns True."""

        # optimize tight loop, avoid slow python "."
        regex = self.regex
        nregex = self.nregex
        wholeregex = self.wholeregex
        nwholeregex = self.nwholeregex
        basename = os.path.basename
        object_type = self.object_type
        if self.regex:
            regex_c_search = re.compile(self.regex, FS_SCAN_RE_FLAGS).search
        else:
            regex_c_search = None

        if self.nregex:
            nregex_c_search = re.compile(self.nregex, FS_SCAN_RE_FLAGS).search
        else:
            nregex_c_search = None

        if self.wholeregex:
            wholeregex_c_search = re.compile(
                self.wholeregex, FS_SCAN_RE_FLAGS).search
        else:
            wholeregex_c_search = None

        if self.nwholeregex:
            nwholeregex_c_search = re.compile(
                self.nwholeregex, FS_SCAN_RE_FLAGS).search
        else:
            nwholeregex_c_search = None

        for path, top in self._get_paths():
            if regex and not regex_c_search(basename(path)):
                continue

            if nregex and nregex_c_search(basename(path)):
                continue

            if wholeregex and not wholeregex_c_search(path):
                continue

            if nwholeregex and nwholeregex_c_search(path):
                continue

            # A folder whose whole contents are excluded is excluded too
            if nwholeregex and 'd' == object_type and \
                    nwholeregex_c_search(path + os.sep):
                continue

            if object_type:
                if 'f' == object_type and not os.path.isfile(path):
                    continue
                if 'd' == object_type and not os.path.isdir(path):
                    continue

            yield path, top

    def _get_paths(self, paths=None):
        """Yield (path, top) per path found, top being the directory walked"""

        def top_for(path, pattern, pinned=None):
            """Return (path, top) for a by-name match, or None to skip it

            Inside a sandboxed app's own directory every component below
            it is checked, so a link the app planted is not followed. As
            root the same goes for what the pattern fixes, since other
            users may own what it matches.

            pinned keeps the tops of one glob, which like a walk pins each
            directory once.
            """
            root = anchor(path, pattern)
            if root is None and IS_WINDOWS:
                # pylint: disable-next=protected-access
                if not bleachbit.Windows._delete_parent_lock_needed(path):
                    # The user's own files, acted on by name as before
                    return path, None
                # The parent lock judges the path from what the cleaner
                # names, so a junction above that is the user's business
                # unless another process could have put it there
                prefix = fixed_prefix(pattern) or os.path.dirname(path)
                top = pinned.get(prefix) if pinned is not None else None
                if top is None:
                    # Unpinned, the lock anchors at the drive instead
                    top = FileUtilities.pin_top(
                        prefix,
                        follow=not bleachbit.Windows.untrusted_chain(prefix))
                    if pinned is not None and top is not None:
                        pinned[prefix] = top
                return path, top
            if root is None:
                return path, None
            top = pinned.get(root) if pinned is not None else None
            if top is None:
                top = FileUtilities.pin_system_top(root)
                if top is None:
                    logger.info('not pinning a link: %s', root)
                    return None
                if pinned is not None:
                    pinned[root] = top
            if os.path.dirname(path) == root:
                # No intermediate directory to check. The command decides
                # whether to unlink or refuse a link at the leaf.
                return path, top
            try:
                FileUtilities.check_below(top, path)
            except (OSError, ValueError) as e:
                resolved = inside_sandbox(top, path)
                if resolved is None:
                    logger.debug('skipping %s: %s', path, e)
                    return None
                path = resolved
            return path, top

        def inside_sandbox(top, path):
            """Resolve a path through links that stay in the app's sandbox

            A link the app can plant in its own directory can only point
            at its own files from there, such as snapd's current link.
            Elsewhere a link is refused, so None.
            """
            if FileUtilities.sandbox_root(path) != top:
                return None
            real_top = os.path.realpath(top)
            real = os.path.realpath(path)
            if not FileUtilities.path_startswith(real, real_top):
                return None
            # Spelled below top as given: top itself may sit behind a
            # link, such as /var on macOS
            resolved = os.path.join(top, os.path.relpath(real, real_top))
            try:
                FileUtilities.check_below(top, resolved)
            except (OSError, ValueError):
                return None
            return resolved

        def anchor(path, pattern):
            """Return the directory to anchor path at, or None"""
            root = FileUtilities.sandbox_root(path)
            if root is None and IS_POSIX and os.geteuid() == 0:
                root = fixed_prefix(pattern)
            if root is None or not FileUtilities.path_startswith(path, root):
                return None
            return root

        def warn_skipped_link(path):
            logger.warning(
                # TRANSLATORS: A folder link is a symbolic link or a Windows
                # junction. %s is the path of the link, not its destination.
                _("Skipped scanning this folder link while running as "
                  "administrator: %s\n"
                  "Run BleachBit without administrator privileges, or select "
                  "the folder the link points to."),
                FileUtilities.extended_path_undo(path))

        def walk(expanded, pattern, list_directories):
            """Yield (path, top) below the directory expanded

            Anchored like a glob match where another process may plant a
            link; elsewhere the directory itself is the top, a link at it
            followed only when root owns it.
            """
            # What is below a protected root such as /run may not be
            # protected itself
            # pylint: disable-next=protected-access
            if FileUtilities._is_system_critical_posix(expanded):
                return
            root = anchor(expanded, pattern) if IS_POSIX else None
            if root is None:
                if FileUtilities.is_privileged():
                    top = FileUtilities.pin_system_top(
                        expanded, on_link=warn_skipped_link)
                else:
                    top = FileUtilities.pin_home_top(expanded)
                if top is None:
                    logger.debug('not walking %s', expanded)
                    return
                for path in FileUtilities.children_in_directory(
                        top, list_directories):
                    yield path, top
                return
            top = FileUtilities.pin_system_top(root)
            if top is None:
                logger.info('not walking a link: %s', root)
                return
            expanded = FileUtilities.strip_trailing_sep(expanded)
            try:
                FileUtilities.check_below(top, expanded)
            except (OSError, ValueError) as e:
                resolved = inside_sandbox(top, expanded)
                if resolved is None:
                    logger.debug('not walking %s: %s', expanded, e)
                    return
                expanded = resolved
            for path, _st in FileUtilities.children_below(
                    expanded, list_directories, top=top):
                yield path, top

        def fixed_prefix(pattern):
            """Return the directory a pattern fixes before its wildcards"""
            pattern = FileUtilities.strip_trailing_sep(pattern)
            fixed = pattern
            while glob.has_magic(fixed):
                fixed = os.path.dirname(fixed)
                if not fixed:
                    return None
            if fixed != pattern:
                return fixed
            return os.path.dirname(pattern)

        def get_file(path):
            if os.path.lexists(path):
                found = top_for(path, path)
                if found is not None:
                    yield found

        def get_glob(pattern):
            pinned = {}
            for path in glob.iglob(pattern):
                found = top_for(path, pattern, pinned)
                if found is not None:
                    yield found

        def get_walk_all(top):
            """Delete files and directories inside a directory but not the top directory"""
            for expanded in glob.iglob(top):
                yield from walk(expanded, top, True)
                # This is a lint checker because this scenario may
                # indicate the cleaner developer made a mistake.
                if os.path.isfile(expanded):
                    logger.debug(
                        # TRANSLATORS: This is a lint-style warning that there seems to be a
                        # mild mistake in the CleanerML file because walk.all is expected to
                        # be used with directories instead of with files. Do not translate
                        # search="walk.all" and path="%s"
                        _('search="walk.all" used with regular file path="%s"'),
                        expanded,
                    )

        def get_walk_files(top):
            """Delete files inside a directory but not any directories"""
            for expanded in glob.iglob(top):
                yield from walk(expanded, top, False)

        def get_top(top):
            """Delete directory contents and the directory itself"""
            yield from get_walk_all(top)
            if os.path.exists(top):
                yield top, None

        if 'deep' == self.search:
            return

        search_functions = {
            'file': get_file,
            'glob': get_glob,
            'walk.all': get_walk_all,
            'walk.files': get_walk_files,
            'walk.top': get_top
        }

        if self.search not in search_functions:
            raise RuntimeError(f"Invalid search='{self.search}'")

        func = search_functions[self.search]

        if paths is None:
            paths = self.paths
        for input_path in paths:
            if self.search == 'glob' and not has_glob(input_path):
                # TRANSLATORS: This is a lint-style warning that the CleanerML file
                # specified a search for glob, but the path specified didn't have any
                # wildcard patterns. Therefore, maybe the developer either missed
                # the wildcard or should search using path="file" which does not
                # expect or support wildcards in the path.
                logger.debug(_('path="%s" is not a glob pattern'), input_path)

            # use cache, then go on with the other paths
            cache = self.__class__.cache
            if (self.search in self.CACHEABLE_SEARCHERS and cache[0] == self.search
                    and cache[1] == input_path and cache[3]):
                yield from cache[2]
                continue
            self.__class__.cache = ('cleared by', input_path, tuple(), False)

            # build new cache
            if self.search in self.CACHEABLE_SEARCHERS:
                entries = []
                self.__class__.cache = (
                    self.search, input_path, entries, False)
                for entry in func(input_path):
                    # A replay comes later, so it reads the size again
                    entries.append((str(entry[0]), entry[1]))
                    yield entry
                # Mark complete only once the walk finishes, so an
                # early-abandoned generator doesn't poison the cache
                self.__class__.cache = (self.search, input_path, entries, True)
            else:
                yield from func(input_path)

    def get_commands(self):
        raise NotImplementedError('not implemented')


#
# Action providers
#


class AptAutoclean(ActionProvider):

    """Action to run 'apt-get autoclean'"""
    action_key = 'apt.autoclean'

    def get_commands(self):
        assert IS_POSIX
        # If apt-get is not installed, then enable fast auto-hide.
        # The exe_exists() function is fast.
        if not FileUtilities.exe_exists(General.resolve_exe('apt-get')):
            return
        yield Command.Function(None,
                               # pylint: disable=possibly-used-before-assignment
                               Unix.apt_autoclean,
                               'apt-get autoclean')


class AptAutoremove(ActionProvider):

    """Action to run 'apt-get autoremove'"""
    action_key = 'apt.autoremove'

    def get_commands(self):
        if not FileUtilities.exe_exists(General.resolve_exe('apt-get')):
            return
        yield Command.Function(None,
                               Unix.apt_autoremove,
                               'apt-get autoremove')


class AptClean(ActionProvider):

    """Action to run 'apt-get clean'"""
    action_key = 'apt.clean'

    def get_commands(self):
        if not FileUtilities.exe_exists(General.resolve_exe('apt-get')):
            return
        yield Command.Function(None,
                               Unix.apt_clean,
                               'apt-get clean')


class ChromeAutofill(FileActionProvider):

    """Action to clean 'autofill' table in Google Chrome/Chromium"""
    action_key = 'chrome.autofill'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(
                path,
                Special.delete_chrome_autofill,
                clean_file_label(), top=top)


class ChromeDatabases(FileActionProvider):

    """Action to clean Databases.db in Google Chrome/Chromium"""
    action_key = 'chrome.databases_db'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(
                path,
                Special.delete_chrome_databases_db,
                clean_file_label(), top=top)


class ChromeFavicons(FileActionProvider):

    """Action to clean 'Favicons' file in Google Chrome/Chromium"""
    action_key = 'chrome.favicons'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(
                path,
                Special.delete_chrome_favicons,
                clean_file_label(), top=top)


class ChromeOrphanedFrameworkVersions(FileActionProvider):

    """Action to remove orphaned old version folders left behind under
    a Chromium-based browser's Contents/Frameworks/*.framework/Versions/
    on macOS, keeping only the one the 'Current' symlink points to."""
    action_key = 'macos.orphaned_framework_versions'

    def get_commands(self):
        if not IS_MAC:
            # This action only ever applies to macOS .app bundles;
            # 'Unix' may not even be imported on other platforms.
            return
        for versions_dir, search_top in self.get_paths_with_top():
            for orphan_path, top in Unix.orphaned_framework_versions(
                    versions_dir, search_top):
                yield Command.Delete(orphan_path, top=top)


class ChromeHistory(FileActionProvider):

    """Action to clean 'History' file in Google Chrome/Chromium"""
    action_key = 'chrome.history'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(
                path,
                Special.delete_chrome_history,
                clean_file_label(), top=top)


class ChromeKeywords(FileActionProvider):

    """Action to clean 'keywords' table in Google Chrome/Chromium"""
    action_key = 'chrome.keywords'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(
                path,
                Special.delete_chrome_keywords,
                clean_file_label(), top=top)


class Cookie(FileActionProvider):

    """Action to selectively clean cookies in Chromium/Mozilla browsers"""
    action_key = 'cookie'

    def _delete_sqlite_sidecars(self):
        """Find journals even when a previous cleanup removed the database."""
        if self.search not in ('file', 'glob') or self.object_type == 'd':
            return
        # A filter on the database name need not match its journals.
        if self.regex or self.nregex or self.wholeregex or self.nwholeregex:
            return
        # Only extend explicit SQLite database names. In particular, Safari
        # BinaryCookies and wildcard filenames must not pick up siblings.
        names = ('cookies.sqlite', 'Cookies', 'Extension Cookies')
        patterns = [path + suffix for path in self.paths
                    if os.path.basename(path) in names
                    for suffix in ('-wal', '-shm', '-journal')]
        for path, top in self._get_paths(patterns):
            if os.path.isfile(path):
                yield Command.DeleteAfter(path, path.rsplit('-', 1)[0], top=top)

    def get_commands(self):
        try:
            keep_list = load_keep_list()
        except (OSError, ValueError) as e:
            # Leave the cookies alone and count an error, but let the browser's other options run
            keep_path = os.path.join(bleachbit.options_dir,
                                     CookieMod.COOKIE_KEEP_LIST_FILENAME)
            yield Command.Fail(
                f'Cookies were not cleaned because the keep list cannot be read: {keep_path}: {e}')
            return

        if not keep_list:
            # If nothing is being kept, use regular delete for better performance
            for path, top in self.get_paths_with_top():
                yield Command.Delete(path, top=top)
            yield from self._delete_sqlite_sidecars()
            return

        # Otherwise, clean cookies using the keep list.
        for path, top in self.get_paths_with_top():
            def delete_func(p=path):
                # perform deletion; return value is ignored by Command.Function for file paths
                CookieMod.delete_cookies(p, keep_list, really_delete=True)
                return 0

            def preview_func(p=path):
                # return estimated file size reduction
                try:
                    result = CookieMod.delete_cookies(
                        p, keep_list, really_delete=False)
                    return result.get('file_size_reduction', 0)
                except Exception as e:
                    logger.warning(
                        'Cookie cleaning preview failed on %s: %s', p, e)
                    return 0

            yield Command.Function(
                path,
                delete_func,
                # TRANSLATORS: This is the name of a cleaning action. 'Clean' is a verb.
                # It shows in the log of actions performed.
                _('Clean cookies'),
                preview_func, top=top)


class Delete(FileActionProvider):

    """Action to delete files"""
    action_key = 'delete'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Delete(path, top=top)


class Ini(FileActionProvider):

    """Action to clean .ini configuration files"""
    action_key = 'ini'

    def __init__(self, action_element, path_vars=None):
        FileActionProvider.__init__(self, action_element, path_vars)
        self.section = action_element.getAttribute('section')
        self.parameter = action_element.getAttribute('parameter')
        if self.parameter == "":
            self.parameter = None

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Ini(path, self.section, self.parameter, top=top)


class Journald(ActionProvider):
    """Action to run 'journalctl --vacuum-time=1'"""
    action_key = 'journald.clean'

    def get_commands(self):
        # If journalctl is not installed, then enable fast auto-hide.
        if not FileUtilities.exe_exists(General.resolve_exe('journalctl')):
            return
        yield Command.Function(None, Unix.journald_clean, 'journalctl --vacuum-time=1')


class Json(FileActionProvider):

    """Action to clean JSON configuration files"""
    action_key = 'json'

    def __init__(self, action_element, path_vars=None):
        FileActionProvider.__init__(self, action_element, path_vars)
        self.address = action_element.getAttribute('address')

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Json(path, self.address, top=top)


class MozillaUrlHistory(FileActionProvider):

    """Action to clean Mozilla (Firefox) URL history in places.sqlite"""
    action_key = 'mozilla.url.history'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(path,
                                   Special.delete_mozilla_url_history,
                                   clean_file_label(),
                                   top=top)


class MozillaFavicons(FileActionProvider):

    """Action to clean Mozilla (Firefox) favicons in favicons.sqlite"""
    action_key = 'mozilla.favicons'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(path,
                                   Special.delete_mozilla_favicons,
                                   clean_file_label(),
                                   top=top)


class OfficeRegistryModifications(FileActionProvider):

    """Action to delete LibreOffice history"""
    action_key = 'office_registrymodifications'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(
                path,
                Special.delete_office_registrymodifications,
                clean_file_label(), top=top)


class Process(ActionProvider):

    """Action to run a process"""
    action_key = 'process'

    def __init__(self, action_element, path_vars=None):
        ActionProvider.__init__(self, action_element, path_vars)
        self.cmd = os.path.expandvars(action_element.getAttribute('cmd'))
        # by default, wait
        self.wait = True
        wait = action_element.getAttribute('wait')
        if wait and wait.lower()[0] in ('f', 'n'):
            # false or no
            self.wait = False

    def get_commands(self):

        def run_process():
            try:
                args = General.shell_split(self.cmd)
                (rc, stdout, stderr) = General.run_external(args, wait=self.wait)
            except Exception as e:
                raise RuntimeError(
                    f'Exception in external command\nCommand: {self.cmd}\nError: {str(e)}') from e
            if self.wait and 0 != rc:
                logger.warning('Command: %s\nReturn code: %d\nStdout: %s\nStderr: %s\n',
                               args, rc, stdout, stderr)
            return 0
        yield Command.Function(path=None, func=run_process,
                               # TRANSLATORS: %s is the command line to be executed
                               label=_("Run external command: %s") % self.cmd)


class ProcessTerminate(ActionProvider):

    """Action to terminate a process by executable name"""
    action_key = 'process.terminate'

    def __init__(self, action_element, path_vars=None):
        ActionProvider.__init__(self, action_element, path_vars)
        self.name = action_element.getAttribute('name')
        if not self.name:
            raise RuntimeError("process.terminate requires 'name' attribute")
        same_user_attr = action_element.getAttribute('same_user')
        self.same_user = (General.boolstr_to_bool(same_user_attr)
                          if same_user_attr else True)

    def get_commands(self):
        def terminate():
            ProcessMod.terminate_process(self.name, self.same_user)
            return 0
        yield Command.Function(
            path=None,
            func=terminate,
            # TRANSLATORS: Label in the log for an action that stops a running
            # process. 'Terminate' is a verb. {name} is the executable name
            # (for example, explorer.exe). Do not translate {name}.
            label=_("Terminate process: {name}").format(name=self.name))


class Shred(FileActionProvider):

    """Action to shred files (override preference)"""
    action_key = 'shred'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Shred(path, top=top)


class SqliteVacuum(FileActionProvider):

    """Action to vacuum SQLite databases"""
    action_key = 'sqlite.vacuum'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Function(
                path,
                FileUtilities.vacuum_sqlite3,
                # TRANSLATORS: Vacuum is a verb.  The term is jargon
                # from the SQLite database.  Microsoft Access uses
                # the term 'Compact Database' (which you may translate
                # instead).  Another synonym is 'defragment.'
                _('Vacuum'), top=top)


class Truncate(FileActionProvider):

    """Action to truncate files"""
    action_key = 'truncate'

    def get_commands(self):
        for path, top in self.get_paths_with_top():
            yield Command.Truncate(path, top=top)


class WinShellChangeNotify(ActionProvider):

    """Action to clean the Windows Registry"""
    action_key = 'win.shell.change.notify'

    def get_commands(self):
        assert IS_WINDOWS
        yield Command.Function(
            None,
            # pylint: disable=possibly-used-before-assignment
            Windows.shell_change_notify,
            # TRANSLATORS: This is the name of an action. 'Refresh' is a verb.
            _('Refresh Windows shell'))


class Winreg(ActionProvider):

    """Action to clean the Windows Registry"""
    action_key = 'winreg'

    def __init__(self, action_element, path_vars=None):
        ActionProvider.__init__(self, action_element, path_vars)
        self.keyname = action_element.getAttribute('path')
        self.name = action_element.getAttribute('name')
        self.excludekeys = []

    def get_commands(self):
        if IS_WINDOWS:
            yield Command.Winreg(self.keyname, self.name, self.excludekeys)


class YumCleanAll(ActionProvider):

    """Action to run 'yum clean all'"""
    action_key = 'yum.clean_all'

    def get_commands(self):
        # If yum is not installed, then enable fast auto-hide.
        if not FileUtilities.exe_exists(General.resolve_exe('yum')):
            return

        yield Command.Function(
            None,
            Unix.yum_clean,
            'yum clean all')


class DnfCleanAll(ActionProvider):

    """Action to run 'dnf clean all'"""
    action_key = 'dnf.clean_all'

    def get_commands(self):
        # If dnf is not installed, then enable fast auto-hide.
        if not FileUtilities.exe_exists(General.resolve_exe('dnf')):
            return

        yield Command.Function(
            None,
            Unix.dnf_clean,
            'dnf clean all')


class DnfAutoremove(ActionProvider):

    """Action to run 'dnf autoremove'"""
    action_key = 'dnf.autoremove'

    def get_commands(self):
        # If dnf is not installed, then enable fast auto-hide.
        if not FileUtilities.exe_exists(General.resolve_exe('dnf')):
            return

        yield Command.Function(
            None,
            Unix.dnf_autoremove,
            'dnf autoremove')


class PacmanCache(ActionProvider):

    """Action to run `paccache -rk0'"""
    action_key = 'pacman.cache'

    def get_commands(self):
        if not FileUtilities.exe_exists(General.resolve_exe('paccache')):
            return

        yield Command.Function(
            None,
            Unix.pacman_cache,
            'paccache -rk0')


class SnapDisabled(ActionProvider):

    """Action to remove disabled snaps"""
    action_key = 'snap.disabled'

    def get_commands(self):
        # If snap is not installed or snapd is not active, enable fast auto-hide.
        if not Unix.snapd_is_active():
            return
        yield Command.Function(
            None,
            Unix.snap_disabled_clean,
            'snap remove disabled',
            preview_func=Unix.snap_disabled_preview)
