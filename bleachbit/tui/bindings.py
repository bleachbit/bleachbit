# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""Translate Textual key descriptions in the active language."""

from dataclasses import replace

from bleachbit.Language import get_text as _


class TranslatedBindingsMixin:
    """Keep class-level BINDINGS untranslated until Textual creates an instance."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Textual shallow-copies the binding map, so replace each list to
        # leave the class defaults intact for the next instance.
        by_key = self._bindings.key_to_bindings
        for key, bindings in by_key.items():
            by_key[key] = [
                replace(binding, description=_(binding.description))
                if binding.description else binding
                for binding in bindings
            ]
