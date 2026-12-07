# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test cases for module PruneCleaners
"""

# standard imports
import os
import shutil
import subprocess
import sys

# first party imports
from tests import common
from bleachbit.PruneCleaners import cleaner_applies_to, prune_cleaners


class PruneCleanersTestCase(common.BleachbitTestCase):
    """Test cases for PruneCleaners"""

    def test_cleaner_applies_to(self):
        """Unit test for cleaner_applies_to()"""
        # bundled cleaners: the cleaner-level os attribute is not always
        # literally the platform, which the old grep in the Makefile missed
        tests = (
            ('chromium.xml', {'linux': True, 'win32': True, 'darwin': True}),
            ('safari.xml', {'linux': False, 'win32': False, 'darwin': True}),
            ('teamviewer.xml',
             {'linux': False, 'win32': True, 'darwin': True}),
            ('windows_explorer.xml',
             {'linux': False, 'win32': True, 'darwin': False}),
            # no <action>, the <localizations> element adds one on POSIX
            ('localizations.xml',
             {'linux': True, 'win32': False, 'darwin': False,
              'freebsd14': True}),
        )
        for fn, expected in tests:
            for platform, applies in expected.items():
                self.assertEqual(
                    cleaner_applies_to(os.path.join('cleaners', fn), platform),
                    applies, f'{fn} on {platform}')

        # the os attribute on options and actions counts, too
        base = self.mkdtemp(prefix='bleachbit-cleanerml-applies')
        xml_str = """<?xml version="1.0" encoding="UTF-8"?>
<cleaner id="test"{cleaner_os}>
  <label>Test</label>
  <description>Test</description>
  <option id="opt"{option_os}>
    <label>Test</label>
    <description>Test</description>
    <action command="delete" search="file" path="~/.cache/foo"{action_os}/>
  </option>
</cleaner>"""
        tests = (
            ('', '', '', {'linux': True, 'win32': True}),
            (' os="windows"', '', '', {'linux': False, 'win32': True}),
            ('', ' os="windows"', '', {'linux': False, 'win32': True}),
            ('', '', ' os="windows"', {'linux': False, 'win32': True}),
            ('', '', ' os="unix,!macos"',
             {'linux': True, 'win32': False, 'darwin': False}),
        )
        fn = os.path.join(base, 'test.xml')
        for cleaner_os, option_os, action_os, expected in tests:
            self.write_file(fn, text=xml_str.format(
                cleaner_os=cleaner_os, option_os=option_os,
                action_os=action_os))
            for platform, applies in expected.items():
                self.assertEqual(
                    cleaner_applies_to(fn, platform), applies,
                    f'{cleaner_os}{option_os}{action_os} on {platform}')

        fn = os.path.join(base, 'empty.xml')
        self.write_file(fn, text='<?xml version="1.0"?><nothing/>')
        with self.assertRaises(ValueError):
            cleaner_applies_to(fn, 'linux')

    def test_prune_cleaners(self):
        """Unit test for prune_cleaners()"""
        base = self.mkdtemp(prefix='bleachbit-cleanerml-prune')
        for fn in ('chromium.xml', 'safari.xml', 'windows_explorer.xml'):
            shutil.copy(os.path.join('cleaners', fn), base)
        # non-XML files are left alone
        readme = os.path.join(base, 'README.txt')
        self.write_file(readme, text='not a cleaner')
        deleted = prune_cleaners(base, 'linux')
        self.assertEqual(deleted, [os.path.join(base, 'safari.xml'),
                                   os.path.join(base, 'windows_explorer.xml')])
        self.assertEqual(sorted(os.listdir(base)),
                         ['README.txt', 'chromium.xml'])
        self.assertEqual(prune_cleaners(base, 'linux'), [])

    def test_script_leaves_options_alone(self):
        """scripts/prune_cleaners.py does not write the configuration"""
        base = self.mkdtemp(prefix='bleachbit-prune-script')
        shutil.copy(os.path.join('cleaners', 'windows_explorer.xml'), base)
        options_dir = self.mkdtemp(prefix='bleachbit-prune-options')
        env = dict(os.environ, BLEACHBIT_TEST_OPTIONS_DIR=options_dir)
        proc = subprocess.run(
            [sys.executable, os.path.join('scripts', 'prune_cleaners.py'),
             'linux', base],
            capture_output=True, text=True, timeout=60, check=False, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.listdir(base), [])
        self.assertEqual(os.listdir(options_dir), [])
