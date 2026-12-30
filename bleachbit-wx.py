#!/usr/bin/env python3
# vim: ts=4:sw=4:expandtab
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Launcher for the experimental wxPython front-end.

Usage::

    python3 bleachbit-wx.py

This front-end coexists with the GTK GUI (``bleachbit.py``) and the
CLI (``bleachbit.py --help``).  It shares the same backend modules
(``Cleaner``, ``CleanerML``, ``Options``, ``Worker``) and on-disk
configuration.
"""

import os
import sys
from importlib import import_module


def main():
    # Mirror the Linux path fix-up from bleachbit.py so the script
    # works from a system install too.
    if os.name == 'posix' and os.path.isdir('/usr/share/bleachbit'):
        sys.path.append('/usr/share/')

    # Handle --sysinfo without requiring wx (but use wx info if available).
    if '--sysinfo' in sys.argv[1:]:
        from bleachbit.SystemInformation import get_system_information
        print(get_system_information(gui='wx'))
        return 0

    if '--list' in sys.argv[1:]:
        from bleachbit.CLI import list_cleaners
        list_cleaners()
        return 0

    try:
        import_module('wx')
    except ImportError as exc:
        sys.stderr.write(
            'wxPython is required for this GUI.  Install with:\n'
            '    pip install wxPython\n'
            '\n%s\n' % exc)
        return 2

    from bleachbit.GUIwx.App import run
    return run(auto_exit='--exit' in sys.argv[1:])


if __name__ == '__main__':
    sys.exit(main())
