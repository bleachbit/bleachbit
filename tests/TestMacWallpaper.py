# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test case for module MacWallpaper
"""

import os
from unittest import mock

from tests import common
from bleachbit import IS_WINDOWS, MacWallpaper


@common.unittest.skipIf(IS_WINDOWS, 'requires POSIX')
class MacWallpaperTestCase(common.BleachbitTestCase):
    """Test case for module MacWallpaper"""

    def test_system_videos(self):
        """Delete only videos in the system folder, as administrator"""
        folder = self.mkdtemp(prefix='bleachbit-videos')
        video = os.path.join(folder, '4KSDR240FPS', 'a.mov')
        other = os.path.join(folder, 'entries.json')
        os.makedirs(os.path.dirname(video))
        self.write_file(video, b'x' * 100000)
        self.write_file(other, b'{}')

        def run(args, **_kwargs):
            self.assertIn("-iname '*.mov' -delete", args[2])
            self.assertTrue(args[2].endswith(' with administrator privileges'))
            os.unlink(video)
            return mock.Mock(stderr='')

        with mock.patch.object(MacWallpaper, '_SYSTEM_VIDEOS', folder):
            command = MacWallpaper.DeleteSystemVideos()
            self.assertEqual(1, next(command.execute(False))['n_deleted'])
            self.assertExists(video)
            # One command deletes all videos, so it cannot spare one
            with mock.patch.object(MacWallpaper.FileUtilities, 'whitelisted',
                                   side_effect=lambda path: path == video):
                self.assertEqual(
                    0, next(command.execute(True))['n_deleted'])
            self.assertExists(video)
            # The user cancels
            with mock.patch.object(MacWallpaper.subprocess, 'run',
                                   return_value=mock.Mock(stderr='-128')):
                with self.assertRaises(PermissionError):
                    next(command.execute(True))
            with mock.patch.object(MacWallpaper.subprocess, 'run', run):
                self.assertGreater(next(command.execute(True))['size'], 0)
        self.assertNotExists(video)
        self.assertExists(other)

    def test_aerial_videos(self):
        """Find the videos of the user and of the system, and nothing else"""
        system = self.mkdtemp(prefix='bleachbit-videos-system')
        home = self.mkdtemp(prefix='bleachbit-videos-home')
        videos = os.path.join(home, 'videos')
        os.makedirs(videos)
        self.write_file(os.path.join(videos, 'a.mov'), b'x')
        self.write_file(os.path.join(videos, 'b.json'), b'x')
        with mock.patch.object(MacWallpaper, '_SYSTEM_VIDEOS', system), \
                mock.patch.object(MacWallpaper.os.path, 'expanduser',
                                  return_value=videos), \
                mock.patch.object(MacWallpaper.FileUtilities, 'pin_home_top',
                                  return_value=videos):
            commands = list(MacWallpaper.aerial_videos())
            self.assertEqual([os.path.join(videos, 'a.mov')],
                             [command.path for command in commands])
            self.write_file(os.path.join(system, 'c.mov'), b'x')
            commands = list(MacWallpaper.aerial_videos())
            self.assertEqual(2, len(commands))
            self.assertIsInstance(
                commands[0], MacWallpaper.DeleteSystemVideos)
