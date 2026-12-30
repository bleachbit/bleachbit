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
import subprocess
import sys
from contextlib import closing
from unittest import mock

from bleachbit.Log import (DelayLog, NoFollowFileHandler,
                           escape_control_chars, init_log)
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
        try:
            os.symlink(target, link)
        except OSError as e:
            if os.name == 'nt' and e.winerror == 1314:
                self.skipTest('Windows symlink creation requires privilege')
            raise
        with mock.patch('bleachbit.Log._windows_debug_log_requires_strict_path', return_value=False), \
                mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', link]):
            logger = init_log()
        new_handlers = [h for h in logger.handlers
                        if h not in self.saved_handlers]
        self.assertFalse(any(isinstance(h, logging.FileHandler)
                             for h in new_handlers))
        self.assertTrue(os.path.islink(link))
        with open(target, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'previous content\n')

    @common.skipUnlessLinux
    def test_init_log_debug_log_through_symlinked_directory(self):
        """An unprivileged user can log through a link such as /home."""
        target = self.mkdtemp(prefix='target-')
        nested = self.mkdtemp(dir=target, prefix='nested-')
        link = os.path.join(self.tempdir, 'linked-home')
        os.symlink(target, link)
        path = os.path.join(link, os.path.basename(nested), 'debug.log')

        with mock.patch.object(os, 'geteuid', return_value=1000), \
                mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', path]):
            init_log()

        with open(os.path.join(nested, 'debug.log'), encoding='utf-8') as f:
            self.assertIn('Debug log file initialized', f.read())

    @common.skipUnlessLinux
    def test_debug_log_parent_symlink_as_root(self):
        """As root, do not append to or create logs under a symlinked directory."""
        target = self.mkdtemp(prefix='target-')
        nested = self.mkdtemp(dir=target, prefix='nested-')
        existing = self.write_file(os.path.join(target, 'existing.log'),
                                   text='previous content\n')
        link = os.path.join(self.tempdir, 'link')
        os.symlink(target, link)

        for path in (os.path.join(link, 'existing.log'),
                     os.path.join(link, os.path.basename(nested), 'new.log')):
            with self.subTest(path=path), mock.patch.object(os, 'geteuid', return_value=0), \
                    self.assertRaises(OSError):
                NoFollowFileHandler(path, encoding='utf-8').close()
        with open(existing, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'previous content\n')
        self.assertNotExists(os.path.join(nested, 'new.log'))

    @common.skipUnlessWindows
    def test_debug_log_junction(self):
        """Only unelevated logs can traverse a junction in a parent directory."""
        target = self.mkdtemp(prefix='target-')
        nested = self.mkdtemp(dir=target, prefix='nested-')
        existing = self.write_file(os.path.join(target, 'existing.log'),
                                   text='previous content\n')
        junction = os.path.join(self.tempdir, 'junction')
        subprocess.check_call(['cmd', '/c', 'mklink', '/J', junction, target],
                              cwd=self.tempdir)
        junction_paths = (os.path.join(junction, 'existing.log'),
                          os.path.join(junction, os.path.basename(nested), 'new.log'))
        with mock.patch('bleachbit.Log._windows_debug_log_requires_strict_path', return_value=True):
            for path in (junction, *junction_paths):
                with self.subTest(path=path), self.assertRaises(OSError):
                    NoFollowFileHandler(path, encoding='utf-8').close()
        with open(existing, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'previous content\n')
        new = os.path.join(nested, 'new.log')
        self.assertNotExists(new)

        with mock.patch('bleachbit.Log._windows_debug_log_requires_strict_path', return_value=False):
            with self.assertRaises(OSError):
                NoFollowFileHandler(junction, encoding='utf-8').close()
            for path in junction_paths:
                with closing(NoFollowFileHandler(path, encoding='utf-8')) as handler:
                    handler.stream.write('new content\n')
        with open(existing, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'previous content\nnew content\n')
        with open(new, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'new content\n')

    @common.skipUnlessWindows
    def test_debug_log_subst_drive(self):
        """Only unelevated logs can use a SUBST drive."""
        import win32api

        drives = win32api.GetLogicalDriveStrings().upper().split('\0')
        drive = next((letter + ':' for letter in 'ZYXWVUTSRQPONMLKJIHGFED'
                      if letter + ':\\' not in drives), None)
        if drive is None:
            self.skipTest('No free drive letter for SUBST')
        target = self.mkdtemp()
        subprocess.check_call(['subst', drive, target], cwd=target)
        self.addCleanup(
            subprocess.check_call, ['subst', drive, '/D'], cwd=target)
        path = drive + '\\debug.log'

        with mock.patch('bleachbit.Log._windows_debug_log_requires_strict_path', return_value=True), \
                self.assertRaises(PermissionError):
            NoFollowFileHandler(path, encoding='utf-8').close()
        self.assertNotExists(os.path.join(target, 'debug.log'))
        with mock.patch('bleachbit.Log._windows_debug_log_requires_strict_path', return_value=False), \
                mock.patch.object(sys, 'argv', ['bleachbit', '--debug-log', path]):
            init_log()
        with open(os.path.join(target, 'debug.log'), encoding='utf-8') as f:
            self.assertIn('Debug log file initialized', f.read())

    @common.skipUnlessWindows
    def test_debug_log_requires_drive_letter_path(self):
        """Device paths, UNC paths, and alternate data streams are refused."""
        for path in (r'\\localhost\share\debug.log',
                     r'\\?\UNC\localhost\share\debug.log',
                     r'\\.\NUL',
                     os.path.join(self.tempdir, 'debug.log:stream')):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                NoFollowFileHandler(path, encoding='utf-8')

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

    def test_console_log_control_characters(self):
        """The console log shows control characters instead of sending them"""
        self.assertEqual('a\\x1b[2Jb\nc\td\\x00',
                         escape_control_chars('a\x1b[2Jb\nc\td\0'))
        init_log()
        console = [handler for handler in self.bleachbit_logger.handlers
                   if handler not in self.saved_handlers
                   and not isinstance(handler, logging.FileHandler)][0]
        record = logging.LogRecord(
            'bleachbit', logging.ERROR, __file__, 1, 'Access denied: %s',
            ('/tmp/a\x1b]0;x\x07',), None)
        self.assertEqual('Access denied: /tmp/a\\x1b]0;x\\x07',
                         console.format(record))

    def test_delay_log_read_once(self):
        """DelayLog keeps nothing written after the GUI has read it"""
        delay_log = DelayLog()
        delay_log.write('early\n')
        self.assertEqual(list(delay_log.read()), ['early\n'])
        delay_log.write('late\n')
        self.assertEqual(delay_log.queue, [])

    def test_delay_log_exit_code(self):
        """Exiting before the GUI reads DelayLog keeps the exit code"""
        code = ('import sys; from bleachbit.Log import DelayLog; '
                'sys.stderr = DelayLog(); sys.exit(0)')
        proc = subprocess.run([sys.executable, '-c', code], check=False)
        self.assertEqual(proc.returncode, 0)
