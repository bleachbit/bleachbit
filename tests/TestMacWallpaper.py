# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Test case for module MacWallpaper
"""

import os
import plistlib
from unittest import mock

from tests import common
from bleachbit import IS_WINDOWS, MacWallpaper

ID_A = 'FE876489-CBD5-479B-A8F0-1B67F0741CEA'
ID_B = '6D6834A4-2F0F-479A-B053-7D4DC5CB8EB7'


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

    def _choices(self, asset_id, url=None):
        """Return paths of sample settings with the chosen video"""
        folder = self.mkdtemp(prefix='bleachbit-wallpaper')
        choices = os.path.join(folder, 'Index.plist')
        preferences = os.path.join(folder, 'preferences.plist')
        config = plistlib.dumps({'assetID': asset_id},
                                fmt=plistlib.FMT_BINARY)
        with open(choices, 'wb') as f:
            plistlib.dump({'Displays': {'X': {'Idle': {'Content': {
                'Choices': [{
                    'Provider': 'com.apple.wallpaper.choice.aerials',
                    'Configuration': config}]}}}}}, f)
        with open(preferences, 'wb') as f:
            plistlib.dump({'SystemWallpaperURL': url} if url else {}, f)
        return mock.patch.multiple(
            MacWallpaper, _CHOICES=choices, _PREFERENCES=preferences)

    def test_chosen_videos(self):
        """Find the chosen video in both settings"""
        with self._choices(ID_A):
            self.assertEqual({ID_A}, MacWallpaper.chosen_videos())
        with self._choices('shuffle-all-aerials'):
            self.assertEqual(set(), MacWallpaper.chosen_videos())
        with self._choices('shuffle-all-aerials',
                           f'file:///Library/x/4KSDR240FPS/{ID_B}.mov'):
            self.assertEqual({ID_B}, MacWallpaper.chosen_videos())
        with mock.patch.multiple(MacWallpaper, _CHOICES='/missing',
                                 _PREFERENCES='/missing'):
            self.assertEqual(set(), MacWallpaper.chosen_videos())

    def test_system_video_in_use(self):
        """The administrator command spares the chosen video"""
        folder = self.mkdtemp(prefix='bleachbit-videos')
        for name in (ID_A, ID_B):
            self.write_file(os.path.join(folder, name + '.mov'), b'x' * 5000)

        def run(args, **_kwargs):
            self.assertIn(f"! -iname '{ID_A}.mov' -delete", args[2])
            self.assertNotIn(ID_B, args[2])
            os.unlink(os.path.join(folder, ID_B + '.mov'))
            return mock.Mock(stderr='')

        with self._choices(ID_A), \
                mock.patch.object(MacWallpaper, '_SYSTEM_VIDEOS', folder), \
                mock.patch.object(MacWallpaper.subprocess, 'run', run):
            command = MacWallpaper.DeleteSystemVideos()
            self.assertEqual(1, next(command.execute(True))['n_deleted'])
            # Only the chosen one is left
            self.assertEqual([], list(command.execute(True)))

    def test_folders_by_version(self):
        """The system folder is current or old depending on the version"""
        system = self.mkdtemp(prefix='bleachbit-videos-system')
        user = self.mkdtemp(prefix='bleachbit-videos-user')
        self.write_file(os.path.join(system, ID_A + '.mov'), b'x')
        for name in (ID_A + '.mov', ID_B + '.mov', 'c.json'):
            self.write_file(os.path.join(user, name), b'x')
        for version, old in (('14.7', False), ('15.8.4', False),
                             ('16.0', True), ('26.7.4', True)):
            with self.subTest(version=version), self._choices(ID_A), \
                    mock.patch.multiple(MacWallpaper, _SYSTEM_VIDEOS=system,
                                        _USER_VIDEOS=user), \
                    mock.patch.object(MacWallpaper.FileUtilities,
                                      'pin_home_top', return_value=user), \
                    mock.patch.object(MacWallpaper.platform, 'mac_ver',
                                      return_value=(version, (), '')):
                current = list(MacWallpaper.current_videos())
                self.assertEqual(1, len(current))
                self.assertEqual(
                    old, bool(list(MacWallpaper.old_videos())))
                if old:
                    self.assertEqual(os.path.join(user, ID_B + '.mov'),
                                     current[0].path)
                else:
                    self.assertIsInstance(
                        current[0], MacWallpaper.DeleteSystemVideos)
