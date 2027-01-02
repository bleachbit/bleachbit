# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test cases for module CleanerML
"""

# standard imports
import glob
import json
import os
import re
import shutil
import stat
import sys
from unittest import mock
from xml.etree import ElementTree

# first party imports
import bleachbit
from tests import common
from bleachbit import Cleaner, Command, IS_POSIX, IS_WINDOWS
from bleachbit.CleanerML import (
    CleanerML,
    boolstr_to_bool,
    create_pot,
    default_vars,
    list_cleanerml_files,
    load_cleaners,
    pot_fragment)
from bleachbit.General import os_match as general_os_match
from bleachbit.Options import options
from bleachbit.Process import ProcessInfo, process_cache


class CleanerMLTestCase(common.BleachbitTestCase):
    """Test cases for CleanerML"""

    def run_all(self, xmlcleaner, really_delete):
        """Helper function to execute all options in a cleaner"""
        for (option_id, __name) in xmlcleaner.cleaner.get_options():
            for cmd in xmlcleaner.cleaner.get_commands(option_id):
                for result in cmd.execute(really_delete):
                    common.validate_result(self, result, really_delete)

    def _get_xmlcleaner(self):
        """Helper for CleanerML*()"""
        xmlcleaner = CleanerML("doc/example_cleaner.xml")
        self.assertIsInstance(xmlcleaner, CleanerML)
        self.assertIsInstance(xmlcleaner.cleaner, Cleaner.Cleaner)
        return xmlcleaner

    def test_CleanerML(self):
        """Unit test for class CleanerML"""
        xmlcleaner = self._get_xmlcleaner()
        # preview
        self.run_all(xmlcleaner, False)

    @common.skipUnlessDestructive
    def test_CleanerML_destructive(self):
        """Unit test the destructive parts of class CleanerML"""
        xmlcleaner = self._get_xmlcleaner()
        # really delete
        self.run_all(xmlcleaner, True)

    def test_android_studio_macos_vars(self):
        """On macOS, the macos and unix values must not repeat a path"""
        with mock.patch(
                'bleachbit.CleanerML.general_os_match',
                lambda os_str, _platform: general_os_match(os_str, 'darwin')):
            xmlc = CleanerML('cleaners/android_studio.xml')
        for var_name in ('gradle_home', 'android_home', 'as_cache', 'as_logs'):
            values = xmlc.vars.get(var_name, [])
            self.assertEqual(len(values), len(set(values)), var_name)

    def _bundled_option_paths(self, cleaner_id, option_id, platform=sys.platform):
        """Return the paths an option of a bundled cleaner would touch"""
        cleaner = self._load_real_cleaner_as(f'{cleaner_id}.xml', platform)
        # glob values end in a separator, so a path can hold '//'
        return [os.path.normpath(cmd.path)
                for cmd in cleaner.get_commands(option_id)]

    def _bundled_option(self, cleaner_id, option_id):
        """Return the XML element of an option of a bundled cleaner"""
        root = ElementTree.parse(
            os.path.join('cleaners', f'{cleaner_id}.xml')).getroot()
        return root.find(f"option[@id='{option_id}']")

    def _bundled_cleaner_detects(self, cleaner_id, platform, exename):
        """Return whether a bundled cleaner treats exename as its app running"""
        cleaner = self._load_real_cleaner_as(f'{cleaner_id}.xml', platform)
        procs = (ProcessInfo(1234, exename, True),)
        with mock.patch.object(process_cache, 'get', return_value=procs), \
                mock.patch('bleachbit.Process.IS_WINDOWS', platform == 'win32'):
            return cleaner.is_process_running()

    def test_boolstr_to_bool(self):
        """Unit test for boolstr_to_bool()"""
        tests = [('True', True),
                 ('False', False)]

        for (arg, output) in tests:
            self.assertEqual(boolstr_to_bool(arg), output)
            self.assertEqual(boolstr_to_bool(arg.lower()), output)
            self.assertEqual(boolstr_to_bool(arg.upper()), output)

    def test_claude_session_keeps_memory(self):
        """Claude > Session keeps the per-project auto-memory"""
        project = os.path.join(self.tempdir, '.claude',
                               'projects', '-tmp-proj')
        transcript = os.path.join(project, 'abc.jsonl')
        memory = os.path.join(project, 'memory', 'MEMORY.md')
        common.touch_file(transcript)
        common.touch_file(memory)
        env = {'HOME': self.tempdir, 'USERPROFILE': self.tempdir}
        with mock.patch.dict(os.environ, env):
            cleaner = CleanerML('cleaners/claude.xml').get_cleaner()
        paths = [path for option_id, action in cleaner.actions
                 if option_id == 'session' for path in action.get_paths()]
        self.assertIn(transcript, paths)
        self.assertNotIn(memory, paths)
        self.assertNotIn(os.path.dirname(memory), paths)

    def test_claude_memory(self):
        """Claude > Auto memory deletes only the per-project auto-memory"""
        home = self.mkdtemp(prefix='bleachbit-claude-memory')
        project = os.path.join(home, '.claude', 'projects', '-tmp-proj')
        common.touch_file(os.path.join(project, 'abc.jsonl'))
        memory = os.path.join(project, 'memory', 'MEMORY.md')
        common.touch_file(memory)
        env = {'HOME': home, 'USERPROFILE': home}
        with mock.patch.dict(os.environ, env):
            cleaner = CleanerML('cleaners/claude.xml').get_cleaner()
        paths = [path for option_id, action in cleaner.actions
                 if option_id == 'memory' for path in action.get_paths()]
        self.assertEqual([memory, os.path.dirname(memory)], paths)

    def test_pot_fragment_one_line(self):
        """A newline in a string or a translator note cannot add a .pot line"""
        fragment = pot_fragment('a\nb "c"', 'x.xml', 'note\nmore')
        self.assertEqual(fragment,
                         '#. note more\n#: x.xml\nmsgid "a\\nb \\"c\\""\n'
                         'msgstr ""\n\n')

    @common.skipIfWindows
    def test_create_pot_refuses_root(self):
        """create_pot() is a developer option, not for root"""
        with mock.patch('os.geteuid', return_value=0):
            with self.assertRaises(RuntimeError):
                create_pot()

    def test_create_pot(self):
        """Unit test for create_pot()"""
        os.chdir('po')
        try:
            create_pot()
            with open('cleanerml.pot', encoding='utf-8') as f:
                refs = [line for line in f if line.startswith('#: ')]
        finally:
            os.chdir('..')
        self.assertTrue(refs)
        for ref in refs:
            self.assertTrue(ref.startswith('#: ../cleaners/'), ref)

    def test_default_vars_windows_system(self):
        """Unit test WindowsSystem in default_vars()"""
        env = {
            'ProgramFiles': r'C:\Program Files (x86)',
            'ProgramW6432': r'C:\Program Files',
        }
        with mock.patch('bleachbit.CleanerML.IS_WINDOWS', True), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch('bleachbit.Windows.get_system_windows_directory',
                           return_value=r'C:\Windows'), \
                mock.patch('bleachbit.Windows.ARCH_BITS', 32):
            variables = default_vars()
        self.assertEqual(
            [r'C:\Windows\Sysnative', r'C:\Windows\SysWOW64'],
            variables['WindowsSystem'])

    @common.skipUnlessLinux
    def test_dnf_running(self):
        """The DNF and yum cleaners notice a running dnf or yum"""
        for path in ('cleaners/dnf.xml', 'cleaners/yum.xml'):
            cleaner = CleanerML(path).get_cleaner()
            for name in ('dnf', 'dnf4', 'dnf5', 'yum'):
                procs = (ProcessInfo(1234, name, False),)
                with mock.patch('bleachbit.Process.process_cache.get', return_value=procs):
                    self.assertTrue(cleaner.is_process_running(), (path, name))

    @common.skipUnlessLinux
    def test_geary_paths_listed_once(self):
        """Geary lists each path once under the default XDG directories"""
        env = {'HOME': self.tempdir,
               'XDG_CACHE_HOME': os.path.join(self.tempdir, '.cache'),
               'XDG_DATA_HOME': os.path.join(self.tempdir, '.local', 'share')}
        common.touch_file(os.path.join(
            env['XDG_CACHE_HOME'], 'geary', 'a.bin'))
        common.touch_file(os.path.join(
            env['XDG_DATA_HOME'], 'geary', 'acct', 'attachments', 'x.bin'))
        with mock.patch.dict(os.environ, env):
            cleaner = CleanerML('cleaners/geary.xml').get_cleaner()
        for option_id in ('cache', 'attachments'):
            with self.subTest(option_id=option_id):
                paths = [path for oid, action in cleaner.actions
                         if oid == option_id for path in action.get_paths()]
                self.assertTrue(paths)
                self.assertEqual(len(paths), len(set(paths)))

    def test_list_cleanerml_files(self):
        """Unit test for list_cleanerml_files()"""
        for pathname in list_cleanerml_files():
            self.assertExists(pathname)

    @common.skipIfWindows
    def test_list_cleanerml_files_vanished(self):
        """list_cleanerml_files() skips a cleaner deleted after listdir()

        The world-writable check is POSIX only, so this race does not exist
        on Windows.
        """
        dirname = self.mkdtemp(prefix='bleachbit-cleanerml-vanished')
        real_fn = os.path.join(dirname, 'real.xml')
        self.write_file(real_fn, contents=b'<cleaner id="test"/>')
        os.chmod(real_fn, 0o600)
        ghost_fn = os.path.join(dirname, 'ghost.xml')
        with mock.patch('bleachbit.CleanerML.listdir',
                        return_value=iter([ghost_fn, real_fn])):
            self.assertEqual(list(list_cleanerml_files()), [real_fn])

    def test_load_cleaners(self):
        """Unit test for load_cleaners()"""
        # normal
        list(load_cleaners())

        # should catch exception with invalid XML
        pcd = bleachbit.personal_cleaners_dir
        bleachbit.personal_cleaners_dir = self.mkdtemp(
            prefix='bleachbit-cleanerml-load')
        self.write_file(os.path.join(bleachbit.personal_cleaners_dir, 'invalid.xml'),
                        contents=b'<xml><broken>')
        list(load_cleaners())
        shutil.rmtree(bleachbit.personal_cleaners_dir)
        bleachbit.personal_cleaners_dir = pcd

    def test_load_cleaners_yields_by_time(self):
        """load_cleaners() yields on a deadline, not once per file"""
        with mock.patch.object(bleachbit.CleanerML, '_YIELD_SECONDS', 3600):
            self.assertEqual(list(load_cleaners()), [])
        with mock.patch.object(bleachbit.CleanerML, '_YIELD_SECONDS', 0):
            self.assertEqual(len(list(load_cleaners())),
                             len(list(list_cleanerml_files())))

    def test_load_cleaners_same_id(self):
        """A personal cleaner does not replace a bundled one with the same id

        Swap the directory names so the result cannot come from sorting paths.
        """
        xml_str = ('<cleaner id="test_same_id"><label>{label}</label>'
                   '<option id="o"><label>O</label><description>D</description>'
                   '<action command="delete" search="file" path="{base}/nonexistent"/>'
                   '</option></cleaner>')
        self.addCleanup(Cleaner.backends.pop, 'test_same_id', None)
        for personal_name, system_name in (('a', 'b'), ('b', 'a')):
            with self.subTest(personal=personal_name, system=system_name):
                base = self.mkdtemp(prefix='bleachbit-cleanerml-same-id')
                dirs = {'personal': os.path.join(base, personal_name),
                        'system': os.path.join(base, system_name)}
                for label, dirname in dirs.items():
                    os.mkdir(dirname, 0o700)
                    fn = os.path.join(dirname, 'same_id.xml')
                    self.write_file(fn, text=xml_str.format(
                        label=label, base=base))
                    os.chmod(fn, 0o600)
                with mock.patch.multiple(bleachbit,
                                         personal_cleaners_dir=dirs['personal'],
                                         system_cleaners_dir=dirs['system'],
                                         local_cleaners_dir=None), \
                        self.assertLogs('bleachbit.CleanerML', level='WARNING'):
                    list(load_cleaners())
                self.assertEqual(
                    'system', Cleaner.backends['test_same_id'].name)

    def test_mozilla_password_backup(self):
        """The backup goes too, or the browser restores the passwords from it"""
        for cleaner_id in ('firefox', 'librewolf', 'thunderbird', 'waterfox',
                           'zen'):
            with self.subTest(cleaner_id=cleaner_id):
                option = self._bundled_option(cleaner_id, 'passwords')
                self.assertNotIn('os', option.attrib)
                self.assertEqual([
                    {'command': 'delete', 'search': 'file',
                     'path': f'$$profile$$/{name}'}
                    for name in ('logins.json', 'logins-backup.json')],
                    [action.attrib for action in option.findall('action')
                     if '/logins' in action.get('path')])

    def test_chromium_encrypted_sessions(self):
        """Chromium-based browsers can keep the sessions in a second folder"""
        for cleaner_id in ('brave', 'chromium', 'google_chrome', 'helium',
                           'microsoft_edge', 'opera', 'vivaldi'):
            with self.subTest(cleaner_id=cleaner_id):
                option = self._bundled_option(cleaner_id, 'session')
                self.assertNotIn('os', option.attrib)
                actions = [
                    {**action.attrib, 'path': action.get('path').rstrip('/')}
                    for action in option.findall('action')
                    if '/Sessions' in action.get('path')]
                # no os attribute, so they run on every platform
                self.assertEqual([
                    {'command': 'delete', 'search': 'walk.all',
                     'path': f'$$profile$$/{name}'}
                    for name in ('Sessions', 'Sessions_Encrypted')], actions)

    def test_file_search_has_no_wildcard(self):
        """search="file" takes the name literally"""
        found = []
        for name in sorted(os.listdir('cleaners')):
            if not name.endswith('.xml'):
                continue
            root = ElementTree.parse(os.path.join('cleaners', name)).getroot()
            found.extend(
                (name, action.get('path')) for action in root.iter('action')
                if action.get('search') == 'file'
                and re.search('[*?]', action.get('path', '')))
        self.assertEqual([], found)

    def test_options_have_actions(self):
        """No option is shown on a platform where it has no action"""
        for name in sorted(os.listdir('cleaners')):
            if not name.endswith('.xml'):
                continue
            for platform in ('darwin', 'linux', 'win32'):
                with self.subTest(name=name, platform=platform):
                    cleaner = self._load_real_cleaner_as(name, platform)
                    with_action = {
                        option_id for option_id, _ in cleaner.actions}
                    self.assertEqual(
                        set(), set(cleaner.options) - with_action)

    def test_load_cleaners_system_id(self):
        """A personal cleaner does not replace the built-in System cleaner"""
        base = self.mkdtemp()
        self.mkdir(os.path.join(base, 'locale'))
        self.mkdir(os.path.join(base, 'locale', 'fr'))
        fn = self.write_file(
            os.path.join(base, 'system.xml'),
            text='<cleaner id="system"><label>Fake</label>'
            '<option id="tmp"><label>O</label><description>D</description>'
            f'<action command="delete" search="file" path="{base}/nonexistent"/>'
            '</option><localizations>'
            f'<path location="{base}/locale" filter="*"/>'
            '</localizations></cleaner>')
        os.chmod(fn, 0o600)
        marker = object()
        with mock.patch.dict(Cleaner.backends, {'system': marker}), \
                mock.patch.multiple(bleachbit, personal_cleaners_dir=base,
                                    system_cleaners_dir=None,
                                    local_cleaners_dir=None), \
                self.assertLogs('bleachbit.CleanerML', level='WARNING'):
            list(load_cleaners())
            self.assertIs(marker, Cleaner.backends['system'])
        if IS_POSIX:
            from bleachbit import Unix
            self.assertEqual([], list(Unix.locales.localization_paths(['en'])))

    def test_load_cleaners_bad_id(self):
        """A cleaner whose id cannot be a configuration key is skipped"""
        xml_str = ('<cleaner id="{cid}"><label>L</label>'
                   '<option id="o"><label>O</label><description>D</description>'
                   '<action command="delete" search="file" path="{base}/none"/>'
                   '</option></cleaner>')
        self.addCleanup(Cleaner.backends.pop, 'test_good_id', None)
        base = self.mkdtemp(prefix='bleachbit-cleanerml-bad-id')
        personal = self.mkdir(os.path.join(base, 'personal'))
        os.chmod(personal, 0o700)
        for name, cid in (('bad.xml', 'a=b'), ('good.xml', 'test_good_id')):
            fn = os.path.join(personal, name)
            self.write_file(fn, text=xml_str.format(cid=cid, base=base))
            os.chmod(fn, 0o600)
        with mock.patch.multiple(bleachbit, personal_cleaners_dir=personal,
                                 system_cleaners_dir=os.path.join(base, 'x'),
                                 local_cleaners_dir=None), \
                self.assertLogs('bleachbit.CleanerML', level='ERROR'):
            list(load_cleaners())
        self.assertIn('test_good_id', Cleaner.backends)
        self.assertNotIn('a=b', Cleaner.backends)

    def test_load_cleaners_invalid_utf8(self):
        """Unit test for load_cleaners() with invalid UTF-8 encoding"""
        pcd = bleachbit.personal_cleaners_dir
        bleachbit.personal_cleaners_dir = self.mkdtemp(
            prefix='bleachbit-cleanerml-utf8')
        self.write_file(os.path.join(bleachbit.personal_cleaners_dir, 'broken_encoding.xml'),
                        contents=b'<cleaner id="poison">\n\xff\xfe\xfd Broken\n')
        list(load_cleaners())
        shutil.rmtree(bleachbit.personal_cleaners_dir)
        bleachbit.personal_cleaners_dir = pcd

    @common.skipUnlessLinux
    def test_load_cleaners_twice_localizations(self):
        """Reloading cleaners does not add the localization rules again"""
        from bleachbit import Unix
        tempdir = self.mkdtemp(prefix='bleachbit-cleanerml-loc')
        os.makedirs(os.path.join(tempdir, 'share', 'locale', 'fr'))
        cleaners_dir = os.path.join(tempdir, 'cleaners')
        os.mkdir(cleaners_dir)
        self.write_file(os.path.join(cleaners_dir, 'loc.xml'), text=(
            '<cleaner id="loctest" os="linux"><label>x</label><localizations>'
            f'<path location="{tempdir}/share"><path location="locale" filter="*"/></path>'
            '</localizations></cleaner>'))
        with mock.patch.object(bleachbit, 'personal_cleaners_dir',
                               os.path.join(tempdir, 'personal')), \
                mock.patch.object(bleachbit, 'local_cleaners_dir', None), \
                mock.patch.object(bleachbit, 'system_cleaners_dir', cleaners_dir), \
                mock.patch.object(Unix, 'locales', Unix.Locales()), \
                mock.patch.dict(Cleaner.backends):
            list(load_cleaners())
            list(load_cleaners())
            # pylint: disable-next=protected-access
            self.assertEqual(len(Unix.locales._paths.children), 1)
            paths = list(Unix.locales.localization_paths(['en']))
        self.assertEqual(
            paths, [os.path.join(tempdir, 'share', 'locale', 'fr')])

    def test_untrusted_process_action(self):
        """A process action is ignored for an untrusted cleaner"""
        xml_str = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<cleaner id="test_untrusted">\n'
            '  <label>Test</label>\n'
            '  <description>Test</description>\n'
            '  <option id="opt">\n'
            '    <label>Opt</label>\n'
            '    <description>Opt</description>\n'
            '    <action command="delete" search="file" path="test-does-not-exist"/>\n'
            '    <action command="process" cmd="calc.exe"/>\n'
            '    <action command="process.terminate" name="calc.exe"/>\n'
            '  </option>\n'
            '</cleaner>\n')
        fn = os.path.join(self.mkdtemp(prefix='bleachbit-cleanerml-trust'),
                          'planted.xml')
        self.write_file(fn, text=xml_str)

        def action_classes(cleaner):
            return [a.__class__.__name__ for (_option_id, a) in cleaner.actions]

        trusted = action_classes(CleanerML(fn, trusted=True).cleaner)
        self.assertIn('Process', trusted)
        self.assertIn('ProcessTerminate', trusted)

        # The delete action stays; only the process actions are dropped
        untrusted = action_classes(CleanerML(fn, trusted=False).cleaner)
        self.assertNotIn('Process', untrusted)
        self.assertNotIn('ProcessTerminate', untrusted)
        self.assertIn('Delete', untrusted)

    @common.skipIfWindows
    def test_untrusted_localizations(self):
        """An untrusted cleaner adds nothing to the built-in localizations"""
        from bleachbit import Unix
        base = self.mkdtemp()
        locale_dir = os.path.join(base, 'locale', 'fr')
        os.makedirs(locale_dir)
        fn = self.write_file(os.path.join(base, 'loc.xml'), text=(
            '<cleaner id="test_untrusted_loc"><label>x</label><localizations>'
            f'<path location="{base}/locale" filter="*"/>'
            '</localizations></cleaner>'))
        with mock.patch.object(Unix, 'locales', Unix.Locales()):
            with self.assertLogs('bleachbit.CleanerML', level='WARNING'):
                CleanerML(fn, trusted=False)
            self.assertEqual(
                [], list(Unix.locales.localization_paths(['en'])))
            CleanerML(fn)
            self.assertEqual(
                [locale_dir], list(Unix.locales.localization_paths(['en'])))

    @common.skipIfWindows
    def test_untrusted_cleaner_for_another_system(self):
        """An untrusted cleaner with no option for this system stays loaded"""
        fn = self.write_file(os.path.join(self.mkdtemp(), 'other.xml'), text=(
            '<cleaner id="test_untrusted_other"><label>x</label>'
            '<option id="windows_only" os="windows"><label>O</label>'
            '<description>D</description>'
            '<action command="delete" search="file" path="C:/none"/>'
            '</option></cleaner>'))
        for trusted in (True, False):
            with self.subTest(trusted=trusted):
                cleaner = CleanerML(fn, trusted=trusted).get_cleaner()
                self.assertTrue(cleaner.is_usable())
                self.assertEqual({'windows_only'}, cleaner.inactive_options)

    def test_option_named_like_dummy_action(self):
        """An option with the id of the dummy action runs its own actions"""
        base = self.mkdtemp()
        target = self.write_file(os.path.join(base, 'file'))
        fn = self.write_file(os.path.join(base, 'loc.xml'), text=(
            '<cleaner id="test_option_localization"><label>x</label>'
            '<option id="localization"><label>O</label>'
            '<description>D</description>'
            f'<action command="delete" search="file" path="{target}"/>'
            '</option></cleaner>'))
        for trusted in (True, False):
            with self.subTest(trusted=trusted):
                cleaner = CleanerML(fn, trusted=trusted).get_cleaner()
                self.assertEqual([target], [
                    cmd.path for cmd in cleaner.get_commands('localization')])

    def test_untrusted_winreg_action_allowed(self):
        """A winreg action is kept even for an untrusted cleaner"""
        xml_str = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<cleaner id="test_untrusted_winreg">\n'
            '  <label>Test</label>\n'
            '  <description>Test</description>\n'
            '  <option id="opt">\n'
            '    <label>Opt</label>\n'
            '    <description>Opt</description>\n'
            '    <action command="delete" search="file" path="test-does-not-exist"/>\n'
            '    <action command="winreg" path="HKCU\\Software\\BleachBitTest"/>\n'
            '  </option>\n'
            '</cleaner>\n')
        fn = os.path.join(self.mkdtemp(prefix='bleachbit-cleanerml-trust'),
                          'planted_winreg.xml')
        self.write_file(fn, text=xml_str)

        def action_classes(cleaner):
            return [a.__class__.__name__ for (_option_id, a) in cleaner.actions]

        for trusted in (True, False):
            actions = action_classes(CleanerML(fn, trusted=trusted).cleaner)
            self.assertIn('Winreg', actions)
            self.assertIn('Delete', actions)

    def test_untrusted_actions_warn_once_per_file(self):
        """Ignored actions are summarized in one warning, not one per action"""
        actions = '\n'.join(
            f'    <action command="process" cmd="calc{i}.exe"/>'
            for i in range(10))
        xml_str = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<cleaner id="test_untrusted_many">\n'
            '  <label>Test</label>\n'
            '  <description>Test</description>\n'
            '  <option id="opt">\n'
            '    <label>Opt</label>\n'
            '    <description>Opt</description>\n'
            f'{actions}\n'
            '  </option>\n'
            '</cleaner>\n')
        fn = os.path.join(self.mkdtemp(prefix='bleachbit-cleanerml-trust-log'),
                          'planted_many.xml')
        self.write_file(fn, text=xml_str)

        with self.assertLogs('bleachbit.CleanerML', level='WARNING') as cm:
            CleanerML(fn, trusted=False)
        self.assertEqual(len(cm.output), 1)
        self.assertIn("'process'", cm.output[0])

    def test_is_trusted_cleaner(self):
        """Files shipped next to the application are trusted"""
        from bleachbit.CleanerML import is_trusted_cleaner
        system_dir = bleachbit.system_cleaners_dir
        self.assertTrue(is_trusted_cleaner(
            os.path.join(system_dir, 'example.xml')))
        self.assertFalse(is_trusted_cleaner(
            os.path.join(bleachbit.personal_cleaners_dir, 'example.xml')))

    def test_is_trusted_cleaner_portable(self):
        """In portable mode the personal cleaners dir is the local one"""
        from bleachbit.CleanerML import is_trusted_cleaner
        app_dir = self.mkdtemp(prefix='bleachbit-portable')
        cleaners_dir = os.path.join(app_dir, 'cleaners')
        with mock.patch.multiple(
                'bleachbit',
                local_cleaners_dir=cleaners_dir,
                personal_cleaners_dir=cleaners_dir,
                system_cleaners_dir=os.path.join(app_dir, 'share', 'cleaners')):
            self.assertTrue(is_trusted_cleaner(
                os.path.join(cleaners_dir, 'winapp2.ini')))
            self.assertFalse(is_trusted_cleaner(
                os.path.join(app_dir, 'elsewhere', 'winapp2.ini')))

    def test_rejects_dtd(self):
        """A CleanerML file with a DTD is rejected (entity-expansion defense)"""
        xml_str = (
            '<?xml version="1.0"?>\n'
            '<!DOCTYPE cleaner [ <!ENTITY x "y"> ]>\n'
            '<cleaner id="dtd_test">\n'
            '  <label>Test</label>\n'
            '  <description>Test</description>\n'
            '</cleaner>\n')
        fn = os.path.join(self.mkdtemp(prefix='bleachbit-cleanerml-dtd'),
                          'dtd.xml')
        self.write_file(fn, text=xml_str)
        xmlcleaner = CleanerML(fn)
        self.assertFalse(xmlcleaner.cleaner.is_usable())

    def test_nvalid_utf8(self):
        """Test CleanerML() with invalid UTF-8 encoding

        It should fail gracefully.
        """
        fn = os.path.join(self.mkdtemp(prefix='bleachbit-cleanerml-utf8'),
                          'broken.xml')
        self.write_file(fn, contents=b'<cleaner id="poison">\n\xff\xfe\xfd\n')
        xmlcleaner = CleanerML(fn)
        self.assertIsInstance(xmlcleaner, CleanerML)
        self.assertFalse(xmlcleaner.cleaner.is_usable())

    def test_utf8_non_ascii(self):
        """Test CleanerML() with UTF-8 non-ASCII text

        It should load successfully.
        """
        xml_str = """<?xml version="1.0" encoding="UTF-8"?>
<cleaner id="test_utf8">
    <label>Test</label>
    <!-- 中文注释 -->
    <option id="opt">
        <label>测试标签</label>
        <description>测试描述</description>
        <action search="file" command="delete" path="C:\\中文路径\\file.txt"/>
    </option>
</cleaner>
"""
        fn = os.path.join(self.mkdtemp(prefix='bleachbit-cleanerml-utf8'),
                          'utf8.xml')
        self.write_file(fn, contents=xml_str.encode('utf-8'))
        xmlcleaner = CleanerML(fn)
        self.assertIsInstance(xmlcleaner, CleanerML)
        self.assertTrue(xmlcleaner.cleaner.is_usable())
        self.assertEqual('测试标签', xmlcleaner.cleaner.options['opt'][0])
        self.assertEqual('测试描述',
                         xmlcleaner.cleaner.options['opt'][1])
        commands = list(xmlcleaner.cleaner.get_commands('opt'))
        self.assertEqual(0, len(commands))

    def test_os_match(self):
        """Unit test for os_match"""
        xmlcleaner = CleanerML("doc/example_cleaner.xml")

        # blank always matches
        self.assertTrue(xmlcleaner.os_match(""))

        # as Linux
        self.assertFalse(xmlcleaner.os_match('windows', 'linux'))
        self.assertTrue(xmlcleaner.os_match('linux', 'linux'))
        self.assertTrue(xmlcleaner.os_match('unix', 'linux'))

        # as Windows
        self.assertFalse(xmlcleaner.os_match('linux', 'win32'))
        self.assertFalse(xmlcleaner.os_match('unix', 'win32'))
        self.assertTrue(xmlcleaner.os_match('windows', 'win32'))

        # as macOS (canonical name)
        self.assertTrue(xmlcleaner.os_match('macos', 'darwin'))
        self.assertTrue(xmlcleaner.os_match('bsd', 'darwin'))
        self.assertTrue(xmlcleaner.os_match('unix', 'darwin'))
        self.assertFalse(xmlcleaner.os_match('linux', 'darwin'))
        self.assertFalse(xmlcleaner.os_match('windows', 'darwin'))

        # as FreeBSD
        self.assertTrue(xmlcleaner.os_match('unix', 'freebsd'))
        self.assertTrue(xmlcleaner.os_match('bsd', 'freebsd'))
        self.assertTrue(xmlcleaner.os_match('freebsd', 'freebsd'))
        self.assertFalse(xmlcleaner.os_match('linux', 'freebsd'))
        self.assertFalse(xmlcleaner.os_match('windows', 'freebsd'))

        # "darwin" is accepted as a deprecated alias for "macos"
        with self.assertLogs('bleachbit.General', level='WARNING'):
            self.assertTrue(xmlcleaner.os_match('darwin', 'darwin'))

        # comma-separated list with negation (positive tokens OR'd, negative tokens excluded)
        cases = [
            ('unix,!macos', 'linux', True),
            ('unix,!macos', 'freebsd', True),
            ('unix,!macos', 'darwin', False),
            ('unix,!macos', 'win32', False),
            ('!macos', 'win32', True),
            ('linux , unix', 'linux', True),
            ('!macos', 'darwin', False),
            ('linux,freebsd', 'linux', True),
            ('linux,freebsd', 'freebsd', True),
            ('linux,freebsd', 'darwin', False),
            ('linux,freebsd', 'win32', False),
            ('!macos,!windows', 'linux', True),
            ('!macos,!windows', 'darwin', False),
            ('!macos,!windows', 'win32', False),
        ]
        for os_attr, platform, expected in cases:
            with self.subTest(os=os_attr, platform=platform):
                self.assertEqual(expected,
                                 xmlcleaner.os_match(os_attr, platform))

        # unrecognized tokens log a warning and fail closed: a positive
        # token is a non-match and a negated token disqualifies
        unknown_cases = [
            ('posix', 'linux', False),
            ('posix', 'win32', False),
            ('!posix', 'win32', False),
            ('!hal9000', 'linux', False),
            ('linux,hal9000', 'linux', True),
            ('windows,!hal9000', 'win32', False),
        ]
        for os_attr, platform, expected in unknown_cases:
            with self.subTest(os=os_attr, platform=platform):
                with self.assertLogs('bleachbit.General', level='WARNING'):
                    self.assertEqual(expected,
                                     xmlcleaner.os_match(os_attr, platform))

        # as unknown operating system
        with self.assertRaisesRegex(RuntimeError, 'Unknown operating system: hal9000'):
            xmlcleaner.os_match('linux', 'hal9000')
        with self.assertRaisesRegex(RuntimeError, 'Unknown operating system: hal9000'):
            xmlcleaner.os_match('!macos', 'hal9000')

    def test_option_os_filter(self):
        """Unit test for <option os="..."> filtering

        An option with an os attribute that does not match the current
        platform should not be registered on the cleaner.
        """
        xml_str = f"""<?xml version="1.0" encoding="UTF-8"?>
<cleaner id="test_option_os">
    <label>Test</label>
    <option id="always">
        <label>Always</label>
        <description>Delete the files</description>
        <action search="file" command="delete" path="{self.tempdir}/always.log"/>
    </option>
    <option id="windows_only" os="windows">
        <label>Windows only</label>
        <description>Delete the files</description>
        <action search="file" command="delete" path="{self.tempdir}/windows.log"/>
    </option>
    <option id="linux_only" os="linux">
        <label>Linux only</label>
        <description>Delete the files</description>
        <action search="file" command="delete" path="{self.tempdir}/linux.log"/>
    </option>
    <option id="mac_only" os="macos">
        <label>macOS only</label>
        <description>Delete the files</description>
        <action search="file" command="delete" path="{self.tempdir}/mac.log"/>
    </option>
</cleaner>
"""
        cml_path = os.path.join(self.tempdir, 'test_option_os.xml')
        self.write_file(cml_path, xml_str.encode(sys.getdefaultencoding()))

        xmlc = CleanerML(cml_path)
        # The unfiltered option is always present.
        self.assertIn('always', xmlc.cleaner.options)
        # The remaining options are conditionally available.
        if bleachbit.IS_LINUX:
            self.assertNotIn('mac_only', xmlc.cleaner.options)
            self.assertNotIn('windows_only', xmlc.cleaner.options)
            self.assertIn('linux_only', xmlc.cleaner.options)
        elif bleachbit.IS_WINDOWS:
            self.assertIn('windows_only', xmlc.cleaner.options)
            self.assertNotIn('linux_only', xmlc.cleaner.options)
            self.assertNotIn('mac_only', xmlc.cleaner.options)
        elif bleachbit.IS_MAC:
            self.assertNotIn('windows_only', xmlc.cleaner.options)
            self.assertNotIn('linux_only', xmlc.cleaner.options)
            self.assertIn('mac_only', xmlc.cleaner.options)

    def _load_real_cleaner_as(self, filename, platform):
        """Load a cleaner from the cleaners directory as if on another platform

        CleanerML.os_match() calls General.os_match() with the real
        platform, so the call is replaced to use the given platform.
        """
        def os_match_for_platform(os_str, _platform=None):
            return general_os_match(os_str, platform)

        with mock.patch('bleachbit.CleanerML.general_os_match',
                        os_match_for_platform):
            return CleanerML(os.path.join('cleaners', filename)).cleaner

    def test_teamviewer_options_by_platform(self):
        """The TeamViewer cleaner has the options of each platform

        macOS has the cache, the cookies and the site data. Windows keeps
        the logs and the most recently used list. Linux does not load the
        cleaner.
        """
        mac = self._load_real_cleaner_as('teamviewer.xml', 'darwin')
        self.assertEqual(sorted(mac.options), [
                         'cache', 'cookies', 'site_data'])
        # The framework adds an action of its own for the localizations.
        self.assertEqual(
            sum(1 for option_id, __action in mac.actions
                if option_id == 'cache'), 3)
        windows = self._load_real_cleaner_as('teamviewer.xml', 'win32')
        self.assertEqual(sorted(windows.options), ['logs', 'mru'])
        linux = self._load_real_cleaner_as('teamviewer.xml', 'linux')
        self.assertEqual(sorted(linux.options), [])
        self.assertEqual(linux.actions, [])

    def test_microsoft_office_options_by_platform(self):
        """The Microsoft Office cleaner has the options of each platform

        macOS has the debug logs and the cache of the five applications,
        and it waits for them to be closed. Windows keeps the debug logs and
        the most recently used list, and the macOS paths are not used there.
        Linux does not load the cleaner.
        """
        apps = ('Word', 'Excel', 'Powerpoint', 'Outlook', 'onenote.mac')

        def option_paths(cleaner, wanted_option_id):
            return [os.path.normpath(path)
                    for option_id, action in cleaner.actions
                    if option_id == wanted_option_id
                    for path in action.paths]

        mac = self._load_real_cleaner_as('microsoft_office.xml', 'darwin')
        self.assertEqual(sorted(mac.options), ['cache', 'debug_logs'])
        for subdir, option_id in (('Logs/Diagnostics', 'debug_logs'),
                                  ('Caches', 'cache')):
            paths = option_paths(mac, option_id)
            for app in apps:
                with self.subTest(option=option_id, app=app):
                    self.assertIn(os.path.normpath(os.path.expanduser(
                        '~/Library/Containers/com.microsoft.%s/Data/Library/%s/'
                        % (app, subdir))), paths)
        self.assertEqual(sorted(mac.running), [
            ('exe', 'Microsoft Excel', True),
            ('exe', 'Microsoft OneNote', True),
            ('exe', 'Microsoft Outlook', True),
            ('exe', 'Microsoft PowerPoint', True),
            ('exe', 'Microsoft Word', True)])
        windows = self._load_real_cleaner_as('microsoft_office.xml', 'win32')
        self.assertEqual(sorted(windows.options), ['debug_logs', 'mru'])
        self.assertEqual(windows.running, [])
        for path in option_paths(windows, 'debug_logs'):
            self.assertNotIn('Library', path)
        linux = self._load_real_cleaner_as('microsoft_office.xml', 'linux')
        self.assertEqual(sorted(linux.options), [])
        self.assertEqual(linux.actions, [])

    def test_waterfox_options_by_platform(self):
        """The Waterfox cleaner has the macOS cache only on macOS"""
        mac_cache = os.path.normpath(
            os.path.expanduser('~/Library/Caches/Waterfox/Profiles/*/'))

        def cache_paths(platform):
            cleaner = self._load_real_cleaner_as('waterfox.xml', platform)
            return [os.path.normpath(path)
                    for option_id, action in cleaner.actions
                    if option_id == 'cache'
                    for path in action.paths]

        self.assertIn(mac_cache, cache_paths('darwin'))
        self.assertNotIn(mac_cache, cache_paths('win32'))
        self.assertNotIn(mac_cache, cache_paths('linux'))

    @common.skipIfWindows
    def test_waterfox_macos_profile_var(self):
        """On macOS the profile variable finds the Waterfox profile"""
        home = os.path.join(self.tempdir, 'waterfox-home')
        profile = os.path.join(
            home, 'Library', 'Application Support', 'Waterfox', 'Profiles',
            'abcd1234.default-release')
        os.makedirs(profile)
        with mock.patch.dict(os.environ, {'HOME': home}):
            cleaner = self._load_real_cleaner_as('waterfox.xml', 'darwin')
        paths = [os.path.normpath(path)
                 for option_id, action in cleaner.actions
                 if option_id == 'cookies'
                 for path in action.paths]
        self.assertIn(os.path.join(profile, 'cookies.sqlite'), paths)

    def test_microsoft_edge_running_by_platform(self):
        """The Microsoft Edge cleaner notices Edge by the name of each platform

        macOS also watches the lock file that Edge keeps in its data folder.
        """
        mac = self._load_real_cleaner_as('microsoft_edge.xml', 'darwin')
        self.assertEqual(sorted(mac.running), [
            ('exe', 'Microsoft Edge', True),
            ('pathname', '~/Library/Application Support/Microsoft Edge/'
             'SingletonLock', False)])
        windows = self._load_real_cleaner_as('microsoft_edge.xml', 'win32')
        self.assertEqual(windows.running, [('exe', 'msedge.exe', True)])
        linux = self._load_real_cleaner_as('microsoft_edge.xml', 'linux')
        self.assertEqual(linux.running, [('exe', 'msedge', True)])

    @common.skipIfWindows
    def test_microsoft_edge_macos_paths(self):
        """On macOS the Microsoft Edge cleaner finds the profiles and cache"""
        home = os.path.join(self.tempdir, 'edge-home')
        base = os.path.join(
            home, 'Library', 'Application Support', 'Microsoft Edge')
        for profile in ('Default', 'Profile 1'):
            os.makedirs(os.path.join(base, profile))
        mac_cache = os.path.join(home, 'Library', 'Caches', 'Microsoft Edge')

        def option_paths(platform, option):
            with mock.patch.dict(os.environ, {'HOME': home}):
                cleaner = self._load_real_cleaner_as(
                    'microsoft_edge.xml', platform)
            return [os.path.normpath(path)
                    for option_id, action in cleaner.actions
                    if option_id == option
                    for path in action.paths]

        cookies = option_paths('darwin', 'cookies')
        self.assertIn(os.path.join(base, 'Default', 'Cookies'), cookies)
        self.assertIn(os.path.join(base, 'Profile 1', 'Cookies'), cookies)
        sessions = option_paths('darwin', 'session')
        for profile in ('Default', 'Profile 1'):
            for name in ('Sessions', 'Sessions_Encrypted'):
                self.assertIn(os.path.join(base, profile, name), sessions)

        cache = option_paths('darwin', 'cache')
        self.assertIn(mac_cache, cache)
        bundle_cache = os.path.join(
            home, 'Library', 'Caches', 'com.microsoft.edgemac')
        for name in ('Cache.db', 'Cache.db-shm', 'Cache.db-wal', 'fsCachedData',
                     'WebKit/NetworkCache'):
            self.assertIn(os.path.join(bundle_cache, name), cache)
        self.assertIn(os.path.join(base, 'component_crx_cache'), cache)
        # os="unix" applies to macOS, and Edge keeps this file in Default.
        self.assertIn(
            os.path.join(base, 'Default', 'Network Persistent State'), cache)
        for platform in ('win32', 'linux'):
            paths = option_paths(platform, 'cache')
            self.assertNotIn(mac_cache, paths)
            self.assertFalse(any(bundle_cache in path for path in paths))

    def test_chatgpt_classic_options_by_platform(self):
        """The ChatGPT Classic cleaner is only for macOS and has its options there"""
        mac = self._load_real_cleaner_as('chatgpt_classic.xml', 'darwin')
        self.assertEqual(sorted(mac.options), ['cache', 'session'])
        self.assertEqual(mac.running, [('exe', 'ChatGPT Classic', True)])
        for platform in ('win32', 'linux'):
            with self.subTest(platform=platform):
                other = self._load_real_cleaner_as(
                    'chatgpt_classic.xml', platform)
                self.assertEqual(sorted(other.options), [])
                self.assertEqual(other.actions, [])

    @common.skipIfWindows
    def test_chatgpt_classic_deletes_only_its_data(self):
        """The ChatGPT Classic cleaner leaves alone what it does not own"""
        home = os.path.join(self.tempdir, 'chatgpt-home')
        support = os.path.join(
            home, 'Library', 'Application Support', 'com.openai.chat')
        cache = os.path.join(home, 'Library', 'Caches', 'com.openai.chat')
        doomed = [os.path.join(support, name) for name in (
            'conversations-v3-example', 'drafts-v2-example', 'gizmos-example',
            'pinned-items-example')] + [cache, os.path.join(
                home, 'Library', 'Caches', 'ChatGPTHelper')]
        kept = [os.path.join(support, name) for name in (
            'ChatGPTHelper', 'app_pairing_extensions', 'automation-example',
            'io.sentry', 'models-example', 'order-example', 'workspace-data')]
        for path in doomed + kept:
            os.makedirs(path)
        with mock.patch.dict(os.environ, {'HOME': home}):
            cleaner = self._load_real_cleaner_as(
                'chatgpt_classic.xml', 'darwin')
        # The framework adds an action of its own for the localizations.
        patterns = [os.path.normpath(path)
                    for __option_id, action in cleaner.actions
                    if hasattr(action, 'paths')
                    for path in action.paths]
        matched = set()
        for pattern in patterns:
            # Codex is the current ChatGPT app, not Classic.
            self.assertNotIn('codex', os.path.relpath(pattern, home).lower())
            matched.update(os.path.normpath(match)
                           for match in glob.glob(pattern))
        self.assertEqual(sorted(matched), sorted(doomed))

    def test_chatgpt_options_by_platform(self):
        """The ChatGPT cleaner is only for macOS and has its option there"""
        mac = self._load_real_cleaner_as('chatgpt.xml', 'darwin')
        self.assertEqual(sorted(mac.options), ['cache'])
        self.assertEqual(mac.running, [('exe', 'ChatGPT', True)])
        for platform in ('win32', 'linux'):
            with self.subTest(platform=platform):
                other = self._load_real_cleaner_as('chatgpt.xml', platform)
                self.assertEqual(sorted(other.options), [])
                self.assertEqual(other.actions, [])

    @common.skipIfWindows
    def test_chatgpt_cache_leaves_user_data(self):
        """The ChatGPT cleaner deletes only the graphics caches"""
        home = os.path.join(self.tempdir, 'chatgpt-home')
        support = os.path.join(home, 'Library', 'Application Support', 'Codex')
        doomed = [os.path.join(support, *parts) for parts in (
            ('GPUPersistentCache',), ('GraphiteDawnCache',),
            ('Default', 'DawnGraphiteCache'), ('Default', 'DawnWebGPUCache'),
            ('Default', 'GPUCache'))]
        kept = [os.path.join(support, *parts) for parts in (
            ('component_crx_cache',), ('WidevineCdm',),
            ('Default', 'IndexedDB'), ('Default', 'Local Storage'),
            ('Default', 'Partitions'), ('Default', 'Service Worker'))]
        kept += [os.path.join(home, '.codex', name)
                 for name in ('cache', '.tmp', 'plugins')]
        for path in doomed + kept:
            os.makedirs(path)
        with open(os.path.join(home, '.codex', 'auth.json'), 'w',
                  encoding='utf-8') as auth:
            auth.write('{}')
        with mock.patch.dict(os.environ, {'HOME': home}):
            cleaner = self._load_real_cleaner_as('chatgpt.xml', 'darwin')
        # The framework adds an action of its own for the localizations.
        patterns = [os.path.normpath(path)
                    for __option_id, action in cleaner.actions
                    if hasattr(action, 'paths')
                    for path in action.paths]
        matched = set()
        for pattern in patterns:
            # ChatGPT Classic keeps its data elsewhere and has its own cleaner.
            self.assertNotIn('com.openai.chat', pattern)
            matched.update(os.path.normpath(match)
                           for match in glob.glob(pattern))
        self.assertEqual(sorted(matched), sorted(doomed))

    @common.skipUnlessLinux
    def test_running_process_names(self):
        """Cleaners notice their application by its Linux process name"""
        cases = (
            ('android_studio', 'studio'),
            ('apt', 'apt'),
            ('apt', 'aptitude'),
            ('rhythmbox', 'rhythmbox'),
            ('slack', 'slack'),
            ('transmission', 'transmission-daemon'),
            ('transmission', 'transmission-gtk'),
            ('transmission', 'transmission-qt'),
        )
        self.addCleanup(process_cache.invalidate)
        for cleaner_id, exe_name in cases:
            with self.subTest(cleaner_id=cleaner_id, exe_name=exe_name):
                cleaner = CleanerML(f'cleaners/{cleaner_id}.xml').get_cleaner()
                process_cache.invalidate()
                with mock.patch('bleachbit.Process.enumerate_processes',
                                return_value=[ProcessInfo(1234, exe_name, True)]):
                    self.assertTrue(cleaner.is_process_running())

    def test_inactive_options(self):
        """Only the valid IDs of another system's options are remembered"""
        ids = ('id="good"', 'id="a=b"', 'id=""', '')
        fn = self.write_file(
            os.path.join(self.mkdtemp(), 'inactive.xml'),
            text='<cleaner id="test_inactive"><label>L</label>' + ''.join(
                f'<option {i} os="bsd,!bsd"/>' for i in ids) + '</cleaner>')
        with self.assertLogs('bleachbit.CleanerML', level='ERROR') as logs:
            cleaner = CleanerML(fn).get_cleaner()
        self.assertEqual({'good'}, cleaner.inactive_options)
        self.assertEqual(1, len(logs.output))

    def test_electron_network_cookies(self):
        """The cookies in the Network folder follow the cookie keep list"""
        home = self.mkdtemp()
        for cleaner_id, folder in (('discord', 'discord'), ('slack', 'Slack')):
            with self.subTest(cleaner_id=cleaner_id):
                option = self._bundled_option(cleaner_id, 'cookies')
                self.assertEqual(
                    [{'command': 'cookie', 'search': 'file',
                      'path': '$$base$$/Cookies'},
                     {'command': 'cookie', 'search': 'file', 'os': 'windows',
                      'path': '$$base$$/Network/Cookies'}],
                    [action.attrib for action in option.findall('action')
                     if '/Cookies' in action.get('path')])
                if not IS_WINDOWS:
                    continue  # only Windows expands %UserProfile%
                cookies = os.path.join(home, 'AppData', 'Roaming', folder,
                                       'Network', 'Cookies')
                common.touch_file(cookies)
                with mock.patch.dict(os.environ, {'USERPROFILE': home}):
                    cleaner = self._load_real_cleaner_as(
                        f'{cleaner_id}.xml', 'win32')
                    paths = [path for option_id, action in cleaner.actions
                             if option_id == 'cookies'
                             and action.action_key == 'cookie'
                             for path in action.get_paths()]
                self.assertEqual([cookies], paths)

    @common.skipIfWindows
    def test_electron_cookie_keep_list(self):
        """Discord and Slack keep the cookies on the keep list"""
        import sqlite3
        from contextlib import closing

        for cleaner_id, folder in (('discord', 'discord'), ('slack', 'Slack')):
            for keep_list in ({'example.org'}, set()):
                home = self.mkdtemp()
                base = os.path.join(home, '.config', folder)
                os.makedirs(base)
                cookies = os.path.join(base, 'Cookies')
                with closing(sqlite3.connect(cookies)) as conn:
                    conn.execute('CREATE TABLE cookies (host_key TEXT)')
                    conn.executemany(
                        'INSERT INTO cookies VALUES (?)',
                        (('.example.org',), ('.example.com',)))
                    conn.commit()
                if not keep_list:
                    common.touch_file(cookies + '-journal')
                with self.subTest(cleaner_id=cleaner_id, keep_list=keep_list), \
                        mock.patch.dict(os.environ, {'HOME': home}), \
                        mock.patch('bleachbit.Action.load_keep_list',
                                   return_value=keep_list):
                    cleaner = self._load_real_cleaner_as(
                        f'{cleaner_id}.xml', 'linux')
                    for cmd in cleaner.get_commands('cookies'):
                        list(cmd.execute(True))
                    if not keep_list:
                        self.assertEqual([], os.listdir(base))
                        continue
                    with closing(sqlite3.connect(cookies)) as conn:
                        self.assertEqual(
                            [('.example.org',)], conn.execute(
                                'SELECT host_key FROM cookies').fetchall())

    def test_seamonkey_options_by_platform(self):
        """The SeaMonkey cleaner has the macOS paths only on macOS"""
        caches = '~/Library/Caches/SeaMonkey/Profiles/*/'
        support = '~/Library/Application Support/SeaMonkey/Profiles/*/'
        expected = {
            'cache': [caches + 'Cache/', caches + 'cache2/',
                      caches + 'startupCache/'],
            'chat_logs': [support + 'chatzilla/inputHistory.txt',
                          support + 'chatzilla/urls.txt',
                          support + 'chatzilla/logs/'],
            'cookies': [support + 'cookies.sqlite'],
            'download_history': [support + 'downloads.sqlite',
                                 support + 'downloads.json'],
            'history': [support + 'urlbarhistory.sqlite',
                        support + 'places.sqlite', support + 'favicons.sqlite'],
            'session': [support + 'sessionstore.bak', support + 'sessionstore.json'],
        }

        def paths(platform, option):
            cleaner = self._load_real_cleaner_as('seamonkey.xml', platform)
            return [os.path.normpath(path)
                    for option_id, action in cleaner.actions
                    if option_id == option
                    for path in action.paths]

        for option, patterns in expected.items():
            for pattern in patterns:
                mac_path = os.path.normpath(os.path.expanduser(pattern))
                with self.subTest(option=option, path=pattern):
                    self.assertIn(mac_path, paths('darwin', option))
                    self.assertNotIn(mac_path, paths('win32', option))
                    self.assertNotIn(mac_path, paths('linux', option))

        # A profile name does not have to end with .default
        profiles = [('linux', '~/.mozilla/seamonkey/*/')]
        if IS_WINDOWS:  # only Windows expands %AppData%
            profiles.append(
                ('win32', '%AppData%/Mozilla/SeaMonkey/Profiles/*/'))
        for platform, profile in profiles:
            profile = os.path.expanduser(os.path.expandvars(profile))
            for option, name in (('cookies', 'cookies.sqlite'),
                                 ('download_history', 'downloads.json'),
                                 ('history', 'places.sqlite'),
                                 ('session', 'sessionstore.json')):
                with self.subTest(option=option, platform=platform):
                    self.assertIn(os.path.normpath(profile + name),
                                  paths(platform, option))

    @common.skipIfWindows
    def test_seamonkey_macos_history(self):
        """Clear visits and all download records while keeping bookmarks."""
        import sqlite3
        from contextlib import closing
        from pathlib import Path

        home = self.mkdtemp()
        profile = Path(
            home, 'Library/Application Support/SeaMonkey/Profiles/test')
        profile.mkdir(parents=True)
        places = profile / 'places.sqlite'
        with closing(sqlite3.connect(places)) as db:
            db.executescript("""
                CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT,
                    rev_host TEXT, title TEXT, visit_count, frecency, last_visit_date);
                CREATE TABLE moz_bookmarks (id INTEGER PRIMARY KEY, fk INTEGER);
                CREATE TABLE moz_historyvisits (place_id INTEGER);
                INSERT INTO moz_places (id, url) VALUES (1, 'saved'), (2, 'visited');
                INSERT INTO moz_bookmarks VALUES (1, 1);
                INSERT INTO moz_historyvisits VALUES (1), (2);
            """)
        downloads = profile / 'downloads.json'
        partial = {'succeeded': False, 'hasPartialData': True}
        data = {'list': [{'succeeded': True}, partial], 'version': 1}
        downloads.write_text(json.dumps(data), encoding='utf-8')
        session = profile / 'sessionstore.json'
        session.touch()
        with common.set_temporary_env('HOME', home):
            cleaner = self._load_real_cleaner_as('seamonkey.xml', 'darwin')
            for cmd in cleaner.get_commands('history'):
                list(cmd.execute(True))
            self.assertTrue(downloads.exists())
            commands = list(cleaner.get_commands('download_history'))
            self.assertEqual(1, len(commands))
            self.assertIsInstance(commands[0], Command.Delete)
            list(commands[0].execute(True))
            self.assertTrue(session.exists())
            for cmd in cleaner.get_commands('session'):
                list(cmd.execute(True))
        self.assertFalse(session.exists())
        self.assertFalse(downloads.exists())
        with closing(sqlite3.connect(places)) as db:
            self.assertEqual([], db.execute(
                'SELECT * FROM moz_historyvisits').fetchall())
            self.assertEqual([('saved',)], db.execute(
                'SELECT url FROM moz_places').fetchall())

    def test_pot_fragment(self):
        """Unit test for pot_fragment()"""
        self.assertIsString(pot_fragment("Foo", 'bar.xml'))

    def test_var(self):
        """Test the <var> element"""
        xml_str = r"""
<cleaner id="testvar">
    <label>cleaner label</label>
    <description>cleaner description</description>
    <var name="basepath">
        <value>%%LocalAppData%%\FooDoesNotExist</value>
        <value>~/.config/FooDoesNotExist</value>
        <value>{tempdir}/a</value>
        <value>{tempdir}/b</value>
    </var>
    <option id="option1">
        <label>option1 label</label>
        <description>option1 description</description>
        <action search="file" command="delete" path="$$basepath$$/test.log" />
    </option>
</cleaner>
""".format(**{'tempdir': self.tempdir})
        # write XML cleaner
        cml_path = os.path.join(self.tempdir, 'test.xml')
        self.write_file(cml_path, xml_str.encode(sys.getdefaultencoding()))

        # create two canaries
        test_log_path_a = os.path.join(self.tempdir, 'a', 'test.log')
        test_log_path_b = os.path.join(self.tempdir, 'b', 'test.log')
        common.touch_file(test_log_path_a)
        common.touch_file(test_log_path_b)
        self.assertExists(test_log_path_a)
        self.assertExists(test_log_path_b)

        # parse XML to XML cleaner instance
        xmlc = CleanerML(cml_path)
        self.assertIsInstance(xmlc, CleanerML)
        self.assertIsInstance(xmlc.cleaner, Cleaner.Cleaner)
        self.assertTrue(xmlc.cleaner.is_usable())

        # run preview
        self.run_all(xmlc, False)
        self.assertExists(test_log_path_a)
        self.assertExists(test_log_path_b)

        # really delete
        self.run_all(xmlc, True)
        self.assertNotExists(test_log_path_a)
        self.assertNotExists(test_log_path_b)

    def test_xlate_cb_source_text(self):
        """The .pot callback gets the source text, not its translation"""
        xml_str = f"""<cleaner id="xlate">
    <label translate="true">Label</label>
    <description>Description</description>
    <option id="option1">
        <label>Option label</label>
        <description>Option description</description>
        <warning>Option warning</warning>
        <action search="file" command="delete" path="{self.tempdir}/nonexistent"/>
    </option>
</cleaner>
"""
        cml_path = os.path.join(self.tempdir, 'xlate.xml')
        self.write_file(cml_path, xml_str.encode(sys.getdefaultencoding()))
        strings = []
        with mock.patch('bleachbit.CleanerML._', lambda s: 'translated ' + s):
            xmlc = CleanerML(cml_path,
                             lambda s, translators=None: strings.append(s))
        self.assertEqual(['Label', 'Description', 'Option label',
                          'Option description', 'Option warning'], strings)
        self.assertEqual('translated Label', xmlc.cleaner.name)

    def test_vuze_macos_profile(self):
        """The Vuze profile and other folders are macOS paths only on macOS"""
        profile = '~/Library/Application Support/Vuze'
        saved_state = ('~/Library/Saved Application State/'
                       'com.azureus.vuze.savedState')
        expected = {
            'backup': [profile],
            'cache': [profile + '/cache', profile + '/ipfilter.cache',
                      '~/Library/Caches/com.azureus.vuze',
                      '~/Library/HTTPStorages/com.azureus.vuze'],
            'cookies': ['~/Library/Cookies/com.azureus.vuze.binarycookies',
                        '~/Library/HTTPStorages/com.azureus.vuze.binarycookies'],
            'logs': [profile + '/logs'],
            'stats': [profile + '/stats', profile + '/azureus.statistics'],
            'temp': [profile + '/tmp', saved_state],
        }

        def paths(platform, option):
            cleaner = self._load_real_cleaner_as('vuze.xml', platform)
            return [os.path.normpath(path)
                    for option_id, action in cleaner.actions
                    if option_id == option
                    for path in action.paths]

        for option, patterns in expected.items():
            for pattern in patterns:
                mac_path = os.path.normpath(os.path.expanduser(pattern))
                with self.subTest(option=option, path=pattern):
                    self.assertIn(mac_path, paths('darwin', option))
                    self.assertNotIn(mac_path, paths('win32', option))
                    self.assertNotIn(mac_path, paths('linux', option))

    @common.skipIfWindows
    def test_vuze_temp_preserves_torrent_metadata(self):
        """Vuze can reference torrents/*.tmp in its persistent download queue."""
        home = self.mkdtemp(prefix='bleachbit-vuze')
        profile = os.path.join(home, 'Library', 'Application Support', 'Vuze')
        metadata = os.path.join(profile, 'torrents', 'AZU123.tmp')
        temporary = os.path.join(profile, 'tmp', 'AZU123.tmp')
        common.touch_file(metadata)
        common.touch_file(temporary)
        with common.set_temporary_env('HOME', home):
            paths = self._bundled_option_paths('vuze', 'temp', 'darwin')
        self.assertNotIn(metadata, paths)
        self.assertIn(temporary, paths)

    @common.skipUnlessWindows
    def test_vuze_program_files(self):
        """Vuze actions under Program Files stay in the Vuze folder"""
        roots = (r'C:\Program Files (x86)', r'C:\Program Files')
        env = {'ProgramFiles': roots[0], 'ProgramW6432': roots[1]}
        with mock.patch.dict(os.environ, env):
            cleaner = CleanerML('cleaners/vuze.xml').get_cleaner()
        vuze_dirs = tuple(root + '\\Vuze\\' for root in roots)
        checked = 0
        for _option_id, action in cleaner.actions:
            for path in getattr(action, 'paths', ()):
                if path.startswith(roots):
                    self.assertTrue(path.startswith(vuze_dirs), path)
                    checked += 1
        self.assertGreater(checked, 0)

    def test_var_glob(self):
        """A glob <var> value does not leave '//' in action paths"""
        basedir = self.mkdtemp(prefix='bleachbit-cleanerml-glob')
        xml_str = f"""
<cleaner id="testvarglob">
    <label>cleaner label</label>
    <description>cleaner description</description>
    <var name="profile">
        <value search="glob">{basedir}/*</value>
    </var>
    <option id="option1">
        <label>option1 label</label>
        <description>option1 description</description>
        <action search="file" command="delete" path="$$profile$$/test.log" />
    </option>
</cleaner>
"""
        cml_path = os.path.join(self.mkdtemp(), 'test_var_glob.xml')
        self.write_file(cml_path, xml_str.encode(sys.getdefaultencoding()))
        profile = os.path.join(basedir, 'profile')
        test_log_path = os.path.join(profile, 'test.log')
        common.touch_file(test_log_path)
        # The glob matches directories only
        common.touch_file(os.path.join(basedir, 'profiles.ini'))

        xmlc = CleanerML(cml_path)
        self.assertEqual([profile], xmlc.vars['profile'])
        commands = list(xmlc.cleaner.get_commands('option1'))
        self.assertEqual([test_log_path], [cmd.path for cmd in commands])

        options.set_whitelist_paths([('file', test_log_path)])
        for cmd in commands:
            for result in cmd.execute(False):
                self.assertEqual(0, result['n_deleted'])
        self.assertExists(test_log_path)

    def test_var_empty_value(self):
        """An empty <value> or variable does not turn $$var$$/x into /x"""
        xml_str = f"""<?xml version="1.0" encoding="UTF-8"?>
<cleaner id="testvarempty">
    <label>cleaner label</label>
    <description>cleaner description</description>
    <var name="base">
        <value></value>
        <value>{self.tempdir}</value>
    </var>
    <var name="nothing">
        <value/>
        <value search="glob">$BLEACHBIT_TEST_EMPTY/*</value>
        <value search="glob">~/*</value>
    </var>
    <option id="option1">
        <label>option1 label</label>
        <description>option1 description</description>
        <action search="file" command="delete" path="$$base$$/test.log" />
        <action search="file" command="delete" path="$$nothing$$/test.log" />
    </option>
</cleaner>
"""
        cml_path = os.path.join(self.mkdtemp(), 'test_var_empty.xml')
        self.write_file(cml_path, xml_str.encode(sys.getdefaultencoding()))

        home = 'USERPROFILE' if bleachbit.IS_WINDOWS else 'HOME'
        with common.set_temporary_env('BLEACHBIT_TEST_EMPTY', ''), \
                common.set_temporary_env(home, ''):
            xmlc = CleanerML(cml_path)
        self.assertEqual([self.tempdir], xmlc.vars['base'])
        self.assertEqual([], xmlc.vars['nothing'])
        paths = [action.paths for (option_id, action) in xmlc.cleaner.actions
                 if option_id == 'option1']
        self.assertEqual(
            [[os.path.normpath(os.path.join(self.tempdir, 'test.log'))], []],
            paths)

    @common.skipIfWindows
    def test_safari_cookies_skip_other_apps(self):
        """Safari cookies leave other apps' jars in ~/Library/HTTPStorages"""
        home = self.mkdtemp(prefix='bleachbit-safari-home')
        storages = os.path.join(home, 'Library', 'HTTPStorages')
        safari_jar = os.path.join(storages, 'com.apple.Safari.binarycookies')
        other_jar = os.path.join(storages, 'us.zoom.xos.binarycookies')
        common.touch_file(safari_jar)
        common.touch_file(other_jar)
        with common.set_temporary_env('HOME', home):
            paths = self._bundled_option_paths('safari', 'cookies', 'darwin')
        self.assertIn(safari_jar, paths)
        self.assertNotIn(other_jar, paths)

    @common.skipIfWindows
    def test_vivaldi_cookies_network(self):
        """Vivaldi cookies cover the Network/ subdirectory used on Windows"""
        config = self.mkdtemp(prefix='bleachbit-vivaldi-config')
        cookies = os.path.join(
            config, 'vivaldi', 'Default', 'Network', 'Cookies')
        common.touch_file(cookies)
        with common.set_temporary_env('XDG_CONFIG_HOME', config):
            self.assertIn(cookies, self._bundled_option_paths(
                'vivaldi', 'cookies', 'linux'))
            self.assertIn(cookies, self._bundled_option_paths(
                'vivaldi', 'vacuum', 'linux'))

    @common.skipIfWindows
    def test_vivaldi_cache_disk_cache(self):
        """Vivaldi cache covers the HTTP disk cache"""
        cache_home = self.mkdtemp(prefix='bleachbit-vivaldi-cache')
        entry = os.path.join(cache_home, 'vivaldi', 'Default', 'Cache',
                             'Cache_Data', 'f_000001')
        common.touch_file(entry)
        with common.set_temporary_env('XDG_CACHE_HOME', cache_home):
            self.assertIn(entry, self._bundled_option_paths(
                'vivaldi', 'cache', 'linux'))

    @common.skipIfWindows
    def test_xdg_cache_rules_are_unix_only(self):
        """The XDG cache rules of Chromium-based browsers are Unix-only"""
        cache_home = self.mkdtemp(prefix='bleachbit-xdg-cache')
        folders = {
            'brave': 'BraveSoftware/Brave-Browser',
            'chromium': 'chromium',
            'google_chrome': 'google-chrome',
            'opera': 'opera',
            'vivaldi': 'vivaldi',
        }
        with common.set_temporary_env('XDG_CACHE_HOME', cache_home):
            for cleaner_id, folder in folders.items():
                with self.subTest(cleaner_id=cleaner_id):
                    entry = os.path.join(
                        cache_home, folder, 'Cache', 'f_000001')
                    common.touch_file(entry)
                    self.assertIn(entry, self._bundled_option_paths(
                        cleaner_id, 'cache', 'linux'))
                    self.assertNotIn(entry, self._bundled_option_paths(
                        cleaner_id, 'cache', 'win32'))

    @common.skipIfWindows
    def test_site_data_keeps_extension_state(self):
        """Chromium-based site data leaves the extension StateStore alone"""
        config = self.mkdtemp(prefix='bleachbit-extension-state')
        profiles = {
            'brave': 'BraveSoftware/Brave-Browser/Default',
            'chromium': 'chromium/Default',
            'helium': 'net.imput.helium/Default',
            'microsoft_edge': 'microsoft-edge/Default',
            'opera': 'opera',
        }
        with common.set_temporary_env('XDG_CONFIG_HOME', config):
            for cleaner_id, profile in profiles.items():
                with self.subTest(cleaner_id=cleaner_id):
                    local_storage = os.path.join(
                        config, profile, 'Local Storage', '000003.log')
                    state = os.path.join(
                        config, profile, 'Extension State', '000003.log')
                    common.touch_file(local_storage)
                    common.touch_file(state)
                    paths = self._bundled_option_paths(
                        cleaner_id, 'site_data', 'linux')
                    self.assertIn(local_storage, paths)
                    self.assertNotIn(state, paths)

    @common.skipIfWindows
    def test_chromium_sync_keeps_profile_list(self):
        """Signing out keeps every profile in Local State but no account"""
        config = self.mkdtemp(prefix='bleachbit-chromium-sync')
        browsers = {
            'brave': ('BraveSoftware/Brave-Browser', None),
            'chromium': ('chromium', 'Google Profile Picture.png'),
            'google_chrome': ('google-chrome', 'Google Profile Picture.png'),
            'helium': ('net.imput.helium', 'Google Profile Picture.png'),
            'microsoft_edge': ('microsoft-edge', 'Edge Profile Picture.png'),
        }
        account = {
            'gaia_given_name': 'Me', 'gaia_id': '123', 'gaia_name': 'Me Me',
            'gaia_picture_file_name': 'Google Profile Picture.png',
            'hosted_domain': 'example.com',
            'is_consented_primary_account': True,
            'last_downloaded_gaia_picture_url_with_size': 'https://x/s256',
            'user_name': 'me@example.com',
        }
        for cleaner_id, (folder, picture) in browsers.items():
            with self.subTest(cleaner_id=cleaner_id):
                base = os.path.join(config, folder)
                local_state = os.path.join(base, 'Local State')
                os.makedirs(base)
                # Brave never downloads the account photo
                fields = {k: v for k, v in account.items()
                          if picture or 'picture' not in k}
                info_cache = {
                    'Default': {'name': 'Personal', **fields},
                    'Profile 1': {'name': 'Work', **fields},
                }
                self.write_file(local_state, text=json.dumps(
                    {'profile': {'info_cache': info_cache,
                                 'last_used': 'Profile 1'}}))
                if picture:
                    common.touch_file(os.path.join(base, 'Default', picture))
                with common.set_temporary_env('XDG_CONFIG_HOME', config):
                    cleaner = self._load_real_cleaner_as(
                        f'{cleaner_id}.xml', 'linux')
                    paths = []
                    for cmd in cleaner.get_commands('sync'):
                        paths.append(os.path.normpath(cmd.path))
                        if paths[-1] == local_state:
                            list(cmd.execute(True))
                with open(local_state, encoding='utf-8') as f:
                    profile = json.load(f)['profile']
                self.assertEqual('Profile 1', profile['last_used'])
                self.assertEqual({'Default': {'name': 'Personal'},
                                  'Profile 1': {'name': 'Work'}},
                                 profile['info_cache'])
                if picture:
                    self.assertIn(os.path.join(base, 'Default', picture),
                                  paths)

    @common.skipIfWindows
    def test_chromium_network_hsts_nel(self):
        """HSTS in the profile and NEL under Network/ are cleaned"""
        config = self.mkdtemp(prefix='bleachbit-network-hsts')
        profiles = {
            'brave': 'BraveSoftware/Brave-Browser/Default',
            'chromium': 'chromium/Default',
            'google_chrome': 'google-chrome/Default',
            'microsoft_edge': 'microsoft-edge/Default',
            'opera': 'opera',
            'vivaldi': 'vivaldi/Default',
        }
        with common.set_temporary_env('XDG_CONFIG_HOME', config):
            for cleaner_id, profile in profiles.items():
                with self.subTest(cleaner_id=cleaner_id):
                    hsts = os.path.join(config, profile, 'TransportSecurity')
                    nel = os.path.join(
                        config, profile, 'Network', 'Reporting and NEL')
                    common.touch_file(hsts)
                    common.touch_file(nel)
                    self.assertIn(hsts, self._bundled_option_paths(
                        cleaner_id, 'cookies', 'linux'))
                    if cleaner_id != 'vivaldi':
                        self.assertIn(nel, self._bundled_option_paths(
                            cleaner_id, 'history', 'linux'))

    def test_ie_history_keeps_feature_control(self):
        """IE history leaves the Internet Feature Control settings alone"""
        cleaner = self._load_real_cleaner_as('internet_explorer.xml', 'win32')
        with mock.patch('bleachbit.Action.IS_WINDOWS', True):
            keys = [cmd.keyname for cmd in cleaner.get_commands('history')
                    if isinstance(cmd, Command.Winreg)]
        self.assertIn(
            r'HKCU\Software\Microsoft\Internet Explorer\TypedURLs', keys)
        self.assertNotIn(
            r'HKCU\Software\Microsoft\Internet Explorer\Main\FeatureControl', keys)

    def test_chromium_running_debian(self):
        """Chromium is detected under the name Debian and Arch run it as"""
        self.assertTrue(self._bundled_cleaner_detects(
            'chromium', 'linux', 'chromium'))

    @common.skipIfWindows
    def test_chromium_running_snap(self):
        """A snap Chromium is detected by its SingletonLock"""
        home = self.mkdtemp(prefix='bleachbit-chromium-snap')
        lock = os.path.join(home, 'snap', 'chromium', 'common', 'chromium',
                            'SingletonLock')
        os.makedirs(os.path.dirname(lock))
        os.symlink(f'myhost-{os.getpid()}', lock)
        cleaner = self._load_real_cleaner_as('chromium.xml', 'linux')
        for pid, expected in ((os.getpid(), True), (os.getpid() + 1, False)):
            procs = (ProcessInfo(pid, 'chrome', True),)
            with self.subTest(pid=pid), \
                    common.set_temporary_env('HOME', home), \
                    mock.patch.object(process_cache, 'get',
                                      return_value=procs):
                self.assertEqual(expected, cleaner.is_process_running())

    def test_firefox_running_esr(self):
        """Debian's Firefox ESR is detected as a running Firefox"""
        self.assertTrue(self._bundled_cleaner_detects(
            'firefox', 'linux', 'firefox-esr'))

    def test_librewolf_running_windows(self):
        """LibreWolf is detected as running on Windows"""
        self.assertTrue(self._bundled_cleaner_detects(
            'librewolf', 'win32', 'librewolf.exe'))

    def test_zen_running(self):
        """Zen is detected under the names its builds run as"""
        for platform, exename in (('linux', 'zen'), ('linux', 'zen-bin'),
                                  ('darwin', 'zen'), ('win32', 'zen.exe')):
            with self.subTest(platform=platform, exename=exename):
                self.assertTrue(self._bundled_cleaner_detects(
                    'zen', platform, exename))

    @common.skipIfWindows
    def test_chromium_based_every_profile(self):
        """Chromium, Brave and Vivaldi clean profiles other than Default"""
        config = self.mkdtemp(prefix='bleachbit-chromium-profiles')
        bases = {
            'brave': 'BraveSoftware/Brave-Browser',
            'chromium': 'chromium',
            'vivaldi': 'vivaldi',
        }
        with common.set_temporary_env('XDG_CONFIG_HOME', config):
            for cleaner_id, base in bases.items():
                with self.subTest(cleaner_id=cleaner_id):
                    history = os.path.join(
                        config, base, 'Profile 1', 'History')
                    common.touch_file(history)
                    self.assertIn(history, self._bundled_option_paths(
                        cleaner_id, 'history', 'linux'))

    @common.skipIfWindows
    def test_passwords_login_data_for_account(self):
        """Passwords delete the account password store too"""
        config = self.mkdtemp(prefix='bleachbit-login-data')
        profiles = {
            'brave': 'BraveSoftware/Brave-Browser/Default',
            'chromium': 'chromium/Default',
            'google_chrome': 'google-chrome/Default',
            'microsoft_edge': 'microsoft-edge/Default',
            'opera': 'opera',
            'vivaldi': 'vivaldi/Default',
        }
        with common.set_temporary_env('XDG_CONFIG_HOME', config):
            for cleaner_id, profile in profiles.items():
                with self.subTest(cleaner_id=cleaner_id):
                    login_data = os.path.join(
                        config, profile, 'Login Data For Account')
                    common.touch_file(login_data)
                    self.assertIn(login_data, self._bundled_option_paths(
                        cleaner_id, 'passwords', 'linux'))

    @common.skipIfWindows
    def test_chrome_vacuum_skips_journal(self):
        """Chrome vacuum does not open a rollback journal as a database"""
        config = self.mkdtemp(prefix='bleachbit-chrome-vacuum')
        profile = os.path.join(config, 'google-chrome', 'Default')
        favicons = os.path.join(profile, 'Favicons')
        journal = os.path.join(profile, 'Favicons-journal')
        common.touch_file(favicons)
        common.touch_file(journal)
        with common.set_temporary_env('XDG_CONFIG_HOME', config):
            paths = self._bundled_option_paths(
                'google_chrome', 'vacuum', 'linux')
        self.assertIn(favicons, paths)
        self.assertNotIn(journal, paths)

    @common.skipIfWindows
    def test_vivaldi_opera_paths_once(self):
        """Vivaldi and snap Opera list each file once"""
        home = self.mkdtemp(prefix='bleachbit-duplicate-paths')
        config = os.path.join(home, '.config')
        vivaldi_history = os.path.join(config, 'vivaldi', 'Default', 'History')
        opera_history = os.path.join(
            home, 'snap', 'opera', '420', '.config', 'opera', 'History')
        common.touch_file(vivaldi_history)
        common.touch_file(opera_history)
        os.symlink('420', os.path.join(home, 'snap', 'opera', 'current'))
        # Bootstrap points XDG_CONFIG_HOME at ~/.config when it is unset
        with common.set_temporary_env('HOME', home), \
                common.set_temporary_env('XDG_CONFIG_HOME', config):
            vivaldi_paths = self._bundled_option_paths(
                'vivaldi', 'history', 'linux')
            opera_paths = self._bundled_option_paths(
                'opera', 'history', 'linux')
        self.assertEqual(1, vivaldi_paths.count(vivaldi_history))
        opera_real = [os.path.realpath(path) for path in opera_paths]
        self.assertEqual(1, opera_real.count(os.path.realpath(opera_history)))

    @common.skipIfWindows
    def test_edge_cache_linux_disk_cache(self):
        """Edge cache covers its disk cache under XDG_CACHE_HOME on Linux"""
        cache_home = self.mkdtemp(prefix='bleachbit-edge-cache')
        with common.set_temporary_env('XDG_CACHE_HOME', cache_home):
            for channel in ('microsoft-edge', 'microsoft-edge-beta'):
                with self.subTest(channel=channel):
                    entry = os.path.join(cache_home, channel, 'Default',
                                         'Cache', 'Cache_Data', 'f_000001')
                    common.touch_file(entry)
                    self.assertIn(entry, self._bundled_option_paths(
                        'microsoft_edge', 'cache', 'linux'))
                    for platform in ('darwin', 'win32'):
                        self.assertNotIn(entry, self._bundled_option_paths(
                            'microsoft_edge', 'cache', platform))

    @common.skipIfWindows
    def test_thunderbird_epiphany_cookie_keep_list(self):
        """Thunderbird and Epiphany cookies go through the keep list"""
        home = self.mkdtemp(prefix='bleachbit-cookie-keep')
        config = os.path.join(home, '.config')
        databases = {
            'epiphany': os.path.join(config, 'epiphany', 'cookies.sqlite'),
            'thunderbird': os.path.join(
                home, '.thunderbird', 'abcd1234.default', 'cookies.sqlite'),
        }
        for path in databases.values():
            common.touch_file(path)
        with common.set_temporary_env('HOME', home), \
                common.set_temporary_env('XDG_CONFIG_HOME', config), \
                mock.patch('bleachbit.Action.load_keep_list',
                           return_value={'example.com'}):
            for cleaner_id, path in databases.items():
                with self.subTest(cleaner_id=cleaner_id):
                    cleaner = self._load_real_cleaner_as(
                        f'{cleaner_id}.xml', 'linux')
                    commands = [cmd for cmd in cleaner.get_commands('cookies')
                                if os.path.normpath(cmd.path) == path]
                    self.assertEqual(1, len(commands))
                    self.assertIsInstance(commands[0], Command.Function)

    def test_thunderbird_running_snap(self):
        """The Thunderbird snap is detected under its thunderbird-bin name"""
        self.assertTrue(self._bundled_cleaner_detects(
            'thunderbird', 'linux', 'thunderbird-bin'))

    def test_opera_running_developer(self):
        """The Opera developer snap, whose data Opera cleans, is detected"""
        self.assertTrue(self._bundled_cleaner_detects(
            'opera', 'linux', 'opera-developer'))

    def test_var_mozilla_profiles(self):
        """mozilla.profiles adds only new, valid profiles from profiles.ini"""
        basedir = self.mkdtemp(prefix='bleachbit-cleanerml-mozilla')
        base = os.path.join(basedir, 'base')
        rel_profile = os.path.join(base, 'abc.default')
        abs_profile = os.path.join(basedir, 'custom')
        no_prefs = os.path.join(basedir, 'noprefs')
        sticky = os.path.join(basedir, 'sticky')
        world = os.path.join(basedir, 'world')
        for path in (rel_profile, abs_profile, sticky, world):
            common.touch_file(os.path.join(path, 'prefs.js'))
        os.mkdir(no_prefs)
        if os.name == 'posix':
            os.chmod(sticky, 0o1700)
            os.chmod(world, stat.S_IRWXU | stat.S_IWOTH)
        ini = ('[Profile0]\nIsRelative=1\nPath=abc.default\n'
               f'[Profile1]\nIsRelative=0\nPath={abs_profile}\n'
               f'[Profile2]\nIsRelative=0\nPath={no_prefs}\n'
               f'[Profile3]\nIsRelative=0\nPath={basedir}\n'
               f'[Profile4]\nPath={abs_profile}\n'
               '[Profile7]\nIsRelative=1\nPath=abc\0.default\n'
               f'[Install0]\nDefault={no_prefs}\n')
        if os.name == 'posix':
            ini += (f'[Profile5]\nIsRelative=0\nPath={sticky}\n'
                    f'[Profile6]\nIsRelative=0\nPath={world}\n')
        self.write_file(os.path.join(base, 'profiles.ini'), ini.encode())
        xml_str = f"""
<cleaner id="testvarmozilla">
    <label>cleaner label</label>
    <var name="profile">
        <value search="glob">{base}/*</value>
        <value search="mozilla.profiles">{base}</value>
    </var>
    <option id="option1">
        <label>option1 label</label>
        <description>option1 description</description>
        <action search="file" command="delete" path="$$profile$$/test.log" />
    </option>
</cleaner>
"""
        cml_path = os.path.join(self.mkdtemp(), 'test_var_mozilla.xml')
        self.write_file(cml_path, xml_str.encode())
        xmlc = CleanerML(cml_path)
        self.assertEqual([abs_profile, rel_profile], xmlc.vars['profile'])

        # A value with an empty variable is skipped, not cut to the root
        empty_path = os.path.join(self.mkdtemp(), 'test_var_mozilla_empty.xml')
        self.write_file(empty_path, xml_str.replace(
            'mozilla.profiles">',
            'mozilla.profiles">${BLEACHBIT_TEST_EMPTY}').encode())
        with common.set_temporary_env('BLEACHBIT_TEST_EMPTY', ''):
            self.assertEqual([rel_profile],
                             CleanerML(empty_path).vars['profile'])

        # Without profiles.ini the variable is the glob alone
        os.remove(os.path.join(base, 'profiles.ini'))
        self.assertEqual([rel_profile], CleanerML(cml_path).vars['profile'])

    def test_mozilla_profiles_sandbox(self):
        """A sandboxed app's profiles.ini stays inside the app's directory"""
        from bleachbit.CleanerML import mozilla_profile_dirs
        home = self.mkdtemp(prefix='bleachbit-cleanerml-sandbox')
        app = os.path.join(home, '.var', 'app', 'org.mozilla.firefox')
        base = os.path.join(app, '.mozilla', 'firefox')
        inside = os.path.join(app, 'data', 'prof')
        outside = os.path.join(home, '.mozilla', 'firefox', 'x.default')
        # The app sees its persisted ~/.mozilla at the home path
        persisted = os.path.join(base, 'custom')
        for path in (inside, outside, persisted):
            common.touch_file(os.path.join(path, 'prefs.js'))
        ini_path = os.path.join(base, 'profiles.ini')
        self.write_file(ini_path, (
            f'[Profile0]\nIsRelative=0\nPath={outside}\n'
            '[Profile1]\nIsRelative=1\nPath=../../data/prof\n'
            '[Profile2]\nIsRelative=1\nPath=../../../../.mozilla/firefox/x.default\n'
            f'[Profile3]\nIsRelative=0\nPath={home}/.mozilla/firefox/custom\n'
        ).encode())
        with common.set_temporary_env('HOME', home), \
                common.set_temporary_env('USERPROFILE', home):
            self.assertEqual(
                [inside, persisted], mozilla_profile_dirs(ini_path))

    @common.skipIfWindows
    def test_mozilla_profiles_sandbox_alias(self):
        """A sandbox profile named through a link outside is spelled inside"""
        from bleachbit.CleanerML import mozilla_profile_dirs
        home = self.mkdtemp(prefix='bleachbit-cleanerml-alias')
        app = os.path.join(home, '.var', 'app', 'org.mozilla.firefox')
        base = os.path.join(app, '.mozilla', 'firefox')
        profile = os.path.join(app, 'data', 'prof')
        common.touch_file(os.path.join(profile, 'prefs.js'))
        os.makedirs(base)
        alias = os.path.join(home, 'Downloads', 'link')
        os.makedirs(os.path.dirname(alias))
        os.symlink(app, alias)
        ini_path = os.path.join(base, 'profiles.ini')
        self.write_file(ini_path, (
            f'[Profile0]\nIsRelative=0\nPath={alias}/data/prof\n').encode())
        with common.set_temporary_env('HOME', home):
            self.assertEqual([profile], mozilla_profile_dirs(ini_path))

    @common.skipIfWindows
    def test_mozilla_profiles_ini_untrusted(self):
        """A FIFO or another user's file is not read as profiles.ini"""
        from bleachbit.CleanerML import mozilla_profile_dirs
        base = self.mkdtemp(prefix='bleachbit-cleanerml-ini')
        profile = os.path.join(base, 'abc.default')
        common.touch_file(os.path.join(profile, 'prefs.js'))
        ini_path = os.path.join(base, 'profiles.ini')
        os.mkfifo(ini_path)
        with self.assertLogs('bleachbit.CleanerML', 'DEBUG') as cm:
            self.assertEqual([], mozilla_profile_dirs(ini_path))
        self.assertIn('not a regular file', cm.output[0])
        os.remove(ini_path)
        self.write_file(
            ini_path, b'[Profile0]\nIsRelative=1\nPath=abc.default\n')
        self.assertEqual([profile], mozilla_profile_dirs(ini_path))
        real_fstat = os.fstat

        def other_owner(fd):
            st = real_fstat(fd)
            return os.stat_result(st[:4] + (os.geteuid() + 1,) + st[5:10])
        with mock.patch('os.fstat', side_effect=other_owner):
            self.assertEqual([], mozilla_profile_dirs(ini_path))

    @common.skipIfWindows
    def test_mozilla_profiles_ini_link_as_root(self):
        """Root reads no profiles.ini through a link or with a hard link"""
        from bleachbit.CleanerML import mozilla_profile_dirs
        base = self.mkdtemp(prefix='bleachbit-cleanerml-ini-root')
        target = self.write_file(
            os.path.join(base, 'target.ini'),
            b'[Profile0]\nIsRelative=1\nPath=abc.default\n')
        real_fstat = os.fstat

        def root_owner(fd):
            st = real_fstat(fd)
            return os.stat_result(st[:4] + (0,) + st[5:10])
        for make_link in (os.symlink, os.link, None):
            ini_path = os.path.join(base, 'profiles.ini')
            if make_link:
                make_link(target, ini_path)
            else:
                ini_path = target
            with self.subTest(make_link=make_link), \
                    mock.patch('os.geteuid', return_value=0), \
                    mock.patch('os.fstat', side_effect=root_owner), \
                    self.assertLogs('bleachbit.CleanerML', 'DEBUG') as cm:
                self.assertEqual([], mozilla_profile_dirs(ini_path))
            # Read without a link, and then the profile is not root's
            self.assertEqual('cannot read' in cm.output[0], bool(make_link))
            if make_link:
                os.remove(ini_path)
