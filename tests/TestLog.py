# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test case for module Log
"""

import logging
import os
import stat
import sys
from unittest import mock

from bleachbit.Log import DelayLog, init_log
from tests import common
from tests.common import pytest


class LogTestCase(common.BleachbitTestCase):
    """Test case for module Log"""

    def setUp(self):
        super().setUp()
        self.bleachbit_logger = logging.getLogger('bleachbit')
        self.saved_handlers = list(self.bleachbit_logger.handlers)
        self.saved_level = self.bleachbit_logger.level

    def tearDown(self):
        for handler in self.bleachbit_logger.handlers:
            if handler not in self.saved_handlers:
                handler.close()
        self.bleachbit_logger.handlers = self.saved_handlers
        self.bleachbit_logger.setLevel(self.saved_level)
        super().tearDown()

    @common.skipIfWindows
    def test_init_log_debug_log_file_not_world_readable(self):
        """The --debug-log file must not be created world-readable

        It can contain sensitive system info such as paths and username.
        """
        debug_log_path = os.path.join(self.tempdir, 'debug.log')
        self.assertNotExists(debug_log_path)
        with mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', debug_log_path]):
            init_log()
        self.assertExists(debug_log_path)
        mode = stat.S_IMODE(os.stat(debug_log_path).st_mode)
        self.assertEqual(mode, 0o600)

    @common.skipIfWindows
    def test_init_log_debug_log_file_existing_untouched(self):
        """init_log() must not clobber an existing debug log file's permissions"""
        debug_log_path = self.write_file(
            'existing_debug.log', text='previous content\n')
        # Any mode that init_log() would not pick on its own works here.
        # The execute bit is the harmless way to differ from its 0o600.
        os.chmod(debug_log_path, 0o700)
        with mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', debug_log_path]):
            init_log()
        mode = stat.S_IMODE(os.stat(debug_log_path).st_mode)
        self.assertEqual(mode, 0o700)
        with open(debug_log_path, encoding='utf-8') as f:
            self.assertIn('previous content', f.read())

    def test_init_log_debug_log_symlink(self):
        """A link at the --debug-log path is not followed"""
        target = self.write_file('debug_target.log', text='previous content\n')
        link = os.path.join(self.tempdir, 'debug_link.log')
        os.symlink(target, link)
        with mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', link]):
            logger = init_log()
        new_handlers = [h for h in logger.handlers
                        if h not in self.saved_handlers]
        self.assertFalse(any(isinstance(h, logging.FileHandler)
                             for h in new_handlers))
        self.assertTrue(os.path.islink(link))
        with open(target, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'previous content\n')

    def test_init_log_debug_log_hard_link(self):
        """A hard link at the --debug-log path is refused"""
        target = self.write_file('debug_hard_target.log',
                                 text='previous content\n')
        link = os.path.join(self.tempdir, 'debug_hard_link.log')
        os.link(target, link)
        argv = ['bleachbit', '--debug-log', link]
        with mock.patch.object(sys, 'argv', argv):
            logger = init_log()
        new_handlers = [h for h in logger.handlers
                        if h not in self.saved_handlers]
        self.assertFalse(any(isinstance(h, logging.FileHandler)
                             for h in new_handlers))
        with open(target, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'previous content\n')

    def test_init_log_debug_log_unwritable(self):
        """A --debug-log path that cannot be opened is skipped"""
        for debug_log_path in (os.path.join(self.tempdir, 'missing', 'debug.log'),
                               self.tempdir):
            with mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', debug_log_path]):
                logger = init_log()
            new_handlers = [h for h in logger.handlers
                            if h not in self.saved_handlers]
            self.assertFalse(any(isinstance(h, logging.FileHandler)
                                 for h in new_handlers))

    @pytest.mark.no_xdist
    def test_init_log_debug_log_undecodable_path(self):
        """A line with an undecodable path reaches the debug log"""
        debug_log_path = os.path.join(self.mkdtemp(), 'debug.log')
        with mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', debug_log_path]):
            logger = init_log()
        logger.info('path: %s', 'caf\udce9 \u4e2d')
        for handler in logger.handlers:
            handler.flush()
        with open(debug_log_path, encoding='utf-8') as f:
            self.assertIn('path: caf\\udce9 \u4e2d', f.read())

    def test_delay_log_read_once(self):
        """DelayLog keeps nothing written after the GUI has read it"""
        delay_log = DelayLog()
        delay_log.write('early\n')
        self.assertEqual(list(delay_log.read()), ['early\n'])
        delay_log.write('late\n')
        self.assertEqual(delay_log.queue, [])
