# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""In-memory file details for a single wx preview or cleanup."""

import os
import threading
import time
from typing import NamedTuple, Optional

from bleachbit.Cleaner import backends
from bleachbit.FileUtilities import bytes_to_human


class Source(NamedTuple):
    """One shared description per cleaner option, including temporary ones."""

    cleaner_id: str
    option_id: str
    cleaner_name: str
    option_name: str


class ResultRow(NamedTuple):
    """Store the original size. Format it only for a visible cell."""

    source: Source
    action: str
    size: Optional[int]
    path: str
    is_delete: bool = False

    @property
    def size_human(self):
        return bytes_to_human(self.size) if self.size is not None else '?'

    @property
    def filename(self):
        """Show the last component even for a folder ending in a slash."""
        return os.path.basename(self.path.rstrip(os.sep)) or self.path

    @property
    def folder(self):
        return os.path.dirname(self.path.rstrip(os.sep))


def display_path(path):
    """Keep one entry per line, even for filenames with undecodable bytes.

    The quoted form distinguishes a line break from a literal backslash
    and n. Never pass that representation back to the filesystem.
    """
    return path if path.isprintable() else repr(str(path))


def filter_rows(rows, needle, cancelled=None):
    """Search each path, reusing matches shared by consecutive actions."""
    previous = None
    common = False
    matches = []
    for row in rows:
        if cancelled and cancelled.is_set():
            return []
        if (previous is None or row.source is not previous.source
                or row.action != previous.action):
            common = (needle in row.source.cleaner_name.lower()
                      or needle in row.source.option_name.lower()
                      or needle in row.action.lower())
            previous = row
        if (common or needle in row.path.lower()
                or ('\\' in needle and not row.path.isprintable()
                    and needle in display_path(row.path).lower())):
            matches.append(row)
    return matches


class FileSearch(threading.Thread):
    """Return one filtered projection. A new query cancels the previous one."""

    def __init__(self, rows, needle, on_done):
        super().__init__(name='BleachBitFileSearch', daemon=True)
        self._rows = rows
        self._needle = needle
        self._on_done = on_done
        self._cancelled = threading.Event()

    def cancel(self):
        self._cancelled.set()

    def run(self):
        matches = filter_rows(self._rows, self._needle, self._cancelled)
        if not self._cancelled.is_set():
            self._on_done(self, matches)


class Results:
    """Built on the worker thread and handed off once, at completion.

    Paths never go through the GUI event queue or a temporary file.
    The virtual list and the shred dialog share these same records.
    """

    def __init__(self):
        self.rows = []
        self._sources = {}
        self._options = {}

    def append(self, operation_option, label, size, path, *, is_delete=False):
        source = self._sources.get(operation_option)
        if source is None:
            op, _, option = operation_option.partition('.')
            cleaner = backends.get(op)
            if op not in self._options:
                self._options[op] = dict(
                    cleaner.get_options()) if cleaner else {}
            name = cleaner.get_name() if cleaner else op
            option_name = self._options[op].get(option, option)
            source = Source(op, option, name or op, option_name or option)
            self._sources[operation_option] = source
        self.rows.append(ResultRow(source, label,
                                   size if isinstance(size, int) else None,
                                   path or '', is_delete))
        # A stream of cached results can run for seconds without a
        # blocking syscall. Give native paint and Abort handlers a
        # chance to acquire the GIL without posting per-file events.
        if len(self.rows) % 4096 == 0:
            time.sleep(0.001)
