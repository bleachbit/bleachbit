# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""In-memory file details for a single wx preview or cleanup."""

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

    @property
    def size_human(self):
        return bytes_to_human(self.size) if self.size is not None else '?'

    def matches(self, needle):
        return (needle in self.path.lower()
                or needle in self.source.cleaner_name.lower()
                or needle in self.source.option_name.lower()
                or needle in self.action.lower())


class Results:
    """Built on the worker thread and handed off once, at completion.

    Paths never go through the GUI event queue or a temporary file.
    The virtual list and the shred dialog share these same records.
    """

    def __init__(self):
        self.rows = []
        self._sources = {}
        self._options = {}

    def append(self, operation_option, label, size, path):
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
                                   path or ''))
