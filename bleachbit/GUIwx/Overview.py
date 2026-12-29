# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""Summary and explanations beside the native cleaner tree."""

import wx

from bleachbit.GUIwx.Accessibility import set_accessible_name
from bleachbit.Language import get_text as _


class Overview(wx.ScrolledWindow):
    """Show context for the selection without rebuilding the controls.

    Keyboard navigation in the tree updates the explanation in place.
    Ctrl+I focuses this page and exposes the same information as text.
    """

    def __init__(self, parent, on_find, on_files, on_errors):
        super().__init__(parent, style=wx.VSCROLL | wx.TAB_TRAVERSAL)
        self.SetScrollRate(0, self.FromDIP(10))
        self._margin = self.FromDIP(18)
        self._width = 0
        self._text = {}
        self._body = wx.BoxSizer(wx.VERTICAL)
        self.kicker = self._label(bold=True)
        self.title = self._label(bold=True, scale=1.6)
        self.summary = self._label()
        self.scope = self._label(bold=True)
        self._links = wx.WrapSizer()
        self.files = wx.Button(self, label=_('View all files'))
        self.files.Bind(wx.EVT_BUTTON, on_files)
        self.errors = wx.Button(self, label=_('Review errors'))
        self.errors.Bind(wx.EVT_BUTTON, on_errors)
        for button in (self.files, self.errors):
            self._links.Add(button, 0, wx.RIGHT | wx.BOTTOM, self.FromDIP(8))
        self._body.Add(self._links, 0, wx.EXPAND)

        self.caches = self._choice(_('Find caches'), 'cache', on_find)
        self.cache_note = self._label()
        self.cookies = self._choice(_('Find cookies'), 'cookies', on_find)
        self.cookie_note = self._label()
        self._line = wx.StaticLine(self)
        self._body.Add(self._line, 0, wx.EXPAND | wx.TOP | wx.BOTTOM,
                       self.FromDIP(12))
        self.name = self._label(bold=True, scale=1.2)
        self.description = self._label()
        self.caution = self._label(bold=True)
        self.consequences = self._label()
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(self._body, 0, wx.EXPAND | wx.ALL, self._margin)
        self.SetSizer(outer)
        set_accessible_name(self, self.readable_text)
        self.Bind(wx.EVT_SIZE, self._on_size)

    def _label(self, bold=False, scale=1):
        label = wx.StaticText(self)
        font = label.GetFont()
        if bold:
            font.MakeBold()
        if scale != 1:
            font.SetPointSize(round(font.GetPointSize() * scale))
        label.SetFont(font)
        self._text[label] = ''
        self._body.Add(label, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(9))
        return label

    def _choice(self, text, option_id, on_find):
        button = wx.Button(self, label=text)
        button.Bind(wx.EVT_BUTTON, lambda _evt: on_find(option_id))
        self._body.Add(button, 0, wx.TOP | wx.BOTTOM, self.FromDIP(8))
        return button

    def readable_text(self):
        """Include text below the fold, without visual line breaks."""
        return '\n'.join(text for text in self._text.values() if text)

    def _set_text(self, label, text, rewrap=False):
        if rewrap or self._text[label] != text:
            self._text[label] = text
            label.SetLabelText(text)
            if text and self._width:
                label.Wrap(self._width)
        label.Show(bool(text))

    def _on_size(self, event):
        event.Skip()
        width = max(1, self.GetClientSize().width - 2 * self._margin)
        if width != self._width:
            self._width = width
            for label, text in self._text.items():
                self._set_text(label, text, rewrap=True)
            self.Layout()
            self.FitInside()

    def display(self, *, kicker, title, summary, scope='', files=False,
                errors=False, start=False, name='', description='',
                consequences=''):
        """Change information without moving focus out of the tree."""
        self._set_text(self.kicker, kicker)
        self._set_text(self.title, title)
        self._set_text(self.summary, summary)
        self._set_text(self.scope, scope)
        self.files.Show(files)
        self.errors.Show(errors)
        self.caches.Show(start)
        self.cookies.Show(start)
        self._set_text(self.cache_note, _(
            'Review temporary copies of files that applications can recreate.')
            if start else '')
        self._set_text(self.cookie_note, _(
            'Review website data. Removing cookies may sign you out.')
            if start else '')
        self._line.Show(bool(name or consequences))
        self._set_text(self.name, name)
        self._set_text(self.description, description)
        self._set_text(self.caution, _('Before you clean')
                       if consequences else '')
        self._set_text(self.consequences, consequences)
        self.Layout()
        self.FitInside()
