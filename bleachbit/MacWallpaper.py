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
import platform
import plistlib
import re
import subprocess

from bleachbit import Command, FileUtilities
from bleachbit.Language import get_text as _

logger = logging.getLogger(__name__)

# macOS 14 and 15 keep the videos here. After an upgrade to macOS 26, which
# uses a folder of the user, they stay behind.
_SYSTEM_VIDEOS = '/Library/Application Support/com.apple.idleassetsd/Customer'
_USER_VIDEOS = '~/Library/Application Support/com.apple.wallpaper/aerials/videos'

# The choices of the user for each display and space
_CHOICES = '~/Library/Application Support/com.apple.wallpaper/Store/Index.plist'
_PREFERENCES = '~/Library/Preferences/com.apple.wallpaper.plist'

_ASSET_ID = re.compile(r'^[0-9A-F]{8}(-[0-9A-F]{4}){3}-[0-9A-F]{12}$', re.I)


def system_videos_are_old():
    """Return whether this macOS no longer uses the system folder

    Python may report macOS 26 as 16, as any program built for an older
    version does.
    """
    try:
        return int(platform.mac_ver()[0].split('.', maxsplit=1)[0]) >= 16
    except ValueError:
        return False


def _load_plist(path):
    try:
        with open(os.path.expanduser(path), 'rb') as f:
            return plistlib.load(f)
    except (OSError, ValueError, plistlib.InvalidFileException) as e:
        logger.debug('cannot read %s: %s', path, e)
        return {}


def _find_asset_ids(node):
    """Yield each assetID in the choices, which nest property lists"""
    if isinstance(node, dict):
        if isinstance(node.get('assetID'), str):
            yield node['assetID']
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _find_asset_ids(child)
    elif isinstance(node, bytes) and node.startswith(b'bplist'):
        try:
            child = plistlib.loads(node)
        except (ValueError, plistlib.InvalidFileException):
            return
        yield from _find_asset_ids(child)


def chosen_videos():
    """Return the IDs of the videos that the user chose

    The ID is the name of the file. A random choice has no ID of a video
    but one such as shuffle-all-aerials, so see also is_in_use().
    """
    ids = set(_find_asset_ids(_load_plist(_CHOICES)))
    url = _load_plist(_PREFERENCES).get('SystemWallpaperURL')
    if isinstance(url, str):
        ids.add(os.path.splitext(os.path.basename(url))[0])
    return {i.upper() for i in ids if _ASSET_ID.match(i)}


def is_in_use(path, chosen):
    """Return whether the video is chosen or on the screen now"""
    name = os.path.splitext(os.path.basename(path))[0].upper()
    return name in chosen or FileUtilities.openfiles.is_open(path)


def system_videos():
    """Return the paths of the videos in the system folder"""
    return [
        os.path.join(dirpath, name)
        for dirpath, _dirs, names in os.walk(_SYSTEM_VIDEOS)
        for name in names if name.lower().endswith('.mov')]


class DeleteSystemVideos:
    """Command to delete the videos in the system folder

    They belong to the system, so macOS asks for an administrator. The
    shell command is fixed, except for the IDs of the videos to spare.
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
        chosen = chosen_videos()
        used = [path for path in videos if is_in_use(path, chosen)]
        keep = {os.path.splitext(os.path.basename(path))[0] for path in used}
        videos = [path for path in videos if path not in used]
        if not videos:
            return
        if not all(_ASSET_ID.match(name) for name in keep):
            # Only an ID is safe to put in the shell command.
            logger.info('not deleting videos: one in use has an unknown name')
            return
        size = sum(FileUtilities.getsize(path) for path in videos)
        if really_delete:
            spare = ''.join(f" ! -iname '{name}.mov'" for name in sorted(keep))
            script = (
                'do shell script "/usr/bin/find '
                f"'{_SYSTEM_VIDEOS}' -type f -iname '*.mov'{spare} -delete"
                '" with administrator privileges')
            result = subprocess.run(
                ['/usr/bin/osascript', '-e', script], capture_output=True,
                encoding='utf-8', errors='replace', check=False)
            if any(os.path.lexists(path) for path in videos):
                logger.info('the system videos were not deleted: %s',
                            result.stderr.strip())
                raise PermissionError(
                    errno.EPERM, os.strerror(errno.EPERM), self.path)
        yield {'label': _('Delete'),
               'n_deleted': len(videos), 'n_special': 0,
               'path': self.path, 'size': size}


def current_videos():
    """Yield commands for videos that this macOS can use"""
    if not system_videos_are_old():
        if system_videos():
            yield DeleteSystemVideos()
        return
    dirname = os.path.expanduser(_USER_VIDEOS)
    top = FileUtilities.pin_home_top(dirname)
    if top is None:
        return
    chosen = chosen_videos()
    for path, _st in FileUtilities.children_below(
            dirname, same_device=True, top=top):
        if path.lower().endswith('.mov') and not is_in_use(path, chosen):
            yield Command.Delete(path, top=top)


def old_videos():
    """Yield commands for videos left behind by an upgrade"""
    if system_videos_are_old() and system_videos():
        yield DeleteSystemVideos()
