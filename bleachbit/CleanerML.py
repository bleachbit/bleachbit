# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Create cleaners from CleanerML (markup language)
"""

# standard library
import configparser
import logging
import os
import re
import stat
import sys
import time
import xml.etree.ElementTree

# local import
import bleachbit
from bleachbit import IS_POSIX, IS_WINDOWS
from bleachbit.Action import ActionProvider, has_empty_home, has_empty_var
from bleachbit.FileUtilities import (
    _open_nofollow_fd, check_below, expand_glob_join, listdir,
    open_for_overwrite, root_owned_anchor, sandbox_root)
from bleachbit.General import boolstr_to_bool
from bleachbit.General import os_match as general_os_match
from bleachbit.Language import get_text as _
from bleachbit.PathUtils import is_world_writable, path_startswith
from bleachbit.PruneCleaners import parse_cleaner_xml
from bleachbit import Cleaner
if IS_WINDOWS:
    from bleachbit.Windows import read_registry_key

logger = logging.getLogger(__name__)

# Longest a CleanerML load runs before yielding to the GUI main loop
_YIELD_SECONDS = 0.05

"""Actions blocked for untrusted (user-writable) cleaners.

Deletion stays allowed, so blocking registry deletion too would buy nothing.
"""
UNTRUSTED_BLOCKED_COMMANDS = ('process', 'process.terminate')

# A real profiles.ini is a few KiB
_PROFILES_INI_MAX_BYTES = 1024 * 1024


class _ETSimpleTextNode:

    ELEMENT_NODE = 1
    TEXT_NODE = 3

    def __init__(self, data):
        self.nodeType = self.TEXT_NODE
        self.data = data


class _ETSimpleElementNode:

    ELEMENT_NODE = 1
    TEXT_NODE = 3

    def __init__(self, element):
        self._element = element
        self.nodeType = self.ELEMENT_NODE
        self.nodeName = element.tag

    def getAttribute(self, name):
        return self._element.attrib.get(name, '')

    def hasAttribute(self, name):
        return name in self._element.attrib

    @property
    def childNodes(self):
        nodes = []
        if self._element.text:
            nodes.append(_ETSimpleTextNode(self._element.text))
        for child in self._element:
            nodes.append(_ETSimpleElementNode(child))
            if child.tail:
                nodes.append(_ETSimpleTextNode(child.tail))
        return nodes


class _ETActionElementAdapter:

    def __init__(self, element):
        self._element = element

    def getAttribute(self, name):
        return self._element.attrib.get(name, '')

    def hasAttribute(self, name):
        return name in self._element.attrib


def _gettext_etree(element):
    """Return text like General.getText() would for minidom nodes."""
    if element is None:
        return ''
    rc = element.text or ''
    for child in element:
        rc += child.tail or ''
    return rc


def _toxml_etree(element):
    return xml.etree.ElementTree.tostring(element, encoding='unicode')


def default_vars():
    """Return default multi-value variables"""
    ret = {}
    if not IS_WINDOWS:
        return ret
    from bleachbit.Windows import get_windows_system_paths
    # Expand ProgramFiles to also be ProgramW6432, etc.
    wowvars = (('ProgramFiles', 'ProgramW6432'),
               ('CommonProgramFiles', 'CommonProgramW6432'))
    for v1, v2 in wowvars:
        # Remove None, if variable is not found.
        # Make list unique.
        mylist = list({x for x in (os.getenv(v1), os.getenv(v2)) if x})
        ret[v1] = mylist
    ret['WindowsSystem'] = get_windows_system_paths()
    return ret


def _is_mozilla_profile_dir(path):
    """Return True if path is a profile directory this process may clean.

    Rejects symlinks, junctions, world-writable or sticky directories,
    directories owned by another user and directories without prefs.js,
    so a bad Path= cannot widen the cleaning.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if IS_POSIX and (st.st_uid != os.geteuid()
                     or st.st_mode & (stat.S_IWOTH | stat.S_ISVTX)):
        return False
    try:
        return stat.S_ISREG(os.lstat(os.path.join(path, 'prefs.js')).st_mode)
    except OSError:
        return False


def _flatpak_persisted_dir(ini_path, app_dir):
    """Return the persisted home dir (such as .mozilla) holding a Flatpak
    app's profiles.ini, or None"""
    if app_dir is None or not path_startswith(
            app_dir, os.path.join(os.path.expanduser('~'), '.var', 'app')):
        return None
    first = os.path.relpath(ini_path, app_dir).split(os.sep, 1)[0]
    if first.startswith('.') and first not in (os.curdir, os.pardir):
        return first
    return None


def _map_flatpak_persisted(path, app_dir, persisted):
    """Map a path the Flatpak app sees under ~/<persisted> to the host"""
    home = os.path.expanduser('~')
    in_home = os.path.join(home, persisted)
    if path == in_home or path_startswith(path, in_home):
        return os.path.join(app_dir, os.path.relpath(path, home))
    return path


def _open_profiles_ini(path, flags):
    """Open a profiles.ini on POSIX without blocking on a FIFO

    Only a regular file of this user or root: as root the home may be a
    user's, whose file would name the directories root cleans. For the
    same reason root follows no link to it and takes no hard link.
    """
    root = os.geteuid() == 0
    if root:
        anchor = root_owned_anchor(path)
        if anchor is not None:
            check_below(anchor, path)
        fd = _open_nofollow_fd(path, flags)
    else:
        fd = os.open(path, flags | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or \
                st.st_uid not in (0, os.geteuid()) or \
                root and st.st_nlink > 1:
            raise PermissionError('not a regular file of this user')
    except OSError:
        os.close(fd)
        raise
    return fd


def mozilla_profile_dirs(ini_path):
    """Return the profile directories listed in a Mozilla profiles.ini"""
    try:
        with open(ini_path, 'rb',
                  opener=_open_profiles_ini if IS_POSIX else None) as f:
            data = f.read(_PROFILES_INI_MAX_BYTES)
    except OSError as e:
        logger.debug("cannot read %s: %s", ini_path, e)
        return []
    parser = configparser.ConfigParser(
        delimiters=('=',), interpolation=None, strict=False)
    try:
        parser.read_string(data.decode('utf-8-sig', errors='replace'))
    except configparser.Error as e:
        logger.warning("cannot parse %s: %s", ini_path, e)
        return []
    base_dir = os.path.dirname(ini_path)
    # A sandboxed app's profiles.ini must not send the cleaning outside it
    app_dir = sandbox_root(ini_path)
    persisted = _flatpak_persisted_dir(ini_path, app_dir)
    real_app_dir = os.path.realpath(app_dir) if app_dir else None
    ret = []
    for section in parser.sections():
        if not section.startswith('Profile'):
            continue
        path = parser.get(section, 'Path', fallback='')
        is_relative = parser.get(section, 'IsRelative', fallback='')
        # os.lstat() raises ValueError for a NUL byte
        if not path or '\0' in path:
            continue
        if is_relative == '1':
            path = os.path.join(base_dir, path)
        elif is_relative != '0' or not os.path.isabs(path):
            continue
        path = os.path.normpath(path)
        if is_relative == '0' and persisted is not None:
            path = _map_flatpak_persisted(path, app_dir, persisted)
        if real_app_dir is not None:
            real = os.path.realpath(path)
            if not path_startswith(real, real_app_dir):
                logger.debug("skipping profile %s outside %s", path, app_dir)
                continue
            # Spelled below the app's directory, or a link outside it that
            # leads back in would get the cleaning of a home folder
            path = os.path.normpath(os.path.join(
                app_dir, os.path.relpath(real, real_app_dir)))
        if _is_mozilla_profile_dir(path):
            ret.append(path)
        else:
            logger.debug("skipping profile %s from %s", path, ini_path)
    return ret


class CleanerML:

    """Create a cleaner from CleanerML"""

    def __init__(self, pathname, xlate_cb=None, trusted=True, used_ids=()):
        """Create cleaner from XML in pathname.

        If xlate_cb is set, use it as a callback for each
        translate-able string (untranslated, as in the XML).

        trusted is False for cleaners from user-writable directories;
        their command-execution actions are ignored.

        A cleaner whose ID is in used_ids gets nothing but its ID.
        """

        self.action = None
        self.trusted = trusted
        self.used_ids = used_ids
        self.ignored_commands = set()
        self.cleaner = Cleaner.Cleaner()
        self.option_id = None
        self.option_name = None
        self.option_description = None
        self.option_warning = None
        self.vars = default_vars()
        self.xlate_cb = xlate_cb
        if self.xlate_cb is None:
            self.xlate_mode = False
            self.xlate_cb = lambda x, y=None: None  # do nothing
        else:
            self.xlate_mode = True

        try:
            root_element = parse_cleaner_xml(pathname)
        except Exception as e:
            logger.error(
                "Error parsing CleanerML file %s with error %s", pathname, e)
            return

        if root_element.tag == 'cleaner':
            cleaner_element = root_element
        else:
            cleaner_element = root_element.find('.//cleaner')
            if cleaner_element is None:
                logger.error(
                    "Error parsing CleanerML file %s: missing <cleaner> element", pathname)
                return

        self.handle_cleaner(cleaner_element)

        if self.ignored_commands:
            commands = ', '.join(
                f"'{c}'" for c in sorted(self.ignored_commands))
            logger.warning(
                "ignoring %s actions from untrusted cleaner: %s",
                commands, pathname)

    def get_cleaner(self):
        """Return the created cleaner"""
        return self.cleaner

    def os_match(self, os_str, platform=sys.platform):
        """Return boolean whether operating system matches

        Keyword arguments:
        os_str -- the required operating system as written in XML
        platform -- used only for unit tests
        """
        # If in .pot-creation-mode, return true.
        if self.xlate_mode:
            return True

        return general_os_match(os_str, platform)

    def handle_cleaner(self, cleaner):
        """<cleaner> element"""
        self.cleaner.id = _checked_id(cleaner.attrib.get('id', ''))
        if self.cleaner.id in self.used_ids:
            # Its localizations would still apply to the System cleaner
            return
        if not self.os_match(cleaner.attrib.get('os', '')):
            return

        label = cleaner.find('label')
        if label is None:
            raise IndexError('missing <label> element')
        self.handle_cleaner_label(label)

        description = cleaner.find('description')
        if description is not None:
            self.handle_cleaner_description(description)

        for var in cleaner.findall('var'):
            self.handle_cleaner_var(var)

        for option in cleaner.findall('option'):
            try:
                self.handle_cleaner_option(option)
            except Exception:
                # TRANSLATORS: Error message shown in the log.
                # {cleaner_id} is the internal identifier of the cleaner.
                # {option_xml} is the XML snippet that caused the error.
                exc_msg = _(
                    "Error in handle_cleaner_option() for cleaner id = {cleaner_id}, option XML={option_xml}")
                logger.exception(exc_msg.format(
                    cleaner_id=self.cleaner.id, option_xml=_toxml_etree(option)))
        self.handle_cleaner_running(cleaner.findall('running'))
        self.handle_localizations(cleaner.findall('localizations'))

    def handle_cleaner_label(self, label):
        """<label> element under <cleaner>"""
        msgid = _gettext_etree(label)
        self.cleaner.name = _(msgid)
        translate = label.attrib.get('translate', '')
        if translate and boolstr_to_bool(translate):
            self.xlate_cb(msgid)

    def handle_cleaner_description(self, description):
        """<description> element under <cleaner>"""
        msgid = _gettext_etree(description)
        self.cleaner.description = _(msgid)
        translators = description.attrib.get('translators', '')
        self.xlate_cb(msgid, translators)

    def handle_cleaner_running(self, running_elements):
        """<running> element under <cleaner>"""
        # example: <running type="command">opera</running>
        for running in running_elements:
            if not self.os_match(running.attrib.get('os', '')):
                continue
            detection_type = running.attrib.get('type', '')
            value = _gettext_etree(running)
            same_user_attr = running.attrib.get('same_user')
            same_user = boolstr_to_bool(
                same_user_attr) if same_user_attr else False
            self.cleaner.add_running(detection_type, value, same_user)

    def handle_cleaner_option(self, option):
        """<option> element"""
        option_id = _checked_id(option.attrib.get('id', ''))
        if not self.os_match(option.attrib.get('os', '')):
            if option_id:
                self.cleaner.inactive_options.add(option_id)
            return
        self.option_id = option_id
        self.option_description = None
        self.option_name = None

        label = option.find('label')
        if label is None:
            raise IndexError('missing <label> under <option>')
        self.handle_cleaner_option_label(label)

        description = option.find('description')
        if description is None:
            raise IndexError('missing <description> under <option>')
        self.handle_cleaner_option_description(description)

        warning = option.find('warning')
        if warning is not None:
            self.handle_cleaner_option_warning(warning)
            if self.option_warning:
                self.cleaner.set_warning(self.option_id, self.option_warning)

        for action in option.findall('action'):
            self.handle_cleaner_option_action(action)

        self.cleaner.add_option(
            self.option_id, self.option_name, self.option_description)

    def handle_cleaner_option_label(self, label):
        """<label> element under <option>"""
        msgid = _gettext_etree(label)
        self.option_name = _(msgid)
        translate = label.attrib.get('translate', '')
        translators = label.attrib.get('translators', '')
        if not translate or boolstr_to_bool(translate):
            self.xlate_cb(msgid, translators)

    def handle_cleaner_option_description(self, description):
        """<description> element under <option>"""
        msgid = _gettext_etree(description)
        self.option_description = _(msgid)
        translators = description.attrib.get('translators', '')
        self.xlate_cb(msgid, translators)

    def handle_cleaner_option_warning(self, warning):
        """<warning> element under <option>"""
        msgid = _gettext_etree(warning)
        self.option_warning = _(msgid)
        translators = warning.attrib.get('translators', '')
        self.xlate_cb(msgid, translators)

    def handle_cleaner_option_action(self, action_node):
        """<action> element under <option>"""
        if not self.os_match(action_node.attrib.get('os', '')):
            return
        command = action_node.attrib.get('command', '')
        if command in UNTRUSTED_BLOCKED_COMMANDS and not self.trusted:
            # __init__ logs a summary warning once the whole file is parsed
            self.ignored_commands.add(command)
            logger.debug(
                "ignoring '%s' action from untrusted cleaner '%s'",
                command, self.cleaner.id or '?')
            return
        actionplugin = ActionProvider.plugins_by_key.get(command)
        if actionplugin is None:
            raise RuntimeError(f"Invalid command '{command}'")
        provider = actionplugin(
            _ETActionElementAdapter(action_node), self.vars)
        self.cleaner.add_action(self.option_id, provider)

    def handle_localizations(self, localization_nodes):
        """<localizations> element under <cleaner>"""
        if not IS_POSIX:
            return
        if self.trusted:
            from bleachbit import Unix
            for localization_node in localization_nodes:
                for child_element in list(localization_node):
                    Unix.locales.add_xml(
                        _ETSimpleElementNode(child_element))
        elif localization_nodes:
            # The rules would add to what the built-in option deletes
            self.ignored_commands.add('localizations')
        # Add a dummy action so the file isn't reported as unusable. A
        # cleaner whose options are all for another system stays loaded
        # by it too, which --except needs to know those options.
        self.cleaner.add_action('localization', ActionProvider(None))

    def handle_cleaner_var(self, var):
        r"""Handle one <var> element under <cleaner>.

        Example:

        <var name="basepath">
         <value search="glob">~/.config/f*</value>
         <value>~/.config/foo</value>
         <value>%AppData\foo</value>
         <value search="winreg" path="HKCU\Software\Valve\Steam" name="SteamPath"></value>
         <value search="mozilla.profiles">~/.mozilla/firefox</value>
         </var>

        mozilla.profiles reads profiles.ini in the given directories (a glob)
        and adds the profiles the earlier values did not already cover.
        """
        var_name = var.attrib.get('name', '')
        for value_element in var.findall('value'):
            if not self.os_match(value_element.attrib.get('os', '')):
                continue
            value_str = _gettext_etree(value_element)
            search_type = value_element.attrib.get('search', '')
            # Expanded here, so Action can no longer see an empty variable
            if search_type in ('glob', 'mozilla.profiles') and (
                    has_empty_var(value_str) or has_empty_home(
                        os.path.expandvars(value_str))):
                logger.debug('Skipping path with an empty variable: %s',
                             value_str)
                continue
            if search_type == 'glob':
                # Drop the trailing separator, or '$$var$$/x' becomes 'dir//x'
                value_list = [os.path.normpath(value)
                              for value in expand_glob_join(value_str, '')]
            elif search_type == 'winreg':
                if not IS_WINDOWS:
                    continue
                # pylint: disable-next=possibly-used-before-assignment
                value_list = read_registry_key(value_element.attrib.get(
                    'path', ''), value_element.attrib.get('name', ''))
                if value_list is None:
                    continue
                value_list = [value_list, ]
            elif search_type == 'mozilla.profiles':
                value_list = self._new_mozilla_profiles(var_name, value_str)
            else:
                value_list = [value_str, ]
            # An empty value, like an empty registry value, turns $$var$$/x into /x
            value_list = [value for value in value_list if value]
            if var_name in self.vars:
                # append
                self.vars[var_name] = value_list + self.vars[var_name]
            else:
                # initialize
                self.vars[var_name] = value_list

    def _new_mozilla_profiles(self, var_name, base_glob):
        """Return profiles from profiles.ini not already in the variable"""
        known = None
        ret = []
        for ini_path in expand_glob_join(base_glob, 'profiles.ini'):
            for path in mozilla_profile_dirs(ini_path):
                if known is None:
                    known = {os.path.normcase(os.path.realpath(known_path))
                             for known_path in self.vars.get(var_name, ())}
                key = os.path.normcase(os.path.realpath(path))
                if key not in known:
                    known.add(key)
                    ret.append(path)
        return ret


def reject_world_writable(pathname):
    """Warn and return True if the cleaner or its directory is world writable.

    Callers gate this on POSIX: the mode bits are meaningless on Windows.
    """
    if is_world_writable(pathname):
        # TRANSLATORS: Warning printed to the log. %s expands to the
        # path of the XML cleaner file that was skipped
        logger.warning(_("Ignoring cleaner because it is "
                         "world writable: %s"), pathname)
        return True
    if is_world_writable(os.path.dirname(pathname)):
        # TRANSLATORS: Warning printed to the log. %s expands to the
        # path of the XML cleaner file whose directory is world
        # writable.
        logger.warning(_("Ignoring cleaner because its directory is "
                         "world writable: %s"), pathname)
        return True
    return False


def list_cleanerml_files(local_only=False, system_only=False):
    """List CleanerML files

    The directories come in order of precedence (local, system, personal)
    and the files are sorted within each one.
    """
    cleanerdirs = ()
    if not system_only and bleachbit.local_cleaners_dir:
        # If the application is installed, locale_cleaners_dir is None.
        # If portable mode, local_cleaners_dir is under the directory of
        # `bleachbit.py`.
        cleanerdirs += (bleachbit.local_cleaners_dir, )
    if not local_only and bleachbit.system_cleaners_dir:
        cleanerdirs += (bleachbit.system_cleaners_dir, )
    # In portable mode on Windows, the personal directory is the local one.
    if not system_only and bleachbit.personal_cleaners_dir not in cleanerdirs:
        cleanerdirs += (bleachbit.personal_cleaners_dir, )
    check_world_writable = not IS_WINDOWS
    pathnames = (pathname for cleanerdir in cleanerdirs
                 for pathname in sorted(listdir(cleanerdir)))
    for pathname in pathnames:
        if not pathname.lower().endswith('.xml'):
            continue
        if check_world_writable:
            try:
                os.stat(pathname)
            except OSError as e:
                logger.warning('Could not read cleaner metadata %s: %s',
                               pathname, e)
                continue
            if reject_world_writable(pathname):
                continue
        yield pathname


def is_trusted_cleaner(pathname):
    """Return True if the cleaner file sits next to the application.

    The personal cleaners directory is user-writable, so a lower-integrity
    process could plant a cleaner there. The system and local cleaners
    directories are writable in portable mode and in the source tree, but so
    is the executable beside them, so distrusting them would gain nothing.
    In portable mode the personal cleaners directory is the local one.
    """
    trusted_dirs = [d for d in (bleachbit.system_cleaners_dir,
                                bleachbit.local_cleaners_dir) if d]
    pathname = os.path.normpath(os.path.abspath(pathname))
    for trusted_dir in trusted_dirs:
        trusted_dir = os.path.normpath(os.path.abspath(trusted_dir))
        if path_startswith(pathname, trusted_dir):
            return True
    return False


_ID_RE = re.compile(r'[A-Za-z0-9_.-]*')


def _checked_id(value):
    """Return a cleaner or option id, which becomes a configuration key"""
    if not _ID_RE.fullmatch(value):
        raise RuntimeError(f'invalid id: {value!r}')
    return value


def load_cleaners(cb_progress=lambda x: None, allow_local=True):
    """Scan for CleanerML and load them

    When two files share a cleaner id, the first one listed wins, so a
    personal cleaner cannot replace a bundled one.
    """
    if IS_POSIX:
        from bleachbit import Unix
        # handle_localizations() adds to this tree on every load
        Unix.locales = Unix.Locales()
    cleanerml_files = list(list_cleanerml_files(system_only=not allow_local))
    bleachbit.log_startup_time('CleanerML files listed')
    if not cleanerml_files:
        logger.debug('No CleanerML files to load.')
        return
    total_files = len(cleanerml_files)
    cb_progress(0.0)
    files_done = 0
    not_usable = []
    loaded = {'system': 'the built-in cleaner'}
    deadline = time.monotonic() + _YIELD_SECONDS
    for pathname in cleanerml_files:
        try:
            xmlcleaner = CleanerML(
                pathname, trusted=is_trusted_cleaner(pathname),
                used_ids=loaded)
        except Exception:
            # TRANSLATORS: Error message printed to the log.
            # %s expands to the path of the XML cleaner file
            logger.exception(_("Error reading cleaner: %s"), pathname)
        else:
            cleaner = xmlcleaner.get_cleaner()
            if cleaner.id in loaded:
                logger.warning('Ignoring cleaner %s because %s has the same id',
                               pathname, loaded[cleaner.id])
            elif cleaner.is_usable():
                Cleaner.backends[cleaner.id] = cleaner
                loaded[cleaner.id] = pathname
            elif cleaner.id:
                not_usable.append(cleaner.id)
            else:
                not_usable.append(os.path.basename(pathname))
        files_done += 1
        cb_progress(1.0 * files_done / total_files)
        if time.monotonic() >= deadline:
            yield True
            deadline = time.monotonic() + _YIELD_SECONDS
    if not_usable:
        logger.debug(
            "%d cleaners are not usable on this OS because they have no actions: %s", len(not_usable), ', '.join(not_usable))


def pot_fragment(msgid, pathname, translators=None):
    """Create a string fragment for generating .pot files"""
    msgid = msgid.replace('"', '\\"')  # escape quotation mark
    msgid = msgid.replace('\n', '\\n')  # a raw newline would end the entry
    if translators:
        translators = f"#. {' '.join(translators.split())}\n"
    else:
        translators = ""
    pathname = pathname.replace('\\', '/')
    return f'''{translators}#: {pathname}
msgid "{msgid}"
msgstr ""

'''


def create_pot():
    """Create a .pot for translation using gettext

    This function is called from the Makefile.

    Paths and newlines are normalized to Unix style.
    """

    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        raise RuntimeError('--pot is a developer option, not for root')
    # Relative to the source tree, not to the working directory
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pot = os.path.join(base, 'po', 'cleanerml.pot')
    with open_for_overwrite(pot, encoding='utf-8', newline='\n') as f:
        for pathname in listdir(os.path.join(base, 'cleaners')):
            if not pathname.lower().endswith(".xml"):
                continue
            strings = []
            try:
                CleanerML(pathname,
                          lambda newstr, translators=None, current_strings=strings:
                          current_strings.append([newstr, translators]))
            except Exception:
                logger.exception(_("Error reading cleaner: %s"), pathname)
                continue
            # As the .po files reference it, not by this checkout's path
            ref = '../cleaners/' + os.path.basename(pathname)
            for (string, translators) in strings:
                f.write(pot_fragment(string, ref, translators))
