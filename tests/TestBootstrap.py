# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""Test process setup on the current platform."""

import os
import unittest
from unittest import mock

from bleachbit import Bootstrap, IS_WINDOWS


class BootstrapTestCase(unittest.TestCase):
    """Test the launcher's choice before importing a GUI toolkit."""

    def test_bootstrap_once(self):
        """Default callers keep GTK setup. Other launchers can skip it."""
        platform_setup = '_bootstrap_windows' if IS_WINDOWS else '_bootstrap_posix'
        for kwargs in ({}, {'gtk': False}):
            with self.subTest(kwargs=kwargs), \
                    mock.patch.object(Bootstrap, '_bootstrapped', False), \
                    mock.patch.object(Bootstrap, platform_setup) as setup, \
                    mock.patch.object(Bootstrap, '_apply_fontconfig_backend_preference') as font, \
                    mock.patch.object(Bootstrap, '_suppress_pygobject_asyncio_deprecations') as filters, \
                    mock.patch('bleachbit._harden_dll_search_path') as harden:
                Bootstrap.bootstrap(**kwargs)
                Bootstrap.bootstrap()
                gtk = kwargs.get('gtk', True)
                if IS_WINDOWS:
                    harden.assert_called_once_with()
                    setup.assert_called_once_with(gtk=gtk)
                else:
                    setup.assert_called_once_with()
                self.assertEqual(font.call_count, int(gtk))
                self.assertEqual(filters.call_count, int(gtk))

    def test_bootstrap_without_gtk(self):
        """Still populate the cleaner environment without GTK overrides."""
        with mock.patch.dict(os.environ), \
                mock.patch.object(Bootstrap, '_bootstrapped', False):
            if IS_WINDOWS:
                os.environ.pop('documents', None)
                os.environ.pop('XDG_DATA_DIRS', None)
                os.environ['FONTCONFIG_FILE'] = 'original'
                Bootstrap.bootstrap(gtk=False)
                self.assertTrue(os.environ['documents'])
                self.assertNotIn('XDG_DATA_DIRS', os.environ)
                self.assertEqual(os.environ['FONTCONFIG_FILE'], 'original')
            else:
                os.environ.pop('XDG_CACHE_HOME', None)
                Bootstrap.bootstrap(gtk=False)
                self.assertTrue(os.environ['XDG_CACHE_HOME'])
