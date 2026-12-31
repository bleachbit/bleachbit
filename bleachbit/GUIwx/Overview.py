# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""Summary and explanations beside the native cleaner tree."""

import wx

from bleachbit.GUIwx.Accessibility import (
    set_accessible_description, set_accessible_name)
from bleachbit.Language import get_text as _


class Overview(wx.ScrolledWindow):
    """Show context for the selection without rebuilding the controls.

    Keyboard navigation in the tree updates the explanation in place.
    Ctrl+I focuses this page and exposes the same information as text.
    """

    def __init__(self, parent, on_find, on_files, on_errors, on_answer,
                 on_wipe, on_settings):
        super().__init__(parent, style=wx.VSCROLL | wx.TAB_TRAVERSAL)
        self.SetScrollRate(0, self.FromDIP(10))
        self._margin = self.FromDIP(18)
        self._width = 0
        self._text = {}
        self._body = wx.BoxSizer(wx.VERTICAL)
        self.kicker = self._label(bold=True)
        self.title = self._label(bold=True, scale=1.6)
        self.summary = self._label()
        self.reviewing = None
        self.remember = wx.CheckBox(self, label=_('Remember my choice'))
        self._body.Add(self.remember, 0, wx.BOTTOM, self.FromDIP(10))
        answers = wx.WrapSizer()
        self.decline = wx.Button(self, label=_('Leave unchecked'))
        self.accept = wx.Button(self, label=_('Enable anyway'))
        self.skip_all = wx.Button(self, label=_('Skip remaining'))
        for button, answer in ((self.decline, False), (self.accept, True),
                               (self.skip_all, None)):
            button.Bind(wx.EVT_BUTTON, lambda _evt,
                        value=answer: on_answer(value))
            set_accessible_description(button, self.readable_text)
            answers.Add(button, 0, wx.RIGHT | wx.BOTTOM, self.FromDIP(8))
        self._body.Add(answers, 0, wx.EXPAND)
        self._links = wx.WrapSizer()
        self.files = wx.Button(self, label=_('View all files'))
        self.files.Bind(wx.EVT_BUTTON, on_files)
        self.errors = wx.Button(self, label=_('Review errors'))
        self.errors.Bind(wx.EVT_BUTTON, on_errors)
        for button in (self.files, self.errors):
            self._links.Add(button, 0, wx.RIGHT | wx.BOTTOM, self.FromDIP(8))
        self._body.Add(self._links, 0, wx.EXPAND)

        self.wipe_note = self._label(bold=True)
        self.preview_wipe = wx.Button(self, label=_('Preview wipe files'))
        self.dismiss_wipe = wx.Button(self, label=_('Dismiss'))
        wipe_actions = wx.WrapSizer()
        for button, preview in ((self.preview_wipe, True),
                                (self.dismiss_wipe, False)):
            button.Bind(wx.EVT_BUTTON, lambda _evt,
                        value=preview: on_wipe(value))
            set_accessible_description(
                button, lambda: self._text[self.wipe_note])
            wipe_actions.Add(button, 0, wx.RIGHT | wx.BOTTOM, self.FromDIP(8))
        self._body.Add(wipe_actions, 0, wx.EXPAND)

        self.caches = self._choice(_('Find caches'), 'cache', on_find)
        self.cache_note = self._label()
        self.cookies = self._choice(_('Find cookies'), 'cookies', on_find)
        self.cookie_note = self._label()
        self._line = wx.StaticLine(self)
        self._body.Add(self._line, 0, wx.EXPAND | wx.TOP | wx.BOTTOM,
                       self.FromDIP(12))
        self.name = self._label(bold=True, scale=1.2)
        self.description = self._label()
        self.settings = {
            'custom': self._choice(
                _('Manage custom paths\u2026'), 'custom', on_settings),
            'cookies': self._choice(
                _('Manage cookies to keep\u2026'), 'cookies', on_settings)}
        self.caution = self._label(bold=True)
        self.consequences = self._label()
        self.checked_title = self._label(bold=True)
        self.checked = self._label()
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(self._body, 0, wx.EXPAND | wx.ALL, self._margin)
        self.SetSizer(outer)
        set_accessible_name(self, self.readable_text)
        self.Bind(wx.EVT_SIZE, self._on_size)
        set_accessible_description(self.remember, self.readable_text)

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

    def _choice(self, text, key, handler):
        button = wx.Button(self, label=text)
        button.Bind(wx.EVT_BUTTON, lambda _evt: handler(key))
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

    def show_wipe_offer(self, show):
        """Include an optional recovery action in the next display."""
        self._set_text(self.wipe_note, _(
            'An interrupted disk wipe left temporary files behind.')
            if show else '')
        for control in (self.preview_wipe, self.dismiss_wipe):
            control.Enable(show)
            control.Show(show)

    def display(self, *, kicker, title, summary, files=False,
                errors=False, start=False, name='', description='',
                checked_title='', checked='',
                consequences='', review=None, more=False, after_clean=False):
        """Change information without moving focus out of the tree."""
        self._set_text(self.kicker, kicker)
        self._set_text(self.title, title)
        self._set_text(self.summary, summary)
        if review != self.reviewing:
            self.remember.SetValue(False)
            self.reviewing = review
        for control in (self.remember, self.decline, self.accept):
            control.Enable(bool(review))
            control.Show(bool(review))
        self.skip_all.Show(more)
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
        self._line.Show(bool(name or consequences or checked))
        self._set_text(self.name, name)
        self._set_text(self.description, description)
        heading = _('For your next clean') if after_clean else _(
            'Before you clean')
        self._set_text(self.caution, heading if consequences else '')
        self._set_text(self.consequences, consequences)
        self._set_text(self.checked_title, checked_title if checked else '')
        self._set_text(self.checked, checked)
        self.Layout()
        self.FitInside()
