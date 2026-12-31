# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Common dialogs for the experimental wxPython GUI.

These are the wx counterparts of the dialogs in ``bleachbit.GuiBasic``
and reuse its translated msgids.  They use ``wx.RichMessageDialog``,
which is the native task dialog on Windows, so screen readers read the
title, the message, the checkbox and the buttons without extra work.
"""

# pylint: disable=duplicate-code

import logging
import os
from urllib.parse import urlsplit

import wx

import bleachbit
from bleachbit import IS_MAC, IS_POSIX
from bleachbit.GUIwx.Accessibility import set_accessible_name
from bleachbit.Language import get_text as _
from bleachbit.Options import options

logger = logging.getLogger(__name__)


def gtk_mnemonic_to_wx(label):
    """Convert a translated GTK menu mnemonic to wx syntax.

    GTK marks a mnemonic with ``_`` and escapes a literal underscore as
    ``__``. wx uses ``&`` and escapes a literal ampersand as ``&&``.
    Reusing the GTK menu msgids lets the wx front-end benefit from the
    existing translations without displaying the GTK mnemonic marker.
    """
    converted = []
    index = 0
    while index < len(label):
        char = label[index]
        if char == '&':
            converted.append('&&')
        elif char == '_':
            if index + 1 < len(label) and label[index + 1] == '_':
                converted.append('_')
                index += 1
            elif index + 1 == len(label):
                # A dangling GTK marker cannot designate a mnemonic.
                converted.append('_')
            else:
                converted.append('&')
        else:
            converted.append(char)
        index += 1
    return ''.join(converted)


def _cancel_label():
    # TRANSLATORS: Label for the Cancel button in several dialog windows:
    # file chooser, folder choose, delete confirmation, and warning dialogs.
    # The underscore indicates the accelerator key.
    return gtk_mnemonic_to_wx(_("_Cancel"))


class SettingsReadErrorDialog(wx.Dialog):
    """Choose how to proceed when the keep list may be unavailable."""

    def __init__(self, parent):
        super().__init__(parent, title=_("Settings could not be read"),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        layout = wx.BoxSizer(wx.VERTICAL)
        notice = wx.StaticText(self, label=_(
            "Cleaning is paused. Files and folders on your keep list may "
            "be deleted if you continue.\n\n"
            "Reset settings renames the old settings file and restores "
            "defaults without starting a clean.\n\n"
            "Clean for now allows cleaning for this session only. Restart "
            "BleachBit after repairing the settings file."))
        notice.Wrap(self.FromDIP(480))
        layout.Add(notice, 0, wx.ALL, 12)
        details = wx.TextCtrl(
            self, value=f'{bleachbit.options_file}\n{options.read_error}',
            style=wx.TE_MULTILINE | wx.TE_READONLY)
        set_accessible_name(details, _("Settings could not be read"))
        details.SetMinSize(self.FromDIP((480, 80)))
        layout.Add(details, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.AddStretchSpacer()
        reset = wx.Button(self, wx.ID_RESET,
                          gtk_mnemonic_to_wx(_("_Reset settings")))
        reset.Bind(wx.EVT_BUTTON, lambda _evt: self.EndModal(wx.ID_RESET))
        clean = wx.Button(
            self, wx.ID_OK, gtk_mnemonic_to_wx(_("_Clean for now")))
        cancel = wx.Button(self, wx.ID_CANCEL, _cancel_label())
        cancel.SetDefault()
        cancel.SetFocus()
        self.SetEscapeId(wx.ID_CANCEL)
        buttons.Add(reset)
        buttons.Add(clean, 0, wx.LEFT, 8)
        buttons.Add(cancel, 0, wx.LEFT, 8)
        layout.Add(buttons, 0, wx.EXPAND | wx.ALL, 12)
        self.SetSizerAndFit(layout)


def add_delete_buttons(dialog, layout, confirm):
    """Add the optional expert setting and default to Cancel."""
    checkbox = None
    if confirm is not None:
        checkbox = wx.CheckBox(dialog, label=_("Confirm before delete"))
        checkbox.SetValue(confirm)
        layout.Add(checkbox, 0, wx.LEFT | wx.RIGHT, 12)
    buttons = dialog.CreateButtonSizer(wx.OK | wx.CANCEL)
    dialog.FindWindow(wx.ID_OK).SetLabel(gtk_mnemonic_to_wx(_("_Delete")))
    cancel = dialog.FindWindow(wx.ID_CANCEL)
    cancel.SetLabel(_cancel_label())
    cancel.SetDefault()
    cancel.SetFocus()
    dialog.SetEscapeId(wx.ID_CANCEL)
    layout.Add(buttons, 0, wx.EXPAND | wx.ALL, 12)
    return checkbox


class _DeleteDetailsDialog(wx.Dialog):
    """Keep long selections readable on macOS.

    wxOSX expands rich message details into an unbounded static label.
    It can move the buttons off screen and eat ampersands in filenames.
    """

    def __init__(self, parent, title, question, message, details, confirm):
        super().__init__(parent, title=title,
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        layout = wx.BoxSizer(wx.VERTICAL)
        heading = wx.StaticText(self, label=question)
        heading.SetFont(heading.GetFont().Bold())
        heading.Wrap(self.FromDIP(540))
        layout.Add(heading, 0, wx.ALL, 12)
        if message:
            summary = wx.StaticText(self)
            summary.SetLabelText(message)
            summary.Wrap(self.FromDIP(540))
            layout.Add(summary, 0, wx.LEFT | wx.RIGHT, 12)
        self.details = wx.TextCtrl(
            self, value=details,
            style=wx.TE_READONLY | wx.TE_MULTILINE | wx.TE_CHARWRAP)
        set_accessible_name(self.details, _('Details'))
        self.details.SetMinSize(self.FromDIP((540, 150)))
        layout.Add(self.details, 1, wx.EXPAND | wx.ALL, 12)
        self.confirm = add_delete_buttons(self, layout, confirm)
        self.SetSizerAndFit(layout)

    def IsCheckBoxChecked(self):  # noqa: N802 - wx.RichMessageDialog API
        return self.confirm is not None and self.confirm.GetValue()


def delete_confirmation_dialog(parent, mention_preview, *, scope='', selection='',
                               consequences=''):
    """Return whether it is OK to delete files.

    Only an approved deletion can change future confirmations in
    expert mode. Cancel and Escape leave the setting alone.
    """
    # TRANSLATORS: Title of the delete confirmation dialog.
    title = _("Delete confirmation")
    question = _("Permanently delete the selected data?")
    message = scope
    details = []
    if selection:
        if (len(selection) > 300 or selection.count('\n') > 4 or
                (IS_MAC and parent and any(
                    parent.GetTextExtent(line).width > parent.FromDIP(540)
                    for line in selection.splitlines()))):
            details.append(selection)
        else:
            message += '\n' + selection
    if mention_preview:
        message = '\n'.join(s for s in (
            message, _('Files may have changed since the preview.')) if s)
    if consequences:
        if len(consequences) > 450 or consequences.count('\n') > 6:
            details.insert(0, consequences)
        else:
            message += '\n\n' + consequences
    confirm = (bool(options.get('delete_confirmation'))
               if options.get('expert_mode') else None)
    if IS_MAC and details:
        dlg = _DeleteDetailsDialog(parent, title, question, message,
                                   '\n\n'.join(details), confirm)
    else:
        dlg = wx.RichMessageDialog(
            parent, question, title,
            wx.OK | wx.CANCEL | wx.CANCEL_DEFAULT | wx.ICON_WARNING)
        if details:
            message += '\n\n' + _('Review Details before deleting.')
            dlg.ShowDetailedText('\n\n'.join(details))
        if message:
            dlg.SetExtendedMessage(message)
        dlg.SetOKCancelLabels(
            # TRANSLATORS: Button label in the delete confirmation dialog.
            gtk_mnemonic_to_wx(_("_Delete")), _cancel_label())
        if confirm is not None:
            dlg.ShowCheckBox(_("Confirm before delete"), confirm)
    try:
        ret = dlg.ShowModal()
        if confirm is not None and ret == wx.ID_OK:
            options.set('delete_confirmation', dlg.IsCheckBoxChecked())
    finally:
        dlg.Destroy()
    return ret == wx.ID_OK


def warning_confirm_dialog(parent, option_name, warning_text,
                           show_checkbox=True):
    """Show a warning dialog when enabling an option.

    Returns a tuple ``(confirmed, remember_choice)``, like
    ``GuiBasic.warning_confirm_dialog``.  *Cancel* is the default
    button, so pressing Enter does not enable the option, and Escape
    cancels.
    """
    dlg = wx.RichMessageDialog(
        parent, warning_text,
        # TRANSLATORS: Title of a warning dialog. %(option)s is the name
        # of the option being enabled (e.g. "shred files").
        _('Enable %(option)s') % {'option': option_name},
        wx.OK | wx.CANCEL | wx.CANCEL_DEFAULT | wx.ICON_WARNING)
    dlg.SetOKCancelLabels(
        # TRANSLATORS: Button label in a warning dialog to confirm enabling an option.
        # The underscore is the accelerator key.
        gtk_mnemonic_to_wx(_('_Enable anyway')), _cancel_label())
    if show_checkbox:
        dlg.ShowCheckBox(
            # TRANSLATORS: Check button label. %(option)s is the name of
            # the option being enabled (e.g. "shred files").
            _('Remember my choice for %(option)s') % {'option': option_name})
    try:
        confirmed = dlg.ShowModal() == wx.ID_OK
        remember_choice = (confirmed and show_checkbox
                           and dlg.IsCheckBoxChecked())
    finally:
        dlg.Destroy()
    return confirmed, remember_choice


def open_url(url, parent=None, prompt=True):
    """Open an HTTP URL in the web browser, like ``GuiBasic.open_url``."""
    if not url.lower().startswith(('http://', 'https://')):
        logger.error('refusing to open URL with disallowed scheme: %s', url)
        return
    if IS_POSIX and os.getuid() == 0:
        # TRANSLATORS: This is an error message shown to root users.
        # %s expands to a web URL.
        msg = _("Because you are running as root, please manually open "
                "this link in a web browser:\n%s") % url
        wx.MessageBox(msg, style=wx.OK | wx.ICON_INFORMATION, parent=parent)
        return
    if prompt:
        # Name the whole host the browser goes to: the GTK pattern stops
        # at a digit or hyphen, and at the "@" of "user@host".
        try:
            host = urlsplit(url).hostname or url
        except ValueError:
            host = url
        dlg = wx.MessageDialog(
            parent,
            # TRANSLATORS: The question appears in a confirmation dialog.
            # %s expands to www.bleachbit.org or similar
            _("Open web browser to %s?") % host,
            # TRANSLATORS: Title of a confirmation dialog.
            _('Confirm'),
            wx.OK | wx.CANCEL | wx.ICON_QUESTION)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
        finally:
            dlg.Destroy()
    wx.LaunchDefaultBrowser(url)
