# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Find the cleaners that have nothing to do on a platform

Packaging runs this, so it must not import Options, which writes the
configuration of the user running the build.
"""

# standard library
import os
import xml.etree.ElementTree

# local import
from bleachbit.General import os_match, reject_xml_dtd


def parse_cleaner_xml(pathname):
    """Parse a CleanerML file and return the root element."""
    with open(pathname, 'rb') as f:
        data = f.read()
    reject_xml_dtd(data, 'CleanerML')
    return xml.etree.ElementTree.fromstring(data)


def cleaner_applies_to(pathname, platform):
    """Return whether the CleanerML file has any action for the platform

    This only reads the os attributes, so unlike CleanerML() it does not
    construct the actions and works for any platform on any host.
    """
    root = parse_cleaner_xml(pathname)
    cleaner = root if root.tag == 'cleaner' else root.find('.//cleaner')
    if cleaner is None:
        raise ValueError(f'missing <cleaner> element in {pathname}')
    if not os_match(cleaner.attrib.get('os', ''), platform):
        return False
    # handle_localizations() adds an action on POSIX
    if cleaner.find('localizations') is not None and \
            os_match('unix', platform):
        return True
    for option in cleaner.findall('option'):
        if not os_match(option.attrib.get('os', ''), platform):
            continue
        for action in option.findall('action'):
            if os_match(action.attrib.get('os', ''), platform):
                return True
    return False


def prune_cleaners(dirname, platform):
    """Delete the cleaners in dirname that have no action for the platform

    This is for packaging. Returns the deleted pathnames.
    """
    deleted = []
    for fn in sorted(os.listdir(dirname)):
        pathname = os.path.join(dirname, fn)
        if not fn.lower().endswith('.xml') or not os.path.isfile(pathname):
            continue
        if cleaner_applies_to(pathname, platform):
            continue
        os.remove(pathname)
        deleted.append(pathname)
    return deleted
