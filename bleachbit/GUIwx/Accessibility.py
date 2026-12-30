# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Screen reader helpers for the experimental wxPython GUI.

On Windows, screen readers such as NVDA read native controls through
MSAA.  ``wx.Window.SetName`` does not change the MSAA name of a native
control, and a tooltip is not its MSAA description, so this module
attaches a small :class:`wx.Accessible` to a control when it needs an
accessible name or description.  Everything the ``wx.Accessible`` does
not answer (children, actions, ...) falls back to the standard system
implementation, so a list view still reports its rows.

A checkbox is the exception: in dark mode wx draws checkboxes itself
(``BS_OWNERDRAW``), and the standard implementation then reports a
push button with no checked state.  wx normally fixes this with its
own accessible object, which ``SetAccessible`` replaces, so the
``wx.Accessible`` here reports the checkbox role and state itself.

:class:`NoticeBar` is a :class:`wx.InfoBar` that screen readers
announce when it shows a message, like the GTK info bar.
"""

import time

import wx

# ``wx.Accessible`` is only implemented on Windows (MSAA).
_HAVE_MSAA = wx.Platform == '__WXMSW__' and hasattr(wx, 'Accessible')

# On Windows wxWidgets 3.4 raises the alert in ShowMessage() and calls
# Dismiss() from the close button. Earlier versions need both workarounds.
_NATIVE_INFOBAR = _HAVE_MSAA and wx.VERSION >= (4, 4)

# Milliseconds before a notice hides itself, as in the GTK GUI.
NOTICE_TIMEOUT_MS = 15000

# A notice repeated within this many seconds is not announced again.
_REPEAT_SECONDS = 1.0


def _resolve(value):
    return value() if callable(value) else value


if _HAVE_MSAA:
    class _LabelledAccessible(wx.Accessible):
        """Give a window an accessible name, description and role.

        ``name`` and ``description`` may be strings or callables that
        return the current text.  Anything left as ``None`` falls back
        to the system's standard accessible object, except that a
        ``wx.CheckBox`` always reports the checkbox role and state.
        """

        def __init__(self, window):
            super().__init__(window)
            self.name = None
            self.description = None
            self.role = None

        def GetName(self, childId):  # noqa: N802 - wx API
            if childId == wx.ACC_SELF and self.name is not None:
                return (wx.ACC_OK, _resolve(self.name))
            return super().GetName(childId)

        def GetDescription(self, childId):  # noqa: N802 - wx API
            if childId == wx.ACC_SELF and self.description is not None:
                return (wx.ACC_OK, _resolve(self.description))
            return super().GetDescription(childId)

        def GetRole(self, childId):  # noqa: N802 - wx API
            if childId == wx.ACC_SELF:
                if self.role is not None:
                    return (wx.ACC_OK, self.role)
                if isinstance(self.GetWindow(), wx.CheckBox):
                    return (wx.ACC_OK, wx.ROLE_SYSTEM_CHECKBUTTON)
            return super().GetRole(childId)

        def GetState(self, childId):  # noqa: N802 - wx API
            window = self.GetWindow()
            if childId == wx.ACC_SELF and isinstance(window, wx.CheckBox):
                return (wx.ACC_OK, _checkbox_state(window))
            return super().GetState(childId)

    def _checkbox_state(checkbox):
        """Return the MSAA state of a checkbox, as a native one reports it."""
        state = wx.ACC_STATE_SYSTEM_FOCUSABLE
        if not checkbox.IsEnabled():
            state |= wx.ACC_STATE_SYSTEM_UNAVAILABLE
        if not checkbox.IsShownOnScreen():
            state |= wx.ACC_STATE_SYSTEM_INVISIBLE
        if wx.Window.FindFocus() is checkbox:
            state |= wx.ACC_STATE_SYSTEM_FOCUSED
        value = checkbox.Get3StateValue()
        if value == wx.CHK_CHECKED:
            state |= wx.ACC_STATE_SYSTEM_CHECKED
        elif value == wx.CHK_UNDETERMINED:
            state |= wx.ACC_STATE_SYSTEM_MIXED
        return state
else:
    _LabelledAccessible = None


def _accessible(window):
    """Return the window's ``_LabelledAccessible``, creating it."""
    acc = getattr(window, '_bb_accessible', None)
    if acc is None:
        if _LabelledAccessible is None:
            raise RuntimeError('MSAA accessible support is unavailable')
        acc = _LabelledAccessible(window)
        window.SetAccessible(acc)
        # SetAccessible takes ownership; keep the Python wrapper alive.
        window._bb_accessible = acc  # pylint: disable=protected-access
    return acc


def set_accessible_name(window, name):
    """Name a control that has no visible label next to it.

    ``name`` may be a string or a callable returning the current name.
    """
    if not callable(name):
        window.SetName(name)
    if _HAVE_MSAA:
        _accessible(window).name = name


def set_accessible_description(window, description):
    """Give a control a description that screen readers read on focus.

    ``description`` may be a string or a callable returning the
    current description.
    """
    if _HAVE_MSAA:
        _accessible(window).description = description


def set_tooltip(window, text):
    """Set a tooltip and make screen readers read it on focus too.

    A tooltip appears only on mouse hover, so keyboard and screen
    reader users would otherwise never hear it.
    """
    window.SetToolTip(text)
    set_accessible_description(window, text)


class NoticeBar(wx.InfoBar):
    """Non-blocking notice, like the GTK info bar.

    The message hides itself after ``NOTICE_TIMEOUT_MS``.  On Windows
    the bar is exposed as an MSAA *alert* named after the message, and
    an alert event is raised whenever a message is shown, so NVDA (and
    other screen readers) speak the message without moving the focus.

    Tab goes to the close button. Its tooltip, *Hide this notification
    message.*, gives the button its name, and a screen reader reads the
    message as the button's context.
    """

    def __init__(self, parent):
        super().__init__(parent)
        if wx.Platform == '__WXMAC__':
            # On Cocoa, ShowMessage can block in the animation event loop
            # when the containing window is hidden.
            self.SetShowHideEffects(wx.SHOW_EFFECT_NONE, wx.SHOW_EFFECT_NONE)
        self._message = ''
        self._shown_at = 0.0
        self._timer = None
        self._close_button = next(
            (child for child in self.GetChildren()
             if isinstance(child, wx.Button)), None)
        if _HAVE_MSAA:
            acc = _accessible(self)
            acc.role = wx.ROLE_SYSTEM_ALERT
            acc.name = lambda: self._message
            if (self._close_button is not None
                    and self._close_button.GetToolTipText()):
                set_accessible_name(self._close_button,
                                    self._close_button.GetToolTipText())
        self.Bind(wx.EVT_SET_FOCUS, self._on_set_focus)
        # On Cocoa too, wxWidgets 3.4 now calls Dismiss from the close
        # button. Moving focus in both handlers would skip a control.
        if not _NATIVE_INFOBAR and not (wx.Platform == '__WXMAC__' and wx.VERSION >= (4, 4)):
            self.Bind(wx.EVT_BUTTON, self._on_button)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)

    def _on_set_focus(self, evt):
        """Pass the focus that Tab gives the bar on to its close button."""
        evt.Skip()
        close = self._close_button
        if close is not None and close.IsShownOnScreen():
            close.SetFocus()

    def _move_focus_out(self):
        """Move the focus to the next control if it is in the bar.

        Hiding the focused close button would leave the focus nowhere,
        and a screen reader would say nothing.
        """
        focus = wx.Window.FindFocus()
        if focus is not None and (focus is self or self.IsDescendant(focus)):
            self.Navigate(wx.NavigationKeyEvent.IsForward)

    def _on_button(self, evt):
        self._move_focus_out()
        evt.Skip()

    def Dismiss(self):  # noqa: N802 - wx API
        """Hide the bar, moving the focus out of it first."""
        self._move_focus_out()
        super().Dismiss()

    def show_notice(self, message, flags=wx.ICON_INFORMATION):
        """Show ``message`` and announce it to screen readers."""
        # One user action can raise the same notice several times (e.g.
        # checking a cleaner with several protected options); speak it
        # once.
        now = time.monotonic()
        repeated = (message == self._message and self.IsShown()
                    and now - self._shown_at < _REPEAT_SECONDS)
        self._message = message
        self._shown_at = now
        # Calling ShowMessage again would also repeat the native alert.
        if not (_NATIVE_INFOBAR and repeated):
            self.ShowMessage(message, flags)
        if self._timer is None:
            self._timer = wx.CallLater(NOTICE_TIMEOUT_MS, self._dismiss)
        else:
            self._timer.Restart(NOTICE_TIMEOUT_MS)
        if _HAVE_MSAA and not _NATIVE_INFOBAR and not repeated:
            wx.Accessible.NotifyEvent(
                wx.ACC_EVENT_SYSTEM_ALERT, self, wx.OBJID_CLIENT, wx.ACC_SELF)

    def get_message(self):
        """Return the last message shown."""
        return self._message

    def _dismiss(self):
        self._timer = None
        if self:
            self.Dismiss()

    def _on_destroy(self, evt):
        if evt.GetEventObject() is self and self._timer is not None:
            self._timer.Stop()
            self._timer = None
        evt.Skip()
