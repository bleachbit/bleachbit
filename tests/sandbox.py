# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""Create test sandboxes without importing BleachBit."""

import os
import secrets
import tempfile


def make_sandbox(prefix, parent=None):
    """Create a unique test directory with inherited permissions on Windows."""
    if os.name != 'nt':
        return tempfile.mkdtemp(prefix=prefix, dir=parent)
    # On Windows, mkdtemp's mode 0o700 can lock out non-elevated users
    # when an elevated process creates the directory (issue #2401).
    parent = os.path.abspath(parent or tempfile.gettempdir())
    while True:
        path = os.path.join(parent, prefix + secrets.token_hex(4))
        try:
            os.mkdir(path)
        except FileExistsError:
            continue
        return path
