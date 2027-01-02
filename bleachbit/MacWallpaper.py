# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Delete the videos that macOS downloads for moving wallpapers and screen
savers
"""

import errno
import logging
import os
import subprocess

from bleachbit import Command, FileUtilities
from bleachbit.Language import get_text as _

logger = logging.getLogger(__name__)

# macOS 14 and 15 keep the videos here. After an upgrade to macOS 26, which
# uses a folder of the user, they stay behind.
_SYSTEM_VIDEOS = '/Library/Application Support/com.apple.idleassetsd/Customer'


def system_videos():
    """Return the paths of the videos in the system folder"""
    return [
        os.path.join(dirpath, name)
        for dirpath, _dirs, names in os.walk(_SYSTEM_VIDEOS)
        for name in names if name.lower().endswith('.mov')]


class DeleteSystemVideos:
    """Command to delete the videos in the system folder

    They belong to the system, so macOS asks for an administrator. The
    shell command is fixed: nothing in it comes from file names.
    """

    path = _SYSTEM_VIDEOS

    def __str__(self):
        return f'Command to delete the videos in {self.path}'

    def execute(self, really_delete):
        """Make changes and return results"""
        videos = system_videos()
        if not videos:
            return
        # One command deletes all of them, so it cannot spare one.
        if any(FileUtilities.whitelisted(path)
               for path in [self.path] + videos):
            yield Command.ret_keep_list(self.path)
            return
        size = sum(FileUtilities.getsize(path) for path in videos)
        if really_delete:
            script = (
                'do shell script "/usr/bin/find '
                f"'{_SYSTEM_VIDEOS}' -type f -iname '*.mov' -delete"
                '" with administrator privileges')
            result = subprocess.run(
                ['/usr/bin/osascript', '-e', script], capture_output=True,
                encoding='utf-8', errors='replace', check=False)
            if system_videos():
                logger.info('the system videos were not deleted: %s',
                            result.stderr.strip())
                raise PermissionError(
                    errno.EPERM, os.strerror(errno.EPERM), self.path)
        yield {'label': _('Delete'),
               'n_deleted': len(videos), 'n_special': 0,
               'path': self.path, 'size': size}


def aerial_videos():
    """Yield commands for downloaded wallpaper videos"""
    if system_videos():
        yield DeleteSystemVideos()
    # macOS 26
    dirname = os.path.expanduser(
        '~/Library/Application Support/com.apple.wallpaper/aerials/videos')
    top = FileUtilities.pin_home_top(dirname)
    if top is None:
        return
    for path, _st in FileUtilities.children_below(
            dirname, same_device=True, top=top):
        if path.lower().endswith('.mov'):
            yield Command.Delete(path, top=top)
