# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test case for module Mac
"""

import errno
import glob
import os
import plistlib
import struct
import subprocess
from unittest import mock

from tests import common
from bleachbit import IS_MAC
from bleachbit.Mac import (
    delete_safari_cookies,
    get_macos_locale,
    is_full_disk_access_enabled,
    is_safari_binarycookies,
    list_safari_cookies,
    notify_macos,
    _read_safari_cookie_records,
    _serialize_safari_cookie_records,
    _write_safari_cookie_records,
)


class MacTestCase(common.BleachbitTestCase):
    """Test case for bleachbit.Mac"""

    @common.skipUnlessMac
    def test_notify_macos_calls_osascript(self):
        """notify_macos() invokes osascript with a display notification script."""
        with mock.patch('subprocess.run') as mock_run:
            notify_macos('hello world')

        self.assertEqual(mock_run.call_count, 1)
        args = mock_run.call_args[0][0]
        # resolved like every other tool a root run may spawn
        self.assertEqual(args[0], '/usr/bin/osascript')
        self.assertIn('env', mock_run.call_args[1])
        self.assertEqual(args[1], '-e')
        self.assertIn('display notification', args[2])
        self.assertIn('hello world', args[2])

    @common.skipUnlessMac
    def test_notify_macos_escapes_quotes_and_backslashes(self):
        """Quotes and backslashes in the message cannot break out of the
        AppleScript string literal or inject additional script."""
        malicious = 'x" with title "Hacked" -- do shell script "echo pwned'
        with mock.patch('subprocess.run') as mock_run:
            notify_macos(malicious)

        script = mock_run.call_args[0][0][2]
        self.assertIn('\\"', script)
        self.assertEqual(script.count('display notification'), 1)

    @common.skipUnlessMac
    def test_notify_macos_survives_missing_osascript(self):
        """A missing/failing osascript must not raise out of notify_macos()."""
        with mock.patch('subprocess.run', side_effect=FileNotFoundError('no osascript')):
            notify_macos('should not raise')

    @common.skipUnlessMac
    def test_notify_macos_raises_on_non_mac(self):
        """notify_macos() raises RuntimeError when not running on macOS."""
        with mock.patch('bleachbit.Mac.IS_MAC', False):
            with self.assertRaises(RuntimeError):
                notify_macos('test')

    def test_is_full_disk_access_enabled_non_mac(self):
        """is_full_disk_access_enabled() returns True on non-macOS."""
        if IS_MAC:
            self.skipTest('This test is only for non-macOS')
        from bleachbit import Mac
        self.assertTrue(Mac.is_full_disk_access_enabled())

    @common.skipUnlessMac
    def test_is_full_disk_access_enabled_no_probe_exists(self):
        """When no probe path exists, the function returns True (assume enabled)."""
        fake_probes = ('~/nonexistent_fda_probe_1/',
                       '~/nonexistent_fda_probe_2/')
        with mock.patch('bleachbit.Mac._FDA_PROBE_PATHS', fake_probes):
            self.assertTrue(is_full_disk_access_enabled())

    @common.skipUnlessMac
    def test_is_full_disk_access_enabled_eperm_detected(self):
        """EPERM on an existing probe path is detected as FDA not enabled."""

        fake_probes = ('~/Library/Safari/',)
        real_exists = os.path.exists

        def fake_scandir(path):
            # Simulate TCC blocking the directory with EPERM.
            raise OSError(errno.EPERM, 'Operation not permitted', path)

        with mock.patch('bleachbit.Mac._FDA_PROBE_PATHS', fake_probes), \
                mock.patch('os.scandir', side_effect=fake_scandir), \
                mock.patch('os.path.exists', side_effect=real_exists):
            self.assertFalse(is_full_disk_access_enabled())

    @common.skipUnlessMac
    def test_is_full_disk_access_enabled_eacces_not_fda(self):
        """EACCES (Unix mode) is not mistaken for a TCC/FDA denial."""
        fake_probes = ('~/Library/Safari/',)
        real_exists = os.path.exists

        def fake_scandir(path):
            raise OSError(errno.EACCES, 'Permission denied', path)

        with mock.patch('bleachbit.Mac._FDA_PROBE_PATHS', fake_probes), \
                mock.patch('os.scandir', side_effect=fake_scandir), \
                mock.patch('os.path.exists', side_effect=real_exists):
            self.assertTrue(is_full_disk_access_enabled())

    @common.skipUnlessMac
    def test_is_full_disk_access_enabled_accessible(self):
        """When probe paths are accessible, FDA is reported as enabled."""
        # Use a path that exists and is accessible (not TCC-protected).
        fake_probes = (self.tempdir + '/',)
        with mock.patch('bleachbit.Mac._FDA_PROBE_PATHS', fake_probes):
            self.assertTrue(is_full_disk_access_enabled())

    @common.skipUnlessMac
    def test_get_macos_locale(self):
        """get_macos_locale() returns system locale preference or None."""
        ret = get_macos_locale()
        if ret is not None:
            self.assertIsInstance(ret, str)
            self.assertNotIn('@', ret)

    @common.skipUnlessMac
    def test_get_macos_locale_prefers_plist_apple_locale(self):
        """get_macos_locale() reads AppleLocale from
        .GlobalPreferences.plist directly (no subprocess) when
        available, and strips any variant suffix."""
        with mock.patch(
                'bleachbit.Mac._read_global_preferences_plist',
                return_value={'AppleLocale': 'es_ES@currency=EUR'}), \
                mock.patch('subprocess.run') as mock_run:
            self.assertEqual(get_macos_locale(), 'es_ES')
        mock_run.assert_not_called()

    @common.skipUnlessMac
    def test_get_macos_locale_falls_back_to_apple_languages(self):
        """When the plist has no AppleLocale, fall back to the first
        entry of AppleLanguages, converting its hyphen to the
        underscore used everywhere else in this codebase."""
        with mock.patch(
                'bleachbit.Mac._read_global_preferences_plist',
                return_value={'AppleLanguages': ['fr-FR', 'en-US']}), \
                mock.patch('subprocess.run') as mock_run:
            self.assertEqual(get_macos_locale(), 'fr_FR')
        mock_run.assert_not_called()

    @common.skipUnlessMac
    def test_get_macos_locale_falls_back_to_defaults_command(self):
        """When the plist cannot be read at all, fall back to
        `defaults read -g AppleLocale`."""
        proc_mock = mock.Mock()
        proc_mock.returncode = 0
        proc_mock.stdout = 'es_ES@currency=EUR\n'
        with mock.patch(
                'bleachbit.Mac._read_global_preferences_plist',
                return_value=None), \
                mock.patch('subprocess.run', return_value=proc_mock) as mock_run:
            self.assertEqual(get_macos_locale(), 'es_ES')
        # resolved like every other tool a root run may spawn
        args = mock_run.call_args[0][0]
        self.assertEqual(args[0], '/usr/bin/defaults')
        self.assertEqual(args[1:], ['read', '-g', 'AppleLocale'])
        self.assertIn('env', mock_run.call_args[1])

        proc_mock.stdout = ''
        with mock.patch(
                'bleachbit.Mac._read_global_preferences_plist',
                return_value=None), \
                mock.patch('subprocess.run', return_value=proc_mock):
            self.assertIsNone(get_macos_locale())

        with mock.patch(
                'bleachbit.Mac._read_global_preferences_plist',
                return_value=None), \
                mock.patch('subprocess.run',
                           side_effect=subprocess.SubprocessError):
            self.assertIsNone(get_macos_locale())

    @common.skipUnlessMac
    def test_get_macos_locale_returns_none_when_all_sources_fail(self):
        """When both the plist and the defaults command yield
        nothing, return None rather than an empty string."""
        with mock.patch(
                'bleachbit.Mac._read_global_preferences_plist',
                return_value={}), \
                mock.patch('subprocess.run') as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = ''
            self.assertIsNone(get_macos_locale())

    @common.skipUnlessMac
    def test_get_macos_locale_handles_malformed_plist(self):
        """get_macos_locale() falls back gracefully if plist data is malformed."""
        with mock.patch('bleachbit.Mac._read_global_preferences_plist',
                        return_value=['not-a-dict']), \
                mock.patch('subprocess.run') as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = ''
            self.assertIsNone(get_macos_locale())

    def test_macos_version_name(self):
        """macos_version_name() returns correct marketing name for macOS versions."""
        # Imported inline so this test runs on non-Mac platforms
        from bleachbit.Mac import macos_version_name  # pylint: disable=import-outside-toplevel
        cases = {
            '26.6.2': 'Tahoe',
            '15.1.0': 'Sequoia',
            '14.0': 'Sonoma',
            '13.5': 'Ventura',
            '12.3': 'Monterey',
            '11.0': 'Big Sur',
            # A version newer than this dictionary must return None, not a
            # wrong name.
            '99.0': None,
            '9.0': None,
            '': None,
        }
        for version, expected in cases.items():
            self.assertEqual(macos_version_name(version), expected,
                             f"Version {version} should map to {expected}")

    @common.skipUnlessMac
    def test_macos_version_name_no_arg(self):
        """macos_version_name() with no argument names the running macOS."""
        from bleachbit.Mac import macos_version_name, MACOSX_DICT_LEGACY, MACOSX_DICT_MODERN
        name = macos_version_name()
        self.assertIn(name, {**MACOSX_DICT_LEGACY, **
                      MACOSX_DICT_MODERN}.values())

    def test_macos_version_name_empty_mac_ver(self):
        """An empty platform.mac_ver() string yields None, not an exception."""
        # Imported inline so this test runs on non-Mac platforms
        from bleachbit.Mac import macos_version_name  # pylint: disable=import-outside-toplevel
        with mock.patch('platform.mac_ver', return_value=('', ('', '', ''), '')):
            self.assertIsNone(macos_version_name())

    @staticmethod
    def _make_cookie_record(domain, name='cookie_name', path='/', value='cookie_val'):
        """Build a raw binary Safari cookie record."""
        header_size = 32
        d_bytes = domain.encode('utf-8') + b'\x00'
        n_bytes = name.encode('utf-8') + b'\x00'
        p_bytes = path.encode('utf-8') + b'\x00'
        v_bytes = value.encode('utf-8') + b'\x00'
        d_off = header_size
        n_off = d_off + len(d_bytes)
        p_off = n_off + len(n_bytes)
        v_off = p_off + len(p_bytes)
        total_size = v_off + len(v_bytes)
        return (
            struct.pack('<IIIIIIII', total_size, 0, 0,
                        0, d_off, n_off, p_off, v_off)
            + d_bytes + n_bytes + p_bytes + v_bytes
        )

    def _create_binarycookies_file(self, domain_records):
        """Create a temporary binarycookies file"""
        pages = [{'records': domain_records}]
        data = _serialize_safari_cookie_records(pages)
        temp_path = self.mkstemp(suffix='.binarycookies')
        with open(temp_path, 'wb') as f:
            f.write(data)
        return temp_path

    @common.skipUnlessMac
    def test_is_safari_binarycookies(self):
        """is_safari_binarycookies correctly identifies binarycookies files."""
        rec = self._make_cookie_record('webkit.org')
        path = self._create_binarycookies_file([('webkit.org', rec)])
        self.assertTrue(is_safari_binarycookies(path))

        # Non-binarycookies file
        not_cookie = self.mkstemp()
        with open(not_cookie, 'wb') as f:
            f.write(b'SQLite format 3\x00')
        self.assertFalse(is_safari_binarycookies(not_cookie))

        # Nonexistent file
        self.assertFalse(is_safari_binarycookies(
            '/nonexistent/path/cookies.binarycookies'))

    @common.skipUnlessMac
    def test_read_safari_cookies_rejects_bad_page_marker(self):
        """Regression test: _read_safari_cookie_records() must reject a
        page whose marker doesn't match what real Safari (and this
        module's own writer) always emits, rather than trusting
        cookie_count blindly. Confirmed against a real, unmodified
        Safari Cookies.binarycookies file that this exact marker value
        (b'\\x00\\x00\\x01\\x00') is what real Safari writes.

        File layout for a single-page, single-record file: 'cook'(4) +
        page_count(4) + page_size_table(4x1) = 12 bytes of file header,
        then the page itself starts at file offset 12 (the page marker
        is its first 4 bytes).
        """
        rec = self._make_cookie_record('webkit.org')
        temp_path = self._create_binarycookies_file([('webkit.org', rec)])

        with open(temp_path, 'r+b') as f:
            f.seek(12)
            f.write(b'\xff')

        with self.assertRaises(ValueError):
            list(_read_safari_cookie_records(temp_path))

    @common.skipUnlessMac
    def test_read_safari_cookies_rejects_bad_end_of_table_marker(self):
        """Regression test: _read_safari_cookie_records() must reject a
        page whose end-of-table marker (right after the offset table)
        doesn't match what real Safari (and this module's own writer)
        always emits.

        For a single-record page, the offset table is 4 bytes (one
        entry), so the end-of-table marker sits at page offset
        8 + 1*4 = 12, i.e. file offset 12 (page start) + 12 = 24.
        """
        rec = self._make_cookie_record('webkit.org')
        temp_path = self._create_binarycookies_file([('webkit.org', rec)])

        with open(temp_path, 'r+b') as f:
            f.seek(24)
            f.write(b'\xff')

        with self.assertRaises(ValueError):
            list(_read_safari_cookie_records(temp_path))

    @common.skipUnlessMac
    def test_safari_binarycookies_roundtrip(self):
        """Roundtrip serialize, write, read, and list Safari binary cookies."""
        rec1 = self._make_cookie_record('webkit.org')
        rec2 = self._make_cookie_record('.sub.domain.org')
        path = self._create_binarycookies_file([
            ('webkit.org', rec1),
            ('sub.domain.org', rec2),
        ])

        domains = list_safari_cookies(path)
        self.assertEqual(domains, ['sub.domain.org', 'webkit.org'])

        pages, trailer = _read_safari_cookie_records(path)
        self.assertEqual(trailer, b'')
        self.assertEqual(len(pages), 1)
        self.assertEqual(len(pages[0]['records']), 2)
        self.assertEqual(pages[0]['records'][0][0], 'webkit.org')
        self.assertEqual(pages[0]['records'][1][0], 'sub.domain.org')

        # Test writing via _write_safari_cookie_records
        write_path = os.path.join(self.tempdir, 'rewritten.binarycookies')
        _write_safari_cookie_records(write_path, pages, trailer)
        self.assertEqual(list_safari_cookies(write_path),
                         ['sub.domain.org', 'webkit.org'])

    @common.skipUnlessMac
    def test_delete_safari_cookies_preview(self):
        """Preview deletion of Safari cookies computes deletion stats without modifying file."""
        rec1 = self._make_cookie_record('bugs.webkit.org')
        rec2 = self._make_cookie_record('github.com')
        path = self._create_binarycookies_file([
            ('bugs.webkit.org', rec1),
            ('github.com', rec2),
        ])

        res = delete_safari_cookies(path, {'github.com'}, really_delete=False)
        self.assertEqual(res['total_deleted'], 1)
        self.assertEqual(res['total_kept'], 1)
        self.assertFalse(res['skipped'])
        self.assertFalse(res['whole_file_deleted'])
        self.assertEqual(res['file_size_estimation_method'], 'ratio')
        # File should remain unmodified
        self.assertEqual(list_safari_cookies(path), [
                         'bugs.webkit.org', 'github.com'])

    @common.skipUnlessMac
    def test_delete_safari_cookies_selective(self):
        """Selective deletion removes unkept domains and rewrites the file."""
        rec1 = self._make_cookie_record('git.webkit.org')
        rec2 = self._make_cookie_record('github.com')
        path = self._create_binarycookies_file([
            ('git.webkit.org', rec1),
            ('github.com', rec2),
        ])

        res = delete_safari_cookies(path, {'github.com'}, really_delete=True)
        self.assertEqual(res['total_deleted'], 1)
        self.assertEqual(res['total_kept'], 1)
        self.assertFalse(res['skipped'])
        self.assertFalse(res['whole_file_deleted'])
        self.assertEqual(list_safari_cookies(path), ['github.com'])

    @common.skipUnlessMac
    def test_delete_safari_cookies_delete_all(self):
        """When no cookies match keep list, the whole file is removed."""
        rec1 = self._make_cookie_record('build.webkit.org')
        path = self._create_binarycookies_file([('build.webkit.org', rec1)])

        res = delete_safari_cookies(path, {'other.org'}, really_delete=True)
        self.assertEqual(res['total_deleted'], 1)
        self.assertEqual(res['total_kept'], 0)
        self.assertTrue(res['whole_file_deleted'])
        self.assertFalse(os.path.exists(path))

    @common.skipUnlessMac
    def test_delete_safari_cookies_no_cookies(self):
        """A file without cookies previews and cleans as nothing to do."""
        path = self._create_binarycookies_file([])

        for really_delete in (False, True):
            with self.subTest(really_delete=really_delete):
                res = delete_safari_cookies(
                    path, {'github.com'}, really_delete=really_delete)
                self.assertEqual(res['total_deleted'], 0)
                self.assertFalse(res['whole_file_deleted'])
                self.assertEqual(res['file_size_reduction'], 0)
        self.assertTrue(os.path.exists(path))

    @common.skipUnlessMac
    def test_delete_safari_cookies_keeps_trailer(self):
        """A rewrite keeps the footer and metadata and updates the checksum"""
        metadata = plistlib.dumps({'NSHTTPCookieAcceptPolicy': 2},
                                  fmt=plistlib.FMT_BINARY)
        footer = b'\x07\x17\x20\x05' + \
            struct.pack('>I', len(metadata)) + metadata
        pages = [
            {'records': [('github.com', self._make_cookie_record('github.com')),
                         ('webkit.org', self._make_cookie_record('webkit.org'))]},
            {'records': [('webkit.org', self._make_cookie_record('webkit.org'))]},
        ]
        path = self.mkstemp(suffix='.binarycookies')
        with open(path, 'wb') as f:
            # The serializer fills in the checksum
            f.write(_serialize_safari_cookie_records(
                pages, b'\0' * 4 + footer))

        res = delete_safari_cookies(path, {'github.com'}, really_delete=True)
        self.assertEqual(res['total_kept'], 1)
        self.assertEqual(list_safari_cookies(path), ['github.com'])

        with open(path, 'rb') as f:
            data = f.read()
        # The page left empty is dropped
        self.assertEqual(struct.unpack_from('>I', data, 4)[0], 1)
        page_size = struct.unpack_from('>I', data, 8)[0]
        page = data[12:12 + page_size]
        checksum = sum(page[i] for i in range(0, len(page), 4))
        self.assertEqual(data[12 + page_size:],
                         struct.pack('>I', checksum) + footer)

    @common.skipUnlessMac
    def test_delete_safari_cookies_refuses_unknown_trailer(self):
        """A trailer whose checksum does not match is left alone"""
        path = self._create_binarycookies_file([
            ('github.com', self._make_cookie_record('github.com')),
            ('webkit.org', self._make_cookie_record('webkit.org')),
        ])
        with open(path, 'ab') as f:
            f.write(b'\xff\xff\xff\xff\x07\x17\x20\x05')
        with open(path, 'rb') as f:
            original = f.read()

        for really_delete in (False, True):
            with self.subTest(really_delete=really_delete):
                with self.assertRaises(ValueError):
                    delete_safari_cookies(
                        path, {'github.com'}, really_delete=really_delete)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), original)

    @common.skipUnlessMac
    def test_delete_safari_cookies_empty_keep_list_raises(self):
        """Empty keep list raises ValueError."""
        rec1 = self._make_cookie_record('lists.webkit.org')
        path = self._create_binarycookies_file([('lists.webkit.org', rec1)])

        with self.assertRaises(ValueError):
            delete_safari_cookies(path, set(), really_delete=False)

    @common.skipUnlessMac
    def test_delete_safari_cookies_raises_when_delete_fails(self):
        """A failed whole-file delete propagates instead of being skipped"""
        rec1 = self._make_cookie_record('build.webkit.org')
        path = self._create_binarycookies_file([('build.webkit.org', rec1)])

        error = OSError(errno.EACCES, 'Permission denied', path)
        with mock.patch('bleachbit.FileUtilities.delete', side_effect=error):
            with self.assertRaises(OSError):
                delete_safari_cookies(path, {'other.org'}, really_delete=True)
        self.assertExists(path)

    @common.skipUnlessMac
    def test_delete_safari_cookies_raises_when_rewrite_fails(self):
        """A failed rewrite propagates and leaves the file unchanged"""
        path = self._create_binarycookies_file([
            ('github.com', self._make_cookie_record('github.com')),
            ('webkit.org', self._make_cookie_record('webkit.org')),
        ])
        with open(path, 'rb') as f:
            original = f.read()

        error = OSError(errno.EACCES, 'Permission denied', path)
        with mock.patch('os.replace', side_effect=error):
            with self.assertRaises(OSError):
                delete_safari_cookies(path, {'github.com'}, really_delete=True)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), original)

    @common.skipUnlessMac
    def test_cookie_module_delegates_safari(self):
        """bleachbit.Cookie delegator functions invoke Mac Safari implementations."""
        from bleachbit import Cookie
        rec1 = self._make_cookie_record('webkit.org')
        rec2 = self._make_cookie_record('bleachbit.org')
        path = self._create_binarycookies_file([
            ('webkit.org', rec1),
            ('bleachbit.org', rec2),
        ])

        # list_cookies
        cookie_list = Cookie.list_cookies(path)
        self.assertEqual(cookie_list, [('bleachbit.org',), ('webkit.org',)])

        # delete_cookies preview
        preview = Cookie.delete_cookies(
            path, {'bleachbit.org'}, really_delete=False)
        self.assertEqual(preview['total_deleted'], 1)
        self.assertEqual(preview['total_kept'], 1)

        # delete_cookies execute
        result = Cookie.delete_cookies(
            path, {'bleachbit.org'}, really_delete=True)
        self.assertEqual(result['total_deleted'], 1)
        self.assertEqual(result['total_kept'], 1)
        self.assertEqual(Cookie.list_cookies(path), [('bleachbit.org',)])

    @common.skipUnlessMac
    def test_vuze_cookie_keep_list(self):
        """Vuze preserves kept domains in both macOS cookie locations."""
        from bleachbit.CleanerML import CleanerML

        records = [(domain, self._make_cookie_record(domain))
                   for domain in ('keep.example', 'remove.example')]
        data = _serialize_safari_cookie_records([{'records': records}])
        paths = []
        for folder in ('Cookies', 'HTTPStorages'):
            directory = self.mkdir(os.path.join('Library', folder))
            path = os.path.join(directory, 'com.azureus.vuze.binarycookies')
            paths.append(self.write_file(path, data))

        with common.set_temporary_env('HOME', self.tempdir), \
                mock.patch('bleachbit.Action.load_keep_list',
                           return_value={'keep.example'}):
            cleaner = CleanerML('cleaners/vuze.xml').get_cleaner()
            commands = list(cleaner.get_commands('cookies'))
            self.assertCountEqual([cmd.path for cmd in commands], paths)
            for cmd in commands:
                with self.subTest(path=cmd.path):
                    list(cmd.execute(True))
                    self.assertEqual(
                        list_safari_cookies(cmd.path), ['keep.example'])

    @common.skipUnlessMac
    def test_real_safari_cookies_read_sanity(self):
        """Reading real Safari cookie files must not crash or yield garbage."""
        from bleachbit import Cookie

        patterns = (
            '~/Library/Containers/com.apple.Safari/Data/Library/Cookies/Cookies.binarycookies',
            '~/Library/HTTPStorages/*.binarycookies',
        )
        paths = [
            path
            for pattern in patterns
            for path in glob.glob(os.path.expanduser(pattern))
        ]
        if not paths:
            self.skipTest('no real Safari cookie files present on this system')

        if not is_full_disk_access_enabled():
            self.skipTest('Full Disk Access is not enabled')

        for path in paths:
            self.assertTrue(is_safari_binarycookies(path))

            domains = list_safari_cookies(path)
            self.assertIsInstance(domains, list)
            self.assertEqual(Cookie.list_cookies(
                path), [(d,) for d in domains])

            for domain in domains:
                self.assertIsInstance(domain, str)
                self.assertTrue(domain)
                self.assertNotIn('\x00', domain)

    def test_bind_libintl_domain_calls_libintl(self):
        """bind_libintl_domain() binds the text domain through libintl.

        Python builds for macOS (Homebrew, python.org) lack
        locale.bindtextdomain(), so Gtk.Builder never finds bleachbit.mo
        unless libintl is called directly. Mocked, so it runs on any OS.
        """
        from bleachbit.Mac import bind_libintl_domain
        fake_lib = mock.MagicMock()
        fake_lib.libintl_bindtextdomain.return_value = b'/some/locale'
        with mock.patch('ctypes.CDLL', return_value=fake_lib), \
                mock.patch('os.geteuid', return_value=501, create=True):
            self.assertTrue(bind_libintl_domain('bleachbit', '/some/locale'))
        fake_lib.libintl_bindtextdomain.assert_called_once_with(
            b'bleachbit', b'/some/locale')
        fake_lib.libintl_bind_textdomain_codeset.assert_called_once_with(
            b'bleachbit', b'UTF-8')
        fake_lib.libintl_textdomain.assert_called_once_with(b'bleachbit')

    @common.skipUnlessMac
    def test_bind_libintl_domain_absolute_paths(self):
        """bind_libintl_domain() does not pass relative paths to dlopen"""
        from bleachbit.Mac import bind_libintl_domain
        names = []

        def record(name):
            names.append(name)
            raise OSError('not found')
        with mock.patch('ctypes.CDLL', side_effect=record), \
                mock.patch('ctypes.util.find_library', return_value=None), \
                mock.patch('os.geteuid', return_value=501), \
                mock.patch.dict(os.environ, {
                    'DYLD_LIBRARY_PATH': ':/bundle/lib:.',
                    'DYLD_FALLBACK_LIBRARY_PATH': 'relative/lib',
                }):
            self.assertFalse(bind_libintl_domain('bleachbit', '/some/locale'))
        self.assertTrue(all(os.path.isabs(n) for n in names), names)
        self.assertIn(os.path.join('/bundle/lib', 'libintl.8.dylib'), names)

    @common.skipUnlessMac
    def test_bind_libintl_domain_root(self):
        """Root checks the full library path before loading it"""
        from bleachbit.Mac import bind_libintl_domain
        names = []

        def record(name):
            names.append(name)
            raise OSError('not found')
        with mock.patch('ctypes.CDLL', side_effect=record), \
                mock.patch('ctypes.util.find_library',
                           return_value='/Users/me/lib/libintl.dylib'), \
                mock.patch('os.geteuid', return_value=0), \
                mock.patch('bleachbit.Mac._path_is_root_safe',
                           side_effect=lambda path, regular_file:
                           regular_file and path == '/usr/local/lib/libintl.8.dylib'), \
                mock.patch.dict(os.environ, {'DYLD_LIBRARY_PATH': '/bundle/lib',
                                             'DYLD_FALLBACK_LIBRARY_PATH': ''}):
            self.assertFalse(bind_libintl_domain('bleachbit', '/some/locale'))
        self.assertEqual(names, ['/usr/local/lib/libintl.8.dylib'])

    def test_bind_libintl_domain_library_missing(self):
        """bind_libintl_domain() returns False when libintl cannot be loaded."""
        from bleachbit.Mac import bind_libintl_domain
        with mock.patch('ctypes.CDLL', side_effect=OSError('not found')), \
                mock.patch('ctypes.util.find_library', return_value=None):
            self.assertFalse(bind_libintl_domain('bleachbit', '/some/locale'))

    def test_empty_trash_with_finder(self):
        """Finder measures and empties the trash"""
        from bleachbit import Mac
        from bleachbit.Options import options
        # answer of Finder, (n_deleted, n_special, size)
        for answer, expected in (
                ('2 3 9765 1\n', (3, 0, 9765 * 1024)),
                # incomplete, such as with a folder in the trash
                ('2 3 9765 0\n', (0, 1, None)),
                ('', (0, 1, None)),
                ('0 0 0 1\n', None)):
            with self.subTest(answer=answer), \
                    mock.patch.object(options, 'get_whitelist_paths',
                                      return_value=[]), \
                    mock.patch.object(
                        Mac, 'resolve_exe', return_value='osascript'), \
                    mock.patch.object(Mac.subprocess, 'run') as run:
                # The preview measures. Cleaning measures, empties and
                # measures again.
                run.side_effect = [
                    mock.Mock(returncode=0, stdout=out, stderr='')
                    for out in (answer, answer, '', '0 0 0 1\n')]
                preview = list(Mac.EmptyTrash().execute(False))
                self.assertEqual(1, run.call_count)
                done = list(Mac.EmptyTrash().execute(True))
                self.assertEqual(4 if expected else 2, run.call_count)
                self.assertEqual(preview, done)
                self.assertEqual(
                    [expected] if expected else [],
                    [(ret['n_deleted'], ret['n_special'], ret['size'])
                     for ret in preview])

    def test_empty_trash_with_finder_refused(self):
        """The user does not let BleachBit control Finder"""
        from bleachbit import Mac
        with mock.patch.object(Mac, 'resolve_exe', return_value='osascript'), \
                mock.patch.object(Mac.subprocess, 'run',
                                  return_value=mock.Mock(
                                      returncode=1, stdout='',
                                      stderr='(-1743)')):
            with self.assertRaises(PermissionError):
                list(Mac.EmptyTrash().execute(True))

    def test_empty_trash_with_finder_incomplete(self):
        """It is an error when something stays in the trash"""
        from bleachbit import Mac
        with mock.patch.object(Mac, 'resolve_exe', return_value='osascript'), \
                mock.patch.object(Mac.subprocess, 'run',
                                  return_value=mock.Mock(
                                      returncode=0, stdout='1 1 4 1\n',
                                      stderr='')):
            with self.assertRaises(PermissionError):
                list(Mac.EmptyTrash().execute(True))

    def test_empty_trash_with_finder_keep_list(self):
        """Finder is not asked when the keep list has a file in any trash"""
        from bleachbit import Mac
        from bleachbit.Options import options
        volume = '/Volumes/Backup/.Trashes/501'
        for kept in (os.path.expanduser('~/.Trash/keep.txt'),
                     volume + '/keep.txt'):
            with self.subTest(kept=kept), \
                    mock.patch.object(
                        Mac, 'finder_trash_paths', return_value=[
                            os.path.expanduser('~/.Trash'), volume]), \
                    mock.patch.object(options, 'get_whitelist_paths',
                                      return_value=[('file', kept)]), \
                    mock.patch.object(Mac.subprocess, 'run') as run:
                list(Mac.EmptyTrash().execute(True))
                run.assert_not_called()

    def test_finder_trash_paths(self):
        """List the trash of each volume, also when macOS hides it"""
        from bleachbit import Mac
        uid = str(os.getuid()) if hasattr(os, 'getuid') else '501'

        def lstat(path):
            if path.startswith('/Volumes/Empty'):
                raise OSError(errno.ENOENT, '')
            if path.startswith('/Volumes/Hidden'):
                raise OSError(errno.EPERM, '')

        with mock.patch.object(Mac.glob, 'glob', return_value=[
                '/Volumes/Startup', '/Volumes/Disk', '/Volumes/Empty',
                '/Volumes/Hidden']), \
                mock.patch.object(Mac.os, 'getuid', create=True,
                                  return_value=int(uid)), \
                mock.patch.object(
                    Mac.os.path, 'islink',
                    side_effect=lambda path: path == '/Volumes/Startup'), \
                mock.patch.object(Mac.os, 'lstat', side_effect=lstat):
            self.assertEqual(
                [os.path.expanduser('~/.Trash')] +
                [os.path.join('/Volumes/' + name, '.Trashes', uid)
                 for name in ('Disk', 'Hidden')],
                Mac.finder_trash_paths())

    def test_trash_blocked_by_privacy(self):
        """Finder is used only when macOS refuses to list the trash"""
        from bleachbit import Mac, Unix
        for error, expected in ((errno.EPERM, True), (errno.ENOENT, False)):
            with self.subTest(error=error), \
                    mock.patch.object(Unix, 'IS_MAC', True), \
                    mock.patch.object(Unix.bleachbit.FileUtilities,
                                      'pin_home_top', return_value='/top'), \
                    mock.patch.object(Unix, 'children_below',
                                      return_value=iter(())), \
                    mock.patch.object(Unix.glob, 'glob', return_value=[]), \
                    mock.patch.object(Unix, 'get_mount_points',
                                      return_value=[]), \
                    mock.patch.object(Unix.os, 'scandir',
                                      side_effect=OSError(error, '')):
                found = [isinstance(c, Mac.EmptyTrash)
                         for c in Unix.get_trash_paths()]
            self.assertEqual(expected, any(found))
