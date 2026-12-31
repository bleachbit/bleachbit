# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Main window for the experimental wxPython GUI.
"""

import logging
import os
import stat
import sys
import threading

import wx
import wx.dataview as dv

from bleachbit import APP_NAME, Cleaner, FileUtilities
from bleachbit.Cleaner import backends
from bleachbit.Constant import REQUIRES_EXPERT_MODE
from bleachbit.General import run_external_nowait, sanitize_surrogates
from bleachbit.Language import get_text as _
from bleachbit.Log import GtkLoggerHandler
from bleachbit.Options import options
from bleachbit.SystemInformation import get_outdated_build_notice, get_version
from bleachbit.Wipe import detect_orphaned_wipe_files

from bleachbit.GUIwx.Accessibility import NoticeBar, set_accessible_name, set_tooltip
from bleachbit.GUIwx.Dialogs import (SettingsReadErrorDialog,
                                     add_delete_buttons,
                                     delete_confirmation_dialog,
                                     gtk_mnemonic_to_wx as _gtk_mnemonic_to_wx)
from bleachbit.GUIwx.LoaderThread import LoaderThread
from bleachbit.GUIwx.Overview import Overview
from bleachbit.GUIwx.PreferencesDialog import PreferencesDialog
from bleachbit.GUIwx.Results import FileSearch, display_path, filter_rows
from bleachbit.GUIwx.WorkerThread import WorkerThread

logger = logging.getLogger(__name__)

# Match known option IDs, never words in translated labels. In particular,
# "log" also matches "Chat logs", sometimes even with the ID "logs".
_QUICK_OPTION_IDS = frozenset((
    'cache', 'ide_cache', 'vacuum', 'tmp', 'temp', 'temporary_files',
))

# Bound the amount of error text rendered by the native text control.
# File details live in a separate, uncapped virtual list.
_LOG_DISPLAY_LINE_CAP = 5000

# Avoid a thread for searches that usually take only a few milliseconds.
_BACKGROUND_SEARCH_ROWS = 25000


# Long paths often share the entire visible prefix. Keep the name in view.
COL_NAME, COL_FOLDER, COL_SIZE, COL_ACTION, COL_CLEANER, COL_OPTION = range(6)
_ROW_FIELDS = ('filename', 'folder', 'size_human', 'action',
               'cleaner_name', 'option_name')
OVERVIEW, FILES, LOG = range(3)


class _VirtualResultsList(wx.ListCtrl):
    """Ask for a cell only when wx needs to paint or read it."""

    def __init__(self, parent, rows_getter, fields=_ROW_FIELDS, *, single=False):
        style = wx.LC_REPORT | wx.LC_VIRTUAL | wx.BORDER_SUNKEN
        if single:
            style |= wx.LC_SINGLE_SEL
        super().__init__(parent, style=style)
        self._rows_getter = rows_getter
        self._fields = fields

    # ``OnGetItemText`` is called by wx for every cell it needs to
    # paint.  Keep it trivial.
    def OnGetItemText(self, item, column):  # noqa: N802 - wx naming
        rows = self._rows_getter()
        if not 0 <= item < len(rows):
            return ''
        row = rows[item]
        field = self._fields[column]
        if field in ('filename', 'folder'):
            return display_path(getattr(row, field))
        if field in ('cleaner_name', 'option_name'):
            return getattr(row.source, field)
        return getattr(row, field)


class _ShredDialog(wx.Dialog):
    """Review the complete preview, independent of the Results filter."""

    def __init__(self, parent, rows, count):
        super().__init__(parent, title=_("Delete confirmation"),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        layout = wx.BoxSizer(wx.VERTICAL)
        question = wx.StaticText(
            self, label=_("Permanently delete these files? Folder contents "
                          "may change after the preview."))
        question.Wrap(self.FromDIP(540))
        layout.Add(question, 0, wx.ALL, 12)
        summary = _("Items marked for deletion: %d") % count
        layout.Add(wx.StaticText(self, label=summary),
                   0, wx.LEFT | wx.RIGHT, 12)
        self._rows = rows
        self.paths = _VirtualResultsList(
            self, lambda: rows, fields=('filename', 'folder', 'action'), single=True)
        set_accessible_name(self.paths, summary)
        self.paths.InsertColumn(0, _('Name'), width=self.FromDIP(185))
        self.paths.InsertColumn(1, _('Folder'), width=self.FromDIP(255))
        self.paths.InsertColumn(2, _('Action'), width=self.FromDIP(100))
        # Leave room for the full path and both buttons on short displays.
        small = parent.GetClientSize().height < self.FromDIP(540)
        self.paths.SetMinSize(self.FromDIP((560, 130 if small else 180)))
        self.paths.SetItemCount(len(rows))
        layout.Add(self.paths, 1, wx.EXPAND | wx.ALL, 12)
        # A long target can be ellipsized in the virtual list. Let users
        # read and copy the whole path without resizing a column.
        hint = _('Selecting a row shows its full path. '
                 'It does not change what will be deleted.')
        note = wx.StaticText(self, label=hint)
        note.Wrap(self.FromDIP(540))
        layout.Add(note, 0, wx.LEFT | wx.RIGHT, 12)
        self.selected_path = wx.TextCtrl(
            self, size=(-1, self.FromDIP(60)),
            style=wx.TE_READONLY | wx.TE_MULTILINE | wx.TE_CHARWRAP)
        set_accessible_name(self.selected_path, _('Selected path'))
        layout.Add(self.selected_path, 0, wx.EXPAND | wx.ALL, 12)
        self.paths.Bind(wx.EVT_LIST_ITEM_SELECTED, self._show_path)
        if rows:
            self.paths.Select(0)
            self.selected_path.ChangeValue(display_path(rows[0].path))
        # A recovery preview is mandatory even when confirmations are off.
        confirm = (options.get('expert_mode')
                   and options.get('delete_confirmation'))
        self.confirm = add_delete_buttons(
            self, layout, True if confirm else None)
        self.SetSizerAndFit(layout)

    def _show_path(self, event):
        self.selected_path.ChangeValue(
            display_path(self._rows[event.GetIndex()].path))
        event.Skip()


def _copy_text(text):
    """Return whether the clipboard accepted the text."""
    if not wx.TheClipboard.Open():
        return False
    try:
        return wx.TheClipboard.SetData(wx.TextDataObject(text))
    finally:
        wx.TheClipboard.Close()


class _SystemInformationDialog(wx.Dialog):
    """Review the report before copying exactly what is shown."""

    def __init__(self, parent, text, anonymize_func):
        super().__init__(
            parent,
            # TRANSLATORS: Title of the system information dialog.
            title=_('System information'),
            size=(640, 480),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self._original_text = text
        self._masked_text = anonymize_func(text)

        sizer = wx.BoxSizer(wx.VERTICAL)
        self._hide_names = wx.CheckBox(
            self, label=_('Hide username and home folder'))
        self._hide_names.SetValue(True)
        self._hide_names.Bind(wx.EVT_CHECKBOX, self._on_hide_names)
        sizer.Add(self._hide_names, 0, wx.ALL, 8)
        self._text_ctrl = wx.TextCtrl(
            self, value=self._masked_text,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_CHARWRAP)
        set_accessible_name(self._text_ctrl, _('System information'))
        size = max(10, self._text_ctrl.GetFont().GetPointSize())
        font = wx.Font(wx.FontInfo(size).Family(wx.FONTFAMILY_TELETYPE))
        self._text_ctrl.SetFont(font)
        sizer.Add(self._text_ctrl, 1, wx.EXPAND | wx.ALL, 6)

        btns = wx.BoxSizer(wx.HORIZONTAL)
        self._copy_status = wx.StaticText(
            self, label=_('Review filenames before sharing.'),
            style=wx.ST_ELLIPSIZE_END)
        self._btn_copy = wx.Button(self, label=_('Copy'))
        self._btn_copy.Bind(wx.EVT_BUTTON, self._on_copy)
        btn_close = wx.Button(self, wx.ID_CLOSE, _('Close'))
        btn_close.Bind(wx.EVT_BUTTON, lambda _e: self.EndModal(wx.ID_CLOSE))
        self.SetEscapeId(wx.ID_CLOSE)
        btns.Add(self._copy_status, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        btns.Add(self._btn_copy, 0, wx.RIGHT, 6)
        btns.Add(btn_close, 0)
        sizer.Add(btns, 0, wx.EXPAND | wx.ALL, 6)

        self.SetSizer(sizer)

    def _on_hide_names(self, _evt):
        text = self._masked_text if self._hide_names.GetValue() else self._original_text
        self._text_ctrl.ChangeValue(text)
        self._text_ctrl.SetInsertionPoint(0)
        self._copy_status.SetLabel(_('Review filenames before sharing.'))

    def _on_copy(self, _evt):
        if _copy_text(self._text_ctrl.GetValue()):
            message = _('Copied system information to the clipboard.')
        else:
            message = _('Could not copy to the clipboard. Try again.')
        self._copy_status.SetLabel(message)
        self.Layout()


class _CleanerNode:
    """Stable identity object for a cleaner row in the tree."""
    __slots__ = ('cleaner_id', 'name', 'display')

    def __init__(self, cleaner_id, name):
        self.cleaner_id = cleaner_id
        self.name = name
        # ``display`` is what the model returns for the text column.
        # ``update_item_size`` mutates this to append a size suffix.
        self.display = name


class _OptionNode:
    """Stable identity object for an option row in the tree."""
    __slots__ = ('cleaner_id', 'option_id', 'label', 'display')

    def __init__(self, cleaner_id, option_id, label):
        self.cleaner_id = cleaner_id
        self.option_id = option_id
        self.label = label
        self.display = label


class _CleanerTreeModel(dv.PyDataViewModel):
    """``wx.dataview`` model exposing cleaners and options.

    Two columns:

    * Column 0 — boolean toggle (the per-row checkbox).  Activated by
      mouse click or by the space bar when the row is selected.  This
      maps directly to UIA's *Toggle* pattern on Windows, so screen
      readers (NVDA, JAWS, Narrator) announce the check state — the
      central reason for this rewrite.
    * Column 1 — text label (cleaner name or option label, possibly
      with a size suffix appended after a preview run).

    Check state lives in :class:`Options` (the same ``[tree]`` section
    used by the GTK UI), not in this model: ``GetValue`` reads it,
    ``SetValue`` writes it.  Cascading parent <-> children semantics
    are implemented in ``SetValue``.
    """

    def __init__(self):
        super().__init__()
        # Lifetime of the Python objects we hand to the view via
        # ``ObjectToItem`` is managed by us; ``UseWeakRefs(False)``
        # tells the C++ side it can keep them.
        self.UseWeakRefs(False)
        self._cleaners = []  # type: list[_CleanerNode]
        self._cleaner_by_id = {}
        self._options = {}   # cleaner_id -> [_OptionNode]
        self._filter = ''
        # Optional ``callable(cleaner_id, option_id) -> bool`` asked
        # before an option is checked from the tree.  Returning False
        # leaves the option unchecked (see ``MainFrame._allow_enable``,
        # which implements the GTK expert mode and warning flow).
        self.confirm_enable = None
        self.on_change = None

    # -- data setup ---------------------------------------------------
    def set_data(self, entries):
        """Replace all data.  ``entries`` is the list produced by
        :meth:`MainFrame._populate_tree`.
        """
        self._cleaners = []
        self._cleaner_by_id = {}
        self._options = {}
        for cleaner_id, name, opts in entries:
            cn = _CleanerNode(cleaner_id, name)
            self._cleaners.append(cn)
            self._cleaner_by_id[cleaner_id] = cn
            self._options[cleaner_id] = [
                _OptionNode(cleaner_id, oid, lbl) for oid, lbl in opts]
        self.Cleared()

    def set_filter(self, text):
        self._filter = text or ''
        self.Cleared()

    # -- filter helpers ----------------------------------------------
    def _cleaner_matches(self, cn):
        if not self._filter:
            return True
        if self._filter in cn.name.lower():
            return True
        return any(self._filter in o.label.lower()
                   for o in self._options.get(cn.cleaner_id, ()))

    def visible_cleaners(self):
        if not self._filter:
            return self._cleaners
        return [c for c in self._cleaners if self._cleaner_matches(c)]

    def visible_options(self, cleaner_id):
        opts = self._options.get(cleaner_id, [])
        if not self._filter:
            return opts
        cn = self._cleaner_by_id.get(cleaner_id)
        if cn and self._filter in cn.name.lower():
            return opts
        return [o for o in opts if self._filter in o.label.lower()]

    def all_options(self, cleaner_id):
        return self._options.get(cleaner_id, [])

    def cleaner_node(self, cleaner_id):
        return self._cleaner_by_id.get(cleaner_id)

    def option_node(self, cleaner_id, option_id):
        for o in self._options.get(cleaner_id, ()):
            if o.option_id == option_id:
                return o
        return None

    def cleaner_nodes(self):
        return list(self._cleaners)

    def _selection_counts(self, cleaner_id):
        opts = self.visible_options(cleaner_id)
        count = sum(1 for o in opts if options.get_tree(
            cleaner_id, o.option_id))
        return count, len(opts)

    def is_cleaner_partial(self, cleaner_id):
        count, total = self._selection_counts(cleaner_id)
        return 0 < count < total

    def is_cleaner_any_checked(self, cleaner_id):
        return any(options.get_tree(cleaner_id, o.option_id)
                   for o in self.visible_options(cleaner_id))

    # -- DataViewModel interface -------------------------------------
    def IsContainer(self, item):  # noqa: N802 - wx API
        if not item:
            return True  # invisible root
        obj = self.ItemToObject(item)
        return isinstance(obj, _CleanerNode)

    def HasContainerColumns(self, item):  # noqa: N802
        # ``item`` is part of the wx interface; we always say yes so
        # cleaner rows render text + toggle just like option rows.
        del item
        return True

    def GetParent(self, item):  # noqa: N802
        if not item:
            return dv.NullDataViewItem
        obj = self.ItemToObject(item)
        if isinstance(obj, _CleanerNode):
            return dv.NullDataViewItem
        cn = self._cleaner_by_id.get(obj.cleaner_id)
        if cn is None:
            return dv.NullDataViewItem
        return self.ObjectToItem(cn)

    def GetChildren(self, parent, children):  # noqa: N802
        if not parent:
            kids = self.visible_cleaners()
        else:
            obj = self.ItemToObject(parent)
            if isinstance(obj, _CleanerNode):
                kids = self.visible_options(obj.cleaner_id)
            else:
                return 0
        for k in kids:
            children.append(self.ObjectToItem(k))
        return len(kids)

    def GetColumnCount(self):  # noqa: N802
        return 2

    def GetColumnType(self, col):  # noqa: N802
        return 'bool' if col == 0 else 'string'

    def GetValue(self, item, col):  # noqa: N802
        obj = self.ItemToObject(item)
        if col == 0:
            if isinstance(obj, _OptionNode):
                return options.get_tree(obj.cleaner_id, obj.option_id)
            return self.is_cleaner_any_checked(obj.cleaner_id)
        # Keep the native toggle. Bold alone cannot convey partial
        # selection to someone reading the row with a screen reader.
        if isinstance(obj, _CleanerNode):
            count, total = self._selection_counts(obj.cleaner_id)
            if 0 < count < total:
                return obj.display + '  ·  ' + _(
                    '%(count)d of %(total)d selected') % {
                        'count': count, 'total': total}
        return obj.display

    def _allow_enable(self, node, *, group=False):
        if self.confirm_enable is None:
            return True
        return self.confirm_enable(node.cleaner_id, node.option_id, group=group)

    def SetValue(self, value, item, col):  # noqa: N802
        if col != 0:
            return False
        obj = self.ItemToObject(item)
        new = bool(value)
        if isinstance(obj, _OptionNode):
            if new and not self._allow_enable(obj):
                return False
            options.set_tree(obj.cleaner_id, obj.option_id, new)
            cn = self._cleaner_by_id.get(obj.cleaner_id)
            if cn is not None:
                # Recompute parent's check + bold attribute.
                self.ItemChanged(self.ObjectToItem(cn))
        else:
            # A search such as Cache must not also check hidden Cookies.
            for o in self.visible_options(obj.cleaner_id):
                if options.get_tree(o.cleaner_id, o.option_id) == new:
                    continue
                # Options blocked by expert mode, or waiting for the
                # user to confirm a warning, stay unchecked, as in GTK.
                if new and not self._allow_enable(o, group=True):
                    continue
                options.set_tree(o.cleaner_id, o.option_id, new)
                self.ValueChanged(self.ObjectToItem(o), 0)
            self.ItemChanged(item)
        if self.on_change:
            uncheck = not new and isinstance(obj, _CleanerNode)
            self.on_change(obj.cleaner_id if uncheck else None)
        return True

    def set_option_checked(self, cleaner_id, option_id, checked):
        """Persist an option's check state and repaint its rows."""
        options.set_tree(cleaner_id, option_id, checked)
        node = self.option_node(cleaner_id, option_id)
        if node is not None:
            self.ValueChanged(self.ObjectToItem(node), 0)
        cn = self._cleaner_by_id.get(cleaner_id)
        if cn is not None:
            self.ItemChanged(self.ObjectToItem(cn))
        if self.on_change:
            self.on_change()

    def GetAttr(self, item, col, attr):  # noqa: N802
        obj = self.ItemToObject(item)
        if (isinstance(obj, _CleanerNode) and col == 1
                and self.is_cleaner_partial(obj.cleaner_id)):
            attr.SetBold(True)
            return True
        return False

    # -- label updates (size suffix) ---------------------------------
    def clear_sizes(self):
        """Drop old estimates without collapsing the tree or moving focus."""
        for cleaner in self._cleaners:
            if cleaner.display != cleaner.name:
                cleaner.display = cleaner.name
                self.ItemChanged(self.ObjectToItem(cleaner))
            for node in self.all_options(cleaner.cleaner_id):
                if node.display != node.label:
                    node.display = node.label
                    self.ItemChanged(self.ObjectToItem(node))

    def set_display(self, cleaner_id, option_id, display):
        if option_id is None or option_id == -1:
            cn = self._cleaner_by_id.get(cleaner_id)
            if cn is not None:
                cn.display = display
                self.ItemChanged(self.ObjectToItem(cn))
            return
        o = self.option_node(cleaner_id, option_id)
        if o is not None:
            o.display = display
            self.ItemChanged(self.ObjectToItem(o))


class MainFrame(wx.Frame):
    """Top-level window for the wx alpha."""

    def __init__(self, shred_paths=None, auto_exit=False):
        self._version = f'{get_version()} (wx alpha)'
        title = f'{APP_NAME} {self._version}'
        super().__init__(None, title=title, size=(900, 650))
        self.SetMinSize((640, 480))

        self._worker_thread = None
        self._loader_thread = None
        self._cleaner_load_status = _('Loading native cleaners\u2026')
        self._preferences_dialog = None
        # Optional paths to shred on startup (e.g. from ``--gui-wx``).
        self._pending_shred_paths = shred_paths
        self._wipe_paths = []
        # When set (e.g. ``--gui-wx --exit``), close the window after the
        # startup shred completes or is cancelled.  Mirrors the GTK
        # ``auto_exit`` behavior in :class:`bleachbit.GuiApplication`.
        self._auto_exit = auto_exit
        # Share the completed run with the virtual list. A filter
        # creates a projection of row references only when needed.
        self._rows = []
        self._visible = self._rows
        # All log entries as (msg, tag).  The log TextCtrl is a filtered
        # projection of this, capped at ``_LOG_DISPLAY_LINE_CAP`` lines.
        self._log_entries = []
        self._log_dirty = False
        # Number of lines currently rendered in ``self.log``; when it
        # reaches the cap we stop writing to the widget to avoid the
        # O(N) GTK relayout that freezes the UI on huge previews.
        self._log_display_count = 0
        self._log_truncated = False
        # Filter state.
        self._filter_text = ''
        self._log_query = ''
        self._errors_only = False
        self._files_pending = False
        self._file_search = None
        self._selection = {}
        self._checked_names = ''
        self._checked_pages = set()
        self._pending_selection_status = None
        self._consequences = ''
        self._focused = None
        self._outcome = None
        self._run_scope = {}
        self._run_is_selection = False
        self._partial = False
        self._stale = ''
        self._current_really_delete = False
        # Current tree filter query (case-insensitive substring match).
        self._tree_filter_text = ''
        self._expanded_before_search = set()
        # Warning options waiting for the user to confirm them, as
        # (cleaner_id, option_id, warning) tuples; see _allow_enable.
        self._pending_warnings = []
        self._confirming_warnings = False
        self._review_notice = None
        self._protection_notice = None
        # Startup notices about expert mode are logged after the first
        # load only, like the GTK startup messages.
        self._startup_notices_done = False

        self._build_ui()
        self._build_menu()
        self._build_accelerators()
        self._refresh_overview()
        # Sets _normal_rect, the last position and size while not
        # maximized, which is saved on close even if the window is
        # maximized by then.
        self._restore_geometry()
        self.Bind(wx.EVT_SIZE, self._track_normal_rect)
        self.Bind(wx.EVT_MOVE, self._track_normal_rect)
        self.Bind(wx.EVT_MAXIMIZE, self._on_maximize)

        # Route ``bleachbit`` logger records (e.g. Worker's per-file
        # "Access denied: ..." errors) to the Log tab.  Despite its
        # name, ``GtkLoggerHandler`` is not GTK-specific: it just calls
        # the supplied callback.  The callback is marshalled to the wx
        # main thread because Worker runs on a background thread.
        self._log_handler = GtkLoggerHandler(self._log_from_any_thread)
        logging.getLogger('bleachbit').addHandler(self._log_handler)

        # wx does not run the online update check, so use the offline notice.
        notice = get_outdated_build_notice()
        if notice:
            self.append_text(notice + '\n')

        self.Bind(wx.EVT_CLOSE, self._on_close)

        # Kick off cleaner registration after the window is shown.
        wx.CallAfter(self._load_cleaners)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        panel = wx.Panel(self)
        outer = wx.BoxSizer(wx.VERTICAL)

        # Non-blocking notices, like the GTK info bar; screen readers
        # announce them without moving the focus.
        self.infobar = NoticeBar(panel)
        outer.Add(self.infobar, 0, wx.EXPAND)

        # One checklist with a summary, files, and log alongside it.
        # Start at the frame width so gravity only applies to real resizes.
        splitter = wx.SplitterWindow(panel, size=self.GetClientSize(),
                                     style=wx.SP_LIVE_UPDATE)
        splitter.SetMinimumPaneSize(self.FromDIP(215))
        splitter.SetSashGravity(0.45)
        self._splitter = splitter

        tree_panel = wx.Panel(splitter)
        self._tree_panel = tree_panel
        tree_sizer = wx.BoxSizer(wx.VERTICAL)
        self.tree_search = wx.SearchCtrl(
            tree_panel, style=wx.TE_PROCESS_ENTER)
        # Accessible name for screen readers (no visible label).
        set_accessible_name(self.tree_search, _('Search cleaners and options'))
        self.tree_search.SetDescriptiveText(_('Search options\u2026'))
        self.tree_search.ShowCancelButton(True)
        self.tree_search.Bind(wx.EVT_TEXT, self._on_tree_filter_changed)
        self.tree_search.Bind(
            wx.EVT_SEARCHCTRL_CANCEL_BTN,
            lambda _e: self.tree_search.SetValue(''))
        search_row = wx.BoxSizer(wx.HORIZONTAL)
        search_row.Add(self.tree_search, 1, wx.ALIGN_CENTER_VERTICAL)
        self.chk_expand = wx.CheckBox(tree_panel, label=_('Expand all'))
        self.chk_expand.Bind(wx.EVT_CHECKBOX, self._on_toggle_expand)
        search_row.Add(self.chk_expand, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT,
                       self.FromDIP(8))
        tree_sizer.Add(search_row, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(6))
        self.no_matches = wx.StaticText(
            tree_panel, label=_('No matching options.'))
        self.no_matches.Hide()
        tree_sizer.Add(self.no_matches, 0, wx.BOTTOM, self.FromDIP(6))
        # ``wx.dataview.DataViewCtrl`` driven by a custom
        # :class:`_CleanerTreeModel`.  Unlike ``CustomTreeCtrl`` (which
        # is owner-drawn and invisible to MSAA/UIA), DataViewCtrl maps
        # to a native UIA Grid on Windows and exposes the toggle
        # column via the *Toggle* pattern, so screen readers (NVDA,
        # JAWS, Narrator) announce the per-row check state.  This is
        # the central accessibility win for blind users.
        self.tree = dv.DataViewCtrl(
            tree_panel,
            style=dv.DV_SINGLE | dv.DV_NO_HEADER | dv.DV_ROW_LINES,
        )
        self.tree.SetName(_('Cleaners'))
        self._tree_model = _CleanerTreeModel()
        self._tree_model.confirm_enable = self._allow_enable
        self._tree_model.on_change = self._selection_changed
        self.tree.AssociateModel(self._tree_model)
        # ``AssociateModel`` does not take ownership in PyDataViewModel;
        # ``DecRef`` balances the implicit ``IncRef`` so the model is
        # garbage-collected with the frame.
        self._tree_model.DecRef()
        # Toggle column: activatable so a click or space bar toggles
        # the bool, which the model persists via ``Options.set_tree``.
        toggle = dv.DataViewToggleRenderer(
            mode=dv.DATAVIEW_CELL_ACTIVATABLE)
        col_toggle = dv.DataViewColumn(
            _('On'), toggle, 0, width=44,
            align=wx.ALIGN_CENTER)
        self.tree.AppendColumn(col_toggle)
        text = dv.DataViewTextRenderer()
        col_text = dv.DataViewColumn(
            _('Cleaner'), text, 1, width=260,
            align=wx.ALIGN_LEFT,
            flags=dv.DATAVIEW_COL_RESIZABLE)
        self.tree.AppendColumn(col_text)
        # By default ``DataViewCtrl`` draws the tree expander button on
        # the first column, which would overlap the checkbox and eat
        # its clicks.  Move the expander to the text column so column 0
        # is dedicated to the toggle.
        self.tree.SetExpanderColumn(col_text)
        self.tree.Bind(
            dv.EVT_DATAVIEW_SELECTION_CHANGED, self._on_tree_selection)
        self.tree.Bind(dv.EVT_DATAVIEW_ITEM_COLLAPSED, self._on_tree_collapse)
        self.tree.Bind(
            dv.EVT_DATAVIEW_ITEM_CONTEXT_MENU,
            self._on_tree_context_menu)
        self.tree.Bind(wx.EVT_CONTEXT_MENU, self._on_tree_key_context_menu)
        # On Windows the generic DataViewCtrl switches to per-cell focus
        # because the toggle column is activatable, and then consumes
        # Tab to move between cells and rows, so keyboard users cannot
        # Tab out of the tree.  GTK and macOS use native controls that
        # already move focus with Tab.
        if wx.Platform == '__WXMSW__':
            self.tree.GetMainWindow().Bind(
                wx.EVT_CHAR_HOOK, self._on_tree_char_hook)
        elif wx.Platform == '__WXMAC__':
            # The native outline view highlights the row, but Space
            # does not activate its checkbox.
            self.tree.Bind(wx.EVT_CHAR_HOOK, self._on_tree_space)
        tree_sizer.Add(self.tree, 1, wx.EXPAND)
        tree_panel.SetSizer(tree_sizer)

        right = wx.Panel(splitter)
        self._right = right
        right_sizer = wx.BoxSizer(wx.VERTICAL)

        self.notebook = wx.Notebook(right)
        self.overview = Overview(self.notebook, self._find_options,
                                 self._show_files, self._show_errors,
                                 self._answer_warning, self._answer_wipe_offer,
                                 self._show_preferences)
        self.notebook.AddPage(self.overview, _('Overview'))

        # Results tab ---------------------------------------------------
        # Use a panel with TAB_TRAVERSAL around the virtual list so
        # keyboard users can leave the list with Tab on Windows.
        results_page = wx.Panel(self.notebook)
        self.filter_entry = self._search_box(
            results_page, _('Search files, cleaners, or actions'),
            self._on_filter_changed)
        self.results = _VirtualResultsList(results_page, self.visible_rows)
        set_accessible_name(self.results, _('Files and actions'))
        self.results.InsertColumn(COL_NAME, _('Name'), width=self.FromDIP(175))
        self.results.InsertColumn(
            COL_FOLDER, _('Folder'), width=self.FromDIP(220))
        self.results.InsertColumn(
            COL_SIZE, _('Size'), format=wx.LIST_FORMAT_RIGHT, width=self.FromDIP(85))
        self.results.InsertColumn(COL_ACTION, _(
            'Action'), width=self.FromDIP(120))
        self.results.InsertColumn(COL_CLEANER, _(
            'Cleaner'), width=self.FromDIP(115))
        self.results.InsertColumn(COL_OPTION, _(
            'Option'), width=self.FromDIP(115))
        self.results.Bind(wx.EVT_SIZE, self._on_files_size)
        self.results.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_file_selection)
        self.results.Bind(wx.EVT_LIST_ITEM_DESELECTED, self._on_file_selection)
        # A virtual list can change a range (Shift+Down or Select All)
        # without sending individual selection events on macOS.
        self._selected_count = 0
        self.results.Bind(wx.EVT_UPDATE_UI, self._on_file_selection)
        self.results.Bind(
            wx.EVT_LIST_ITEM_RIGHT_CLICK, self._on_result_context_menu)
        self.results.Bind(
            wx.EVT_CONTEXT_MENU, self._on_result_key_context_menu)
        self.results.Bind(wx.EVT_LIST_COL_CLICK, self._on_result_col_click)
        results_sizer = wx.BoxSizer(wx.VERTICAL)
        gap = self.FromDIP(8)
        results_sizer.Add(self.filter_entry, 0, wx.EXPAND | wx.ALL, gap)
        self.file_count = wx.StaticText(
            results_page, label=_('Run a preview to see files.'))
        results_sizer.Add(self.file_count, 0, wx.LEFT |
                          wx.RIGHT | wx.BOTTOM, gap)
        results_sizer.Add(self.results, 1, wx.EXPAND)
        file_actions = wx.BoxSizer(wx.HORIZONTAL)
        self.path_hint = wx.StaticText(
            results_page, label=_('Select a file to see its full path'))
        file_actions.Add(self.path_hint, 1, wx.ALIGN_CENTER_VERTICAL | wx.ALL,
                         self.FromDIP(4))
        self.selected_path = wx.TextCtrl(
            results_page, size=(-1, self.FromDIP(52)),
            style=wx.TE_READONLY | wx.TE_MULTILINE | wx.TE_CHARWRAP)
        set_accessible_name(self.selected_path, _('Selected path'))
        self.selected_path.Hide()
        file_actions.SetMinSize((-1, self.FromDIP(60)))
        file_actions.Add(self.selected_path, 1, wx.ALIGN_CENTER_VERTICAL | wx.ALL,
                         self.FromDIP(4))
        self.btn_copy = wx.Button(results_page, label=_('Copy path'))
        self.btn_keep = wx.Button(results_page, label=_('Add to keep list'))
        self.btn_copy.Bind(wx.EVT_BUTTON, self._on_copy_selected)
        self.btn_keep.Bind(wx.EVT_BUTTON, self._on_keep_selected)
        for button in (self.btn_copy, self.btn_keep):
            button.Disable()
            file_actions.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.ALL,
                             self.FromDIP(4))
        results_sizer.Add(file_actions, 0, wx.EXPAND | wx.ALL, self.FromDIP(4))
        results_page.SetSizer(results_sizer)
        self.notebook.AddPage(results_page, _('Files'))

        log_page = wx.Panel(self.notebook)
        log_sizer = wx.BoxSizer(wx.VERTICAL)
        log_tools = wx.BoxSizer(wx.HORIZONTAL)
        self.log_filter = self._search_box(
            log_page, _('Search log'), self._on_log_filter_changed)
        log_tools.Add(self.log_filter, 1, wx.ALIGN_CENTER_VERTICAL)
        self.chk_errors_only = wx.CheckBox(log_page, label=_('Errors only'))
        self.chk_errors_only.Bind(wx.EVT_CHECKBOX, self._on_errors_only)
        log_tools.Add(self.chk_errors_only, 0,
                      wx.ALIGN_CENTER_VERTICAL | wx.LEFT, gap)
        log_sizer.Add(log_tools, 0, wx.EXPAND | wx.ALL, gap)
        self.log_hint = wx.StaticText(
            log_page, label=_('No log messages yet.'))
        log_sizer.Add(self.log_hint, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, gap)
        self.log = wx.TextCtrl(
            log_page, style=wx.TE_MULTILINE | wx.TE_READONLY
            | wx.TE_DONTWRAP | wx.HSCROLL)
        set_accessible_name(self.log, _('Log'))
        size = max(10, self.log.GetFont().GetPointSize())
        self.log.SetFont(
            wx.Font(wx.FontInfo(size).Family(wx.FONTFAMILY_TELETYPE)))
        log_sizer.Add(self.log, 1, wx.EXPAND)
        log_page.SetSizer(log_sizer)
        self.notebook.AddPage(log_page, _('Log'))
        self.notebook.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self._on_page_changed)
        right_sizer.Add(self.notebook, 1, wx.EXPAND | wx.LEFT, self.FromDIP(6))
        right.SetSizer(right_sizer)

        splitter.SplitVertically(tree_panel, right,
                                 round(self.GetClientSize().width * 0.45))
        outer.Add(splitter, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, gap)
        self._build_actions(panel, outer)
        panel.SetSizer(outer)
        self.CreateStatusBar(2)
        self.SetStatusWidths([-3, -2])
        self.SetStatusText(_('Ready.'))

    @staticmethod
    def _search_box(parent, label, on_change):
        search = wx.SearchCtrl(parent, style=wx.TE_PROCESS_ENTER)
        set_accessible_name(search, label)
        search.SetDescriptiveText(label)
        search.ShowCancelButton(True)
        search.Bind(wx.EVT_TEXT, on_change)
        search.Bind(wx.EVT_SEARCHCTRL_CANCEL_BTN,
                    lambda _e: search.SetValue(''))
        return search

    def _build_actions(self, panel, outer):
        self._actions = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_quick = wx.Button(panel, label=_('Quick select'))
        self.btn_quick.Disable()
        set_tooltip(self.btn_quick, _(
            'Replace visible checks with caches, temporary files, and '
            'database vacuuming. Hidden checks stay unchanged.'))
        self.btn_deselect_all = wx.Button(panel, label=_('Deselect All'))
        self.btn_back = wx.Button(panel, label=_('Back to overview'))
        self.btn_back.Bind(wx.EVT_BUTTON, self._focus_overview)
        self.btn_back.Hide()
        self.btn_preview = wx.Button(panel, label=_('Preview'))
        self.btn_preview.SetDefault()
        self.btn_preview.SetToolTip(
            _('Preview files in the selected operations '
              '(without deleting any files)') + ' (F5)')
        self.btn_clean = wx.Button(panel, label=_('Clean'))
        clean_key = 'Command+Return' if wx.Platform == '__WXMAC__' else 'Ctrl+Enter'
        self.btn_clean.SetToolTip(
            _('Clean files in the selected operations') + f' ({clean_key})')
        self.btn_abort = wx.Button(panel, label=_('Abort'))
        self.btn_abort.SetToolTip(
            _('Abort the preview or cleaning process') + ' (Esc)')
        self.btn_preview.Bind(wx.EVT_BUTTON, self._on_preview)
        self.btn_clean.Bind(wx.EVT_BUTTON, self._on_clean)
        self.btn_abort.Bind(wx.EVT_BUTTON, self._on_abort)
        self.btn_quick.Bind(wx.EVT_BUTTON, self._on_quick_select)
        self.btn_deselect_all.Bind(wx.EVT_BUTTON, self._on_deselect_all)
        self.gauge = wx.Gauge(panel, range=100, size=(self.FromDIP(120), -1))
        self.gauge.SetName(_('Progress'))
        self.status = wx.StaticText(panel, label='', style=wx.ST_ELLIPSIZE_END)
        self.status.SetName(_('Status'))
        gap = self.FromDIP(8)
        for button in (self.btn_quick, self.btn_deselect_all, self.btn_back):
            self._actions.Add(
                button, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, gap)
        self._actions.Add(
            self.gauge, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, gap)
        self._actions.Add(self.status, 1, wx.ALIGN_CENTER_VERTICAL)
        self._action_gap = self._actions.AddStretchSpacer()
        for button in (self.btn_preview, self.btn_clean, self.btn_abort):
            self._actions.Add(
                button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, gap)
        outer.Add(self._actions, 0, wx.ALL | wx.EXPAND, gap)
        self._set_busy(False)

    def _set_busy(self, busy):
        # A running worker uses a snapshot. Unchecking an option here
        # would not stop that worker from deleting its files.
        self._tree_panel.Enable(not busy)
        for control in (self.btn_abort, self.status, self.gauge):
            control.Show(busy)
        self.btn_preview.Show(not busy)
        self.btn_clean.Show(not busy)
        self._show_selection_actions(busy, self.notebook.GetSelection())
        self._action_gap.Show(not busy)
        self.btn_abort.Enable(busy)
        self._enable_run_buttons(busy)
        self.btn_abort.GetParent().Layout()

    def _enable_run_buttons(self, busy):
        enabled = (not busy and self._loader_thread is None
                   and bool(self._selection))
        self.btn_preview.Enable(enabled)
        # Checks saved in expert mode can still be previewed after the
        # user turns it off. Clean must have something it can act on.
        self.btn_clean.Enable(enabled and self._can_clean(self._selection))

    def _can_clean(self, operations):
        allowed, _skipped = self._split_for_expert_mode(operations)
        if allowed == {'system': ['custom']}:
            return bool(options.get_custom_paths())
        return bool(allowed)

    def _show_selection_actions(self, busy, page):
        self.btn_quick.Show(not busy and page != FILES)
        self.btn_deselect_all.Show(not busy and page != FILES)
        self.btn_back.Show(not busy and page == FILES)
        self.btn_clean.SetLabel(
            _('Clean checked options') if page == FILES else _('Clean'))

    def _build_menu(self):
        mb = wx.MenuBar()
        file_menu = wx.Menu()
        item_shred_files = file_menu.Append(
            wx.ID_ANY,
            _gtk_mnemonic_to_wx(_('_Shred Files')) +
            '\u2026\tCtrl+Shift+F',
            _('Permanently delete specific files.'))
        self.Bind(wx.EVT_MENU, self._on_shred_files, item_shred_files)
        item_shred_folders = file_menu.Append(
            wx.ID_ANY,
            _gtk_mnemonic_to_wx(_('Sh_red Folders')) +
            '\u2026\tCtrl+Shift+D',
            _('Permanently delete specific folders.'))
        self.Bind(wx.EVT_MENU, self._on_shred_folders, item_shred_folders)
        file_menu.AppendSeparator()
        item_prefs = file_menu.Append(
            wx.ID_PREFERENCES, _('Preferences') + '\u2026\tCtrl+,')
        self.Bind(wx.EVT_MENU, self._on_preferences, item_prefs)
        file_menu.AppendSeparator()
        item_exit = file_menu.Append(
            wx.ID_EXIT, _('Exit') + '\tCtrl+Q')
        self.Bind(wx.EVT_MENU, lambda _e: self.Close(), item_exit)
        mb.Append(file_menu, _('File'))

        help_menu = wx.Menu()
        item_sysinfo = help_menu.Append(
            wx.ID_ANY,
            _gtk_mnemonic_to_wx(_('S_ystem Information')) + '\u2026',
            _('Show information useful for bug reports.'))
        self.Bind(wx.EVT_MENU, self._on_system_information, item_sysinfo)
        item_about = help_menu.Append(
            wx.ID_ABOUT,
            _gtk_mnemonic_to_wx(_('_About BleachBit')) + '\tF1')
        self.Bind(wx.EVT_MENU, self._on_about, item_about)
        mb.Append(help_menu, _gtk_mnemonic_to_wx(_('_Help')))

        self.SetMenuBar(mb)

    def _build_accelerators(self):
        """Bind global keyboard shortcuts for accessibility.

        These are deliberately added via ``wx.AcceleratorTable`` rather
        than baked into translatable button labels, so existing
        translations are not invalidated.  They give screen-reader and
        keyboard-only users a way to drive the main actions without
        tabbing through the toolbar.
        """
        id_preview = wx.NewIdRef()
        id_clean = wx.NewIdRef()
        id_abort = wx.NewIdRef()
        id_focus_filter = wx.NewIdRef()
        id_overview = wx.NewIdRef()
        id_focus_tree_search = wx.NewIdRef()

        def _safe(handler, btn):
            def _wrapped(_evt):
                if btn.IsEnabled():
                    handler(None)
            return _wrapped

        self.Bind(wx.EVT_MENU,
                  _safe(self._on_preview, self.btn_preview), id=id_preview)
        self.Bind(wx.EVT_MENU,
                  _safe(self._on_clean, self.btn_clean), id=id_clean)
        self.Bind(wx.EVT_MENU,
                  _safe(self._on_abort, self.btn_abort), id=id_abort)
        self.Bind(wx.EVT_MENU, self._focus_filter, id=id_focus_filter)
        self.Bind(wx.EVT_MENU, self._focus_overview, id=id_overview)
        self.Bind(wx.EVT_MENU,
                  self._focus_tree_search,
                  id=id_focus_tree_search)

        entries = [
            wx.AcceleratorEntry(wx.ACCEL_NORMAL, wx.WXK_F5, id_preview),
            wx.AcceleratorEntry(
                wx.ACCEL_CTRL, wx.WXK_RETURN, id_clean),
            wx.AcceleratorEntry(wx.ACCEL_NORMAL, wx.WXK_ESCAPE, id_abort),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('F'), id_focus_filter),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('I'), id_overview),
            wx.AcceleratorEntry(
                wx.ACCEL_CTRL, ord('L'), id_focus_tree_search),
        ]
        self.SetAcceleratorTable(wx.AcceleratorTable(entries))

    # ------------------------------------------------------------------
    # Cleaner registration (async)
    # ------------------------------------------------------------------
    def _is_closing(self):
        """Close detaches the log handler before wx destroys the frame.

        A CallAfter callback can still run between those two events.
        """
        return not self or self.IsBeingDeleted() or self._log_handler is None

    def _load_cleaners(self):
        if self._is_closing():
            return
        message = _('Loading native cleaners\u2026')
        self._set_cleaner_load_status(message)
        self.SetStatusText(message)
        self.gauge.Pulse()
        # Disable action buttons until registration finishes.
        self.btn_quick.Disable()
        self.btn_preview.Disable()
        self.btn_clean.Disable()
        self._loader_thread = LoaderThread(
            on_progress=self._on_loader_progress,
            on_done=self._on_loader_done,
            on_error=self._on_loader_error,
        )
        self._loader_thread.start()

    def _on_loader_progress(self, msg):
        if not self._is_closing():
            self.SetStatusText(msg)

    def _on_loader_done(self, hidden=None):
        if self._is_closing():
            return
        self._loader_thread = None
        self.gauge.SetValue(0)
        self._hidden_cleaners = set(hidden or ())
        self._populate_tree()
        n_visible = len(backends) - len(self._hidden_cleaners)
        if self._hidden_cleaners:
            self.SetStatusText(
                _('%(shown)d cleaners loaded '
                  '(%(hidden)d hidden as irrelevant).') % {
                    'shown': n_visible,
                    'hidden': len(self._hidden_cleaners)})
        else:
            self.SetStatusText(
                _('%d cleaners loaded.') % n_visible)
        if not self._startup_notices_done:
            self._startup_notices_done = True
            self._log_expert_mode_notices()
            if not self._auto_exit and not self._pending_shred_paths:
                self._check_orphaned_wipe_files()
        self._set_cleaner_load_status(None)
        self._start_pending_shred()

    def _check_orphaned_wipe_files(self):
        """Scan once off the UI thread because a drive may be asleep."""
        # Options.get_list() is not locked. Read it on the UI thread.
        drives = options.get_list('shred_drives')

        def scan():
            try:
                paths = detect_orphaned_wipe_files(drives)
            except Exception:  # pylint: disable=broad-except
                logger.exception('Error detecting orphaned wipe files')
                return
            if paths and wx.GetApp() is not None:
                wx.CallAfter(self._prompt_orphaned_wipe_files, paths)

        thread = threading.Thread(target=scan, name='BleachBitWipeScan',
                                  daemon=True)
        thread.start()
        return thread

    def _prompt_orphaned_wipe_files(self, paths):
        """Offer a preview without interrupting another operation or dialog."""
        if self._is_closing():
            return
        if self._worker_thread is not None or self._loader_thread is not None:
            return
        self._wipe_paths = paths
        self._refresh_overview()

    def _answer_wipe_offer(self, preview):
        """The offer in Overview never authorizes deletion."""
        if (not self._wipe_paths or self._worker_thread is not None
                or self._loader_thread is not None or self._pending_warnings):
            return
        paths, self._wipe_paths = self._wipe_paths, []
        self.tree.SetFocus()
        self._refresh_overview()
        if preview:
            # These targets were discovered automatically. Always require
            # a fresh preview and separate confirmation, even for experts.
            self.shred_paths(paths, force_preview=True)

    def _start_pending_shred(self):
        """Start a command-line shred deferred during registration."""
        pending_shred_paths = self._pending_shred_paths
        self._pending_shred_paths = None
        if pending_shred_paths:
            wx.CallAfter(self.shred_paths, pending_shred_paths)

    def _set_cleaner_load_status(self, message):
        """Tell Preferences whether the cleaner registry is ready."""
        self._cleaner_load_status = message
        if self._preferences_dialog is not None:
            self._preferences_dialog.set_cleaner_load_status(message)

    def _log_expert_mode_notices(self):
        """Log the GTK startup notices about expert mode.

        Mirrors the expert mode checks in
        ``GuiStartup.get_startup_messages``.
        """
        if options.get('expert_mode'):
            return
        if self._has_selected_warning_option():
            self.append_text(
                # TRANSLATORS: "Expert Mode" is the name of a feature/setting found in
                # Preferences. Keep it consistent with the translation of "Expert Mode"
                # in the preferences dialog. This message appears when cleaning options
                # with warnings are selected but expert mode is disabled.
                _('One or more selected cleaning options have warnings and '
                  'require Expert Mode to clean. Enable it in preferences.')
                + '\n')
        if not options.get('delete_confirmation'):
            self.append_text(
                # TRANSLATORS: "Expert Mode" is the name of a feature/setting found in
                # Preferences. Keep it consistent with the translation of "Expert Mode"
                # in the preferences dialog. This message appears when the user tries to
                # skip a delete confirmation without enabling Expert Mode.
                _('Delete confirmation is disabled but expert mode is not enabled. '
                  'Enable Expert Mode in preferences to skip delete confirmations.')
                + '\n')

    @staticmethod
    def _has_selected_warning_option():
        """Return whether any checked option has a warning."""
        for cleaner_id, cleaner in list(backends.items()):
            if cleaner_id == '_gui':
                continue
            for option_id, _option_name in cleaner.get_options():
                if (options.get_tree(cleaner_id, option_id)
                        and cleaner.get_warning(option_id)):
                    return True
        return False

    @staticmethod
    def _has_checked_option(cleaner_id):
        """Return whether any option of ``cleaner_id`` is checked."""
        cleaner = backends.get(cleaner_id)
        if cleaner is None:
            return False
        return any(options.get_tree(cleaner_id, option_id)
                   for option_id, _option_name in cleaner.get_options())

    def _on_loader_error(self, _exc):
        if self._is_closing():
            return
        self._loader_thread = None
        self.gauge.SetValue(0)
        message = _('Failed to load cleaners.  See log for details.')
        self._set_cleaner_load_status(message)
        if not self._auto_exit:
            self.SetStatusText(message)
            self.show_infobar(message, wx.ICON_ERROR)
        self._start_pending_shred()

    def _populate_tree(self):
        """Build cleaner metadata and hand it to the model.

        The model owns the per-row check state (read/written via
        :class:`Options`) and renders rows lazily via the DataViewCtrl,
        so we no longer need to walk live tree items here.

        A cleaner with a checked option is shown even if the loader
        hid it: the option may have been checked after the loader read
        it, and a hidden cleaner is not cleaned.
        """
        hidden = {
            cleaner_id
            for cleaner_id in getattr(self, '_hidden_cleaners', set())
            if not self._has_checked_option(cleaner_id)}
        self._hidden_cleaners = hidden
        entries = []
        for cleaner_id in sorted(backends):
            if cleaner_id == '_gui':
                continue
            if cleaner_id in hidden:
                continue
            cleaner = backends[cleaner_id]
            name = cleaner.get_name() or cleaner_id
            opts = []
            for option_id, option_name in cleaner.get_options():
                warning = cleaner.get_warning(option_id)
                label = option_name
                if warning:
                    label += '  ·  ' + _('Expert only')
                elif option_id == 'cookies':
                    label += '  ·  ' + _('May sign you out')
                opts.append((option_id, label))
            entries.append((cleaner_id, name, opts))
        self._focused = None
        self._pending_warnings.clear()
        self._tree_model.set_data(entries)
        self._refresh_tree_controls()
        self._selection_changed()

    # ------------------------------------------------------------------
    # Selection helpers
    # ------------------------------------------------------------------
    def _on_page_changed(self, evt):
        # Give long paths the whole window. Reuse the same native tree,
        # including its checked, expanded, focused, and filtered rows.
        if evt.GetSelection() == FILES and self._splitter.IsSplit():
            self._tree_fraction = (self._splitter.GetSashPosition()
                                   / max(1, self._splitter.GetClientSize().width))
            self._splitter.Unsplit(self._tree_panel)
        elif evt.GetSelection() != FILES and not self._splitter.IsSplit():
            self._tree_panel.Show()
            self._splitter.SplitVertically(
                self._tree_panel, self._right,
                round(self._tree_fraction * self._splitter.GetClientSize().width))
        self._show_selection_actions(
            self._worker_thread is not None, evt.GetSelection())
        self.btn_abort.GetParent().Layout()
        if evt.GetSelection() == FILES and self._files_pending:
            self._refresh_results()
        elif evt.GetSelection() == FILES:
            self._update_file_count()
        elif evt.GetSelection() == LOG and self._log_dirty:
            self._refresh_log()
        evt.Skip()

    def _show_files(self, _evt):
        """Open every record from this run, even after an earlier search."""
        if self._filter_text:
            self.filter_entry.ChangeValue('')
            self._filter_text = ''
            self._files_pending = True
        self.notebook.SetSelection(FILES)
        if self._files_pending:
            self._refresh_results()
        self.filter_entry.SetFocus()

    def _show_errors(self, _evt):
        self.log_filter.ChangeValue('')
        self._log_query = ''
        self.chk_errors_only.SetValue(True)
        self._on_errors_only(None)
        self.notebook.SetSelection(LOG)
        self.log.SetFocus()

    def _focus_tree_search(self, _evt):
        if self._worker_thread is not None:
            return
        if self.notebook.GetSelection() == FILES:
            self.notebook.SetSelection(OVERVIEW)
        self.tree_search.SetFocus()
        self.tree_search.SelectAll()

    def _focus_filter(self, _evt):
        search = {OVERVIEW: self.tree_search, FILES: self.filter_entry,
                  LOG: self.log_filter}[self.notebook.GetSelection()]
        if not search.IsEnabled():
            return
        search.SetFocus()
        search.SelectAll()

    def _focus_overview(self, _evt):
        if self.notebook.GetSelection() != OVERVIEW:
            self.notebook.SetSelection(OVERVIEW)
        self.overview.Scroll(0, 0)
        if self._pending_warnings:
            self.overview.decline.SetFocus()
        else:
            self.overview.SetFocusIgnoringChildren()

    def _find_options(self, option_id):
        """Search using an installed cleaner's translated option label."""
        if self._loader_thread is not None:
            self.show_infobar(_('Loading native cleaners\u2026'))
            return
        for node in self._tree_model.cleaner_nodes():
            cleaner = backends.get(node.cleaner_id)
            if cleaner and self._tree_model.option_node(node.cleaner_id, option_id):
                self.tree_search.SetValue(
                    self._option_name(node.cleaner_id, option_id))
                self.tree_search.SetFocus()
                self.tree_search.SelectAll()
                return
        self.show_infobar(_('No matching options.'))

    def _on_tree_selection(self, evt):
        item = evt.GetItem()
        self._focused = self._tree_model.ItemToObject(
            item) if item.IsOk() else None
        self._refresh_overview()
        evt.Skip()

    def _description(self):
        """Match by ID even when two options have the same translated label."""
        node = self._focused
        if node is None or self._loader_thread is not None:
            return '', ''
        cleaner = backends.get(node.cleaner_id)
        if cleaner is None:
            return '', ''
        if isinstance(node, _CleanerNode):
            return node.name, cleaner.get_description() or ''
        for (oid, name), (_label, description) in zip(
                cleaner.get_options(), cleaner.get_option_descriptions()):
            if oid == node.option_id:
                label = _('%(cleaner)s - %(option)s') % {
                    'cleaner': cleaner.get_name(), 'option': name}
                warning = cleaner.get_warning(oid)
                if warning and not options.get_tree(node.cleaner_id, oid):
                    description = '\n\n'.join(s for s in (description, warning)
                                              if s)
                return label, description or ''
        return '', ''

    @staticmethod
    def _operation_names(operations):
        """Name the same options in Overview and the deletion confirmation."""
        names = []
        for cid, ids in operations.items():
            cleaner = backends.get(cid)
            labels = dict(cleaner.get_options()) if cleaner else {}
            names.append(_('%(cleaner)s - %(option)s') % {
                'cleaner': (cleaner.get_name() or cid) if cleaner else cid,
                'option': ', '.join(labels.get(oid, oid) for oid in ids)})
        return names

    @staticmethod
    def _consequence_text(operations, *, include_names=True):
        """Group identical consequences, including options hidden by search."""
        groups = {}
        for cid, ids in operations.items():
            cleaner = backends.get(cid)
            if not cleaner:
                continue
            names = dict(cleaner.get_options())
            for oid in ids:
                warning = cleaner.get_warning(oid)
                if warning and not options.get('expert_mode'):
                    warning = _('Preview only. Clean skips this option '
                                'while expert mode is off.')
                if not warning and oid == 'cookies':
                    warning = _(
                        'Removing cookies may sign you out of websites.')
                if warning:
                    key = (names.get(oid, oid), warning)
                    groups.setdefault(key, []).append(
                        cleaner.get_name() or cid)
        if not include_names:
            return '\n'.join(message for _option, message in groups)
        return '\n\n'.join(
            _('%(cleaner)s - %(option)s') % {
                'cleaner': ', '.join(cleaners), 'option': option}
            + '\n' + message
            for (option, message), cleaners in groups.items())

    @staticmethod
    def _settings_page(cid, oid):
        """Return the preferences page relevant to a cleaner option."""
        if (cid, oid) == ('system', 'custom'):
            return 'custom'
        cleaner = backends.get(cid)
        if cleaner and cleaner.has_action_key(oid, 'cookie'):
            return 'cookies'
        return None

    @staticmethod
    def _custom_summary(paths):
        if not paths:
            return _('The custom list is empty. Add files or folders '
                     'in Preferences → Custom.')
        text = _('Custom paths: %d') % len(paths)
        if any(kind == 'folder' for kind, _path in paths):
            text += ' ' + _('Cleaning includes folder contents.')
        return text

    def _selection_changed(self, unchecked_cleaner=None):
        if unchecked_cleaner:
            self._pending_warnings = [
                entry for entry in self._pending_warnings
                if entry[0] != unchecked_cleaner]
        self._selection = self._collect_operations()
        self._enable_run_buttons(self._worker_thread is not None)
        if self._loader_thread is None:
            self._checked_names = '\n'.join(
                self._operation_names(self._selection))
            self._checked_pages = {
                self._settings_page(cid, oid)
                for cid, ids in self._selection.items() for oid in ids}
            self._consequences = self._consequence_text(self._selection)
            if 'custom' in self._checked_pages:
                custom = self._custom_summary(options.get_custom_paths())
                self._consequences = '\n\n'.join(
                    filter(None, (custom, self._consequences)))
        if self._run_is_selection and self._selection != self._run_scope:
            self._invalidate_preview(
                _('The selection changed. Preview again.'))
        self._refresh_overview()

    def _invalidate_preview(self, reason):
        if self._current_really_delete or not self._run_scope:
            return
        self._stale = reason
        self._tree_model.clear_sizes()
        self._update_file_count()

    def _selection_text(self, operations):
        count = sum(len(ids) for ids in operations.values())
        text = _('Selected options: %d') % count
        if count and self._tree_filter_text:
            hidden = 0
            for cid, selected in operations.items():
                shown = {
                    o.option_id for o in self._tree_model.visible_options(cid)}
                hidden += sum(oid not in shown for oid in selected)
            if hidden:
                text += '   ' + _('Hidden by search: %d') % hidden
        return text

    def _flush_selection_status(self):
        """Finish the search control's layout before updating the status bar."""
        text, self._pending_selection_status = self._pending_selection_status, None
        if not self._is_closing() and self._worker_thread is None:
            self.SetStatusText(text, 1)

    def _refresh_overview(self):
        if not hasattr(self, 'overview'):
            return
        if self._review_notice and not self._pending_warnings:
            if self.infobar.get_message() == self._review_notice:
                self.infobar.Dismiss()
            self._review_notice = None
        self.overview.show_wipe_offer(
            bool(self._wipe_paths) and not self._pending_warnings
            and self._worker_thread is None and self._loader_thread is None)
        pages = set()
        if (not self._pending_warnings and self._worker_thread is None
                and self._loader_thread is None):
            pages.update(self._checked_pages)
            if isinstance(self._focused, _OptionNode):
                pages.add(self._settings_page(
                    self._focused.cleaner_id, self._focused.option_id))
        for page, button in self.overview.settings.items():
            button.Show(page in pages)
        name, description = self._description()
        context = _('Cleaner')
        if isinstance(self._focused, _OptionNode):
            checked = self._focused.option_id in self._selection.get(
                self._focused.cleaner_id, ())
            context = _('Selected') if checked else _('Not selected')
        selection = self._selection_text(self._selection)
        # On wxGTK a synchronous status change can paint a search icon
        # before GTK allocates it. Coalesce rapid edits and use the latest
        # count, including when the query is cleared in the same event.
        if self._pending_selection_status is not None:
            self._pending_selection_status = selection
        elif self._worker_thread is None and selection != self.GetStatusBar().GetStatusText(1):
            if self._tree_filter_text:
                self._pending_selection_status = selection
                wx.CallAfter(self._flush_selection_status)
            else:
                self.SetStatusText(selection, 1)
        if self._pending_warnings:
            cid, oid, warning = self._pending_warnings[0]
            cleaner = backends.get(cid)
            title = _('%(cleaner)s - %(option)s') % {
                'cleaner': cleaner.get_name() if cleaner else cid,
                'option': self._option_name(cid, oid)}
            self.overview.display(
                kicker=_('Review before enabling'), title=title,
                summary=warning, review=(cid, oid, warning),
                name=name if name != title else '',
                description=description if name != title else '',
                more=len(self._pending_warnings) > 1,
                consequences=self._consequences)
        elif self._outcome is not None:
            result = self._outcome
            if self._stale:
                heading = _('Previous preview')
                if self._partial:
                    heading += ' · ' + _('Partial results.')
                # Keep the old files available without presenting their
                # size or count as a prediction for the new selection.
                result = dict(result, kicker=heading + ' · ' + result['title'],
                              title=self._stale, summary='')
            # The highlighted option may have nothing to do with this
            # run. Distinguish its current state from the report above.
            if name and isinstance(self._focused, _OptionNode):
                name = context + '  ·  ' + name
            self.overview.display(
                **result, name=name, description=description,
                checked_title=selection, checked=self._checked_names,
                consequences=self._consequences,
                after_clean=self._current_really_delete)
        elif self._worker_thread is not None:
            title = _('Cleaning\u2026') if self._current_really_delete else _(
                'Previewing\u2026')
            if not self.btn_abort.IsEnabled():
                title = _('Aborting\u2026')
            detail = (_('Abort cannot restore data already removed.')
                      if self._current_really_delete else _('Nothing is being deleted.'))
            if '_gui' in self._run_scope:
                scope = _('Shred')
            else:
                scope = _('Options in this run: %d') % sum(
                    map(len, self._run_scope.values()))
                names = self._operation_names(self._run_scope)
                detail += '\n\n' + '\n'.join(names)
            self.overview.display(
                kicker=scope, title=title, summary=detail)
        elif name:
            self.overview.display(
                kicker=context, title=name, summary=description,
                checked_title=selection, checked=self._checked_names,
                consequences=self._consequences)
        elif self._selection:
            self.overview.display(
                kicker=_('Your selection'), title=selection,
                summary=self._checked_names,
                consequences=self._consequences)
        else:
            summary = _('Choose options on the left. Preview shows what '
                        'would change without deleting anything.')
            if wx.Platform == '__WXMAC__':
                summary += '\n\n' + _(
                    'macOS may ask for file access. If you decline, '
                    'some files may be skipped.')
                if not hasattr(sys, 'frozen'):
                    summary += ' ' + _(
                        'When running from source, the request may name Python.')
            self.overview.display(
                kicker=_('Choose a starting point'),
                title=_('What would you like to clear?'),
                summary=summary, start=True)

    def _collect_operations(self):
        """Return dict {cleaner_id: [option_id, ...]} for checked options.

        Reads :class:`Options` directly so check state is honoured even
        when the tree filter has hidden some rows.
        """
        operations = {}
        for cn in self._tree_model.cleaner_nodes():
            for o in self._tree_model.all_options(cn.cleaner_id):
                if options.get_tree(o.cleaner_id, o.option_id):
                    operations.setdefault(o.cleaner_id, []).append(
                        o.option_id)
        for k in list(operations):
            operations[k].sort()
        return operations

    # ------------------------------------------------------------------
    # Button handlers
    # ------------------------------------------------------------------
    def _on_toggle_expand(self, _evt):
        expand = self.chk_expand.IsChecked()
        for cn in self._tree_model.visible_cleaners():
            item = self._tree_model.ObjectToItem(cn)
            if expand:
                self.tree.Expand(item)
            else:
                self.tree.Collapse(item)

    def _on_tree_collapse(self, evt):
        self.chk_expand.SetValue(False)
        evt.Skip()

    # ------------------------------------------------------------------
    # Tree filter / bulk-selection helpers
    # ------------------------------------------------------------------
    def _on_tree_filter_changed(self, _evt):
        query = self.tree_search.GetValue().strip().lower()
        if query == self._tree_filter_text:
            return
        self._dismiss_protection_notice()
        if not self._tree_filter_text:
            self._expanded_before_search = {
                cn.cleaner_id for cn in self._tree_model.cleaner_nodes()
                if self.tree.IsExpanded(self._tree_model.ObjectToItem(cn))}
        self._tree_filter_text = query
        self._focused = None
        self._tree_model.set_filter(query)
        self._refresh_tree_controls()
        self._refresh_overview()

    def _refresh_tree_controls(self):
        """Expand search results and restore the previous groups on clear."""
        visible = self._tree_model.visible_cleaners()
        self.no_matches.Show(bool(self._tree_filter_text) and not visible)
        self._tree_panel.Layout()
        self.chk_expand.Enable(bool(visible))
        expand_all = bool(visible)
        for cn in visible:
            if self._tree_filter_text or cn.cleaner_id in self._expanded_before_search:
                self.tree.Expand(self._tree_model.ObjectToItem(cn))
            else:
                expand_all = False
        self.chk_expand.SetValue(expand_all)
        if not self._tree_filter_text:
            self._expanded_before_search.clear()
        self.btn_quick.Enable(self._loader_thread is None and any(
            self._quick_option(o.cleaner_id, o.option_id)
            for cn in visible for o in self._tree_model.visible_options(cn.cleaner_id)))

    def _on_tree_char_hook(self, evt):
        """Let Tab and Shift+Tab move focus out of the cleaner tree.

        Left and Right still move between the checkbox and label cells.
        """
        if (evt.GetKeyCode() == wx.WXK_TAB and not evt.HasModifiers()
                and self.tree.HandleAsNavigationKey(evt)):
            return
        evt.Skip()

    def _on_tree_space(self, evt):
        """Use the same selection and warning rules as a checkbox click."""
        if evt.GetKeyCode() == wx.WXK_SPACE and not evt.GetModifiers():
            item = self.tree.GetSelection()
            if item.IsOk():
                model = self._tree_model
                model.ChangeValue(not model.GetValue(item, 0), item, 0)
                return
        evt.Skip()

    def _set_all_checked(self, checked, predicate=None):
        """Replace visible checks, or clear all checks for Deselect All.

        When checking, an optional predicate limits the new selection.
        The usual warning and expert restrictions still apply.
        """
        self._dismiss_protection_notice()
        self._pending_warnings.clear()
        touched = set()
        for cn in self._tree_model.cleaner_nodes():
            nodes = (self._tree_model.visible_options(cn.cleaner_id) if checked
                     else self._tree_model.all_options(cn.cleaner_id))
            for o in nodes:
                wanted = checked and (predicate is None or
                                      predicate(o.cleaner_id, o.option_id))
                if options.get_tree(o.cleaner_id, o.option_id) != wanted:
                    if wanted and not self._allow_enable(o.cleaner_id, o.option_id):
                        continue
                    options.set_tree(o.cleaner_id, o.option_id, wanted)
                    self._tree_model.ValueChanged(
                        self._tree_model.ObjectToItem(o), 0)
                    touched.add(o.cleaner_id)
        for cleaner_id in touched:
            cn = self._tree_model.cleaner_node(cleaner_id)
            if cn is not None:
                self._tree_model.ItemChanged(
                    self._tree_model.ObjectToItem(cn))

        self._selection_changed()

    @staticmethod
    def _quick_option(cid, oid):
        cleaner = backends.get(cid)
        return (oid.lower() in _QUICK_OPTION_IDS
                and cleaner is not None and not cleaner.get_warning(oid))

    def _on_quick_select(self, _evt):
        """Select known option types without inferring safety from labels."""
        if self._worker_thread is not None:
            return
        if self._loader_thread is not None:
            self.show_infobar(_('Loading native cleaners\u2026'))
            return

        if not self.btn_quick.IsEnabled():
            return
        self._set_all_checked(True, predicate=self._quick_option)
        self.SetStatusText(_('Review the checked options before cleaning.'))

    def _on_deselect_all(self, _evt):
        if self._worker_thread is not None:
            return
        if not self._current_really_delete:
            self._reset_run()
        self._set_all_checked(False)
        self.SetStatusText('')

    def _on_tree_key_context_menu(self, evt):
        """Open the tree menu for Shift+F10 and the Menu key.

        A keyboard-triggered ``wx.EVT_CONTEXT_MENU`` has
        ``wx.DefaultPosition``; mouse clicks are left to
        ``EVT_DATAVIEW_ITEM_CONTEXT_MENU``.
        """
        if evt.GetPosition() == wx.DefaultPosition:
            item = self.tree.GetCurrentItem()
            pos = wx.DefaultPosition
            if item.IsOk():
                rect = self.tree.GetItemRect(item)
                pos = wx.Point(rect.GetLeft(), rect.GetBottom() + 1)
            self._show_tree_context_menu(item, pos)
        else:
            evt.Skip()

    def _on_tree_context_menu(self, evt):
        self._show_tree_context_menu(evt.GetItem())

    def _show_tree_context_menu(self, item, pos=wx.DefaultPosition):
        if self._worker_thread is not None:
            return
        menu = wx.Menu()
        obj = None
        if item and item.IsOk():
            obj = self._tree_model.ItemToObject(item)
        if isinstance(obj, _OptionNode):
            cid, oid = obj.cleaner_id, obj.option_id
            cleaner = backends.get(cid)
            cname = cleaner.get_name() if cleaner else cid
            oname = oid
            if cleaner:
                for o_id, o_name in cleaner.get_options():
                    if o_id == oid:
                        oname = o_name
                        break
            label = _('%(cleaner)s - %(option)s') % {
                'cleaner': cname, 'option': oname}
            mi_preview_one = menu.Append(
                wx.ID_ANY, _('Preview only %s') % label)
            mi_clean_one = menu.Append(
                wx.ID_ANY, _('Clean only %s') % label)
            mi_filter_files = menu.Append(
                wx.ID_ANY, _('Search files for %s') % oname)
            mi_filter_files.Enable(bool(self._rows))
            if self._loader_thread is not None:
                # See _start_worker: cleaners cannot run while loading.
                mi_preview_one.Enable(False)
                mi_clean_one.Enable(False)
            elif not self._can_clean({cid: [oid]}):
                mi_clean_one.Enable(False)
            menu.Bind(
                wx.EVT_MENU,
                lambda _e, c=cid, o=oid:
                    self._run_single_option(c, o, really_delete=False),
                mi_preview_one)
            menu.Bind(
                wx.EVT_MENU,
                lambda _e, c=cid, o=oid:
                    self._run_single_option(c, o, really_delete=True),
                mi_clean_one)
            menu.Bind(
                wx.EVT_MENU,
                lambda _e, text=oname: self._filter_files_by(text),
                mi_filter_files)
            page = self._settings_page(cid, oid)
            if page:
                menu.AppendSeparator()
                mi_settings = menu.Append(
                    wx.ID_ANY, self.overview.settings[page].GetLabelText())
                menu.Bind(wx.EVT_MENU,
                          lambda _e: self._show_preferences(page), mi_settings)
            menu.AppendSeparator()
        elif isinstance(obj, _CleanerNode):
            filtered = bool(self._tree_filter_text)
            mi_check_cleaner = menu.Append(
                wx.ID_ANY, _('Check visible options in this cleaner')
                if filtered else _('Check all options in this cleaner'))
            mi_uncheck_cleaner = menu.Append(
                wx.ID_ANY, _('Uncheck visible options in this cleaner')
                if filtered else _('Uncheck all options in this cleaner'))
            menu.Bind(
                wx.EVT_MENU,
                lambda _e, c=obj.cleaner_id:
                    self._set_cleaner_children(c, True),
                mi_check_cleaner)
            menu.Bind(
                wx.EVT_MENU,
                lambda _e, c=obj.cleaner_id:
                    self._set_cleaner_children(c, False),
                mi_uncheck_cleaner)
            menu.AppendSeparator()
        mi_deselect = menu.Append(
            wx.ID_ANY, _('Deselect All'))
        menu.Bind(wx.EVT_MENU, self._on_deselect_all, mi_deselect)
        mi_quick = menu.Append(
            wx.ID_ANY, _('Quick select (caches, temporary files, vacuum)'))
        mi_quick.Enable(self.btn_quick.IsEnabled())
        menu.Bind(wx.EVT_MENU, self._on_quick_select, mi_quick)
        try:
            self.tree.PopupMenu(menu, pos)
        finally:
            menu.Destroy()

    def _run_single_option(self, cleaner_id, option_id, really_delete):
        """Preview or clean a single (cleaner, option) without touching
        the user's tree selection.
        """
        if self._worker_thread is not None:
            self.show_infobar(_('An operation is already running.'))
            return
        operations = {cleaner_id: [option_id]}
        if really_delete:
            # Block cleaning of warning options without expert mode,
            # as in GuiWindow.GUI.cb_run_option.
            cleaner = backends.get(cleaner_id)
            if (not options.get('expert_mode') and cleaner is not None
                    and cleaner.get_warning(option_id)):
                self.show_infobar(REQUIRES_EXPERT_MODE, wx.ICON_WARNING)
                return
            # Clean only can bypass the checkbox entirely. Include any
            # unacknowledged warning in this one destructive decision.
            unacknowledged = (cleaner and cleaner.get_warning(option_id)
                              and not options.get_tree(cleaner_id, option_id)
                              and not options.get_warning_preference(
                                  self._warning_key(cleaner_id, option_id)))
            if not self._confirm_delete(self._was_previewed(operations), operations,
                                        require_warning=unacknowledged):
                return
        self._start_worker(really_delete=really_delete, operations=operations)

    def _filter_files_by(self, text):
        self.notebook.SetSelection(FILES)
        self.filter_entry.SetValue(text)
        self.filter_entry.SetFocus()

    def _set_cleaner_children(self, cleaner_id, checked):
        """Give menu actions the same scope and warnings as the checkbox."""
        model = self._tree_model
        cn = model.cleaner_node(cleaner_id)
        if cn is not None:
            model.ChangeValue(checked, model.ObjectToItem(cn), 0)

    def _on_preview(self, _evt):
        self._start_worker(really_delete=False)

    def _on_clean(self, _evt):
        operations = self._collect_operations()
        if not operations:
            self._no_selection()
            return
        if not self._confirm_delete(self._was_previewed(operations), operations):
            return
        self._start_worker(really_delete=True, operations=operations)

    def _was_previewed(self, operations):
        return bool(self._outcome and not self._current_really_delete
                    and not self._stale and operations == self._run_scope)

    @staticmethod
    def _delete_confirmation_required():
        return options.get('delete_confirmation') or not options.get('expert_mode')

    def _resolve_settings_read_error(self):
        """Only Clean for now lets the current operation proceed."""
        if not options.read_error:
            return True
        with SettingsReadErrorDialog(self) as dlg:
            response = dlg.ShowModal()
        if response == wx.ID_OK:
            # Options still preserves the unreadable file on disk.
            options.read_error = None
            return True
        if response != wx.ID_RESET:
            return False
        try:
            backup = options.reset()
        except OSError as exc:
            self.show_infobar(_("Could not reset the settings: %s") % exc,
                              wx.ICON_ERROR)
            return False
        if options.read_error:
            self.show_infobar(
                _("Could not read the settings file after the reset: %s")
                % options.read_error, wx.ICON_ERROR)
            return False
        if backup:
            message = _("Settings were reset to the default values. The previous "
                        "settings file was renamed to:\n%s") % backup
        else:
            message = _("Settings were reset to the default values.")
        self.show_infobar(message)
        if not self._auto_exit:
            self._reload_cleaners()
        return False

    def _confirm_delete(self, mention_preview, operations=None, *,
                        require_warning=False):
        """Ask once about the actual scope, including filtered-out options."""
        if not self._resolve_settings_read_error():
            return False
        if not (require_warning or self._delete_confirmation_required()):
            return True
        if not operations:
            return delete_confirmation_dialog(self, mention_preview)
        operations, skipped = self._split_for_expert_mode(operations)
        if not operations:
            self.show_infobar(REQUIRES_EXPERT_MODE, wx.ICON_WARNING)
            return False
        names = self._operation_names(operations)
        single = sum(map(len, operations.values())) == 1
        scope = names[0] if single else self._selection_text(operations)
        selection = '' if single else '\n'.join(names)
        if 'custom' in operations.get('system', ()):
            paths = options.get_custom_paths()
            if not paths and single:
                self.show_infobar(self._custom_summary(paths))
                return False
            scope += '\n' + self._custom_summary(paths)
            if paths:
                locations = '\n'.join(
                    (_('Folder') if kind == 'folder' else _('File'))
                    + ' — ' + display_path(path) for kind, path in paths)
                selection = '\n\n'.join(filter(None, (selection, locations)))
        consequences = self._consequence_text(
            operations, include_names=not single)
        if skipped:
            scope += '\n' + _('Clean will skip protected options because '
                              'expert mode is off.')
            skipped_names = '\n'.join(self._operation_names(skipped))
            consequences = '\n\n'.join(filter(None, (
                consequences, _('Skipped options') + '\n' + skipped_names)))
        if self.notebook.GetSelection() == FILES:
            scope += '\n' + _('File searches and selected rows '
                              'do not limit Clean.')
        if self._outcome and not self._current_really_delete and not mention_preview:
            scope += '\n' + _('The last preview does not match this request. '
                              'Preview again to check what will change.')
        if mention_preview and self._partial:
            scope += '\n' + _('The preview was incomplete. Cleaning may affect '
                              'files that were not shown.')
            mention_preview = False
        return delete_confirmation_dialog(
            self, mention_preview, scope=scope, selection=selection,
            consequences=consequences)

    def _on_abort(self, _evt):
        if self._worker_thread is not None and self.btn_abort.IsEnabled():
            self._worker_thread.abort()
            self.btn_abort.Disable()
            self.SetStatusText(_('Aborting\u2026'))
            self._refresh_overview()

    def _on_system_information(self, _evt):
        """Show the system information dialog."""
        from bleachbit.SystemInformation import (
            anonymize_system_information, get_system_information)
        txt = get_system_information(gui='wx')
        dlg = _SystemInformationDialog(self, txt, anonymize_system_information)
        try:
            dlg.ShowModal()
        finally:
            dlg.Destroy()

    def _on_about(self, _evt):
        from wx import adv
        info = adv.AboutDialogInfo()
        info.SetName(APP_NAME)
        # The native Mac panel already shows CFBundleShortVersionString
        # and adds the wx version in parentheses. A source launch has no
        # packaged version to display.
        if wx.Platform == '__WXMAC__' and hasattr(sys, 'frozen'):
            info.SetVersion('wx alpha')
        else:
            info.SetVersion(self._version)
        info.SetDescription(
            _('The wx interface and macOS support are experimental. '
              'Use Preview to check what will change before cleaning.'))
        adv.AboutBox(info)

    def _on_close(self, evt):
        thread = self._worker_thread
        if (thread is not None and thread.is_alive()
                and self._current_really_delete and evt.CanVeto()):
            dlg = wx.MessageDialog(
                self,
                _('A cleaning operation is running.  Abort and exit?'),
                APP_NAME, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING)
            try:
                if dlg.ShowModal() != wx.ID_YES:
                    evt.Veto()
                    return
            finally:
                dlg.Destroy()
        # A preview can be cancelled without a decision. During a clean
        # the worker may already have finished inside ShowModal.
        if not self or self.IsBeingDeleted():
            evt.Skip()
            return
        if thread is not None and thread is self._worker_thread:
            thread.shutdown()
        self._cancel_file_search()
        self._save_geometry()
        # Detach the log handler so any stray worker-thread log
        # records after shutdown do not try to touch destroyed widgets.
        handler = getattr(self, '_log_handler', None)
        if handler is not None:
            logging.getLogger('bleachbit').removeHandler(handler)
            self._log_handler = None
        evt.Skip()

    # ------------------------------------------------------------------
    # Notices, expert mode and window geometry
    # ------------------------------------------------------------------
    def show_infobar(self, message, flags=wx.ICON_INFORMATION):
        """Show a non-blocking notice, like the GTK info bar."""
        self.infobar.show_notice(message, flags)

    def _dismiss_protection_notice(self):
        """Clear only our own message, leaving other warnings visible."""
        if (self._protection_notice and self.infobar.IsShown()
                and self.infobar.get_message() == self._protection_notice):
            self.infobar.Dismiss()
        self._protection_notice = None

    @staticmethod
    def _warning_key(cleaner_id, option_id):
        return 'cleaner:' + cleaner_id + ':' + option_id

    def _allow_enable(self, cleaner_id, option_id, *, group=False):
        """Decide whether an option may be checked in the tree.

        Mirrors ``GuiTreeModels.TreeDisplayModel.set_cleaner``: without
        expert mode, an option with a warning cannot be checked.  In
        expert mode, the user confirms the warning first, unless they
        asked to remember the choice.  The confirmation is shown after
        the tree has handled the click or key press, one at a time;
        the option is checked if the user confirms.

        While cleaners are loading, no option can be checked:
        registration clears and rebuilds ``backends``, so the cleaner
        and its warning may be missing until it finishes.  Unchecking
        does not come here, so it still works.
        """
        if self._loader_thread is not None:
            self.show_infobar(_('Loading native cleaners\u2026'),
                              wx.ICON_INFORMATION)
            return False
        cleaner = backends.get(cleaner_id)
        warning = cleaner.get_warning(option_id) if cleaner else None
        if not warning:
            return True
        if not options.get('expert_mode'):
            if group:
                # The notice bar announces identical messages just once.
                self._protection_notice = _(
                    'Protected options in %s stayed unchecked because '
                    'expert mode is off.') % (cleaner.get_name() or cleaner_id)
            else:
                name = self._operation_names({cleaner_id: [option_id]})[0]
                self._protection_notice = _(
                    '%s was left unchecked because it requires expert mode.') % name
            self.show_infobar(self._protection_notice, wx.ICON_WARNING)
            return False
        if options.get_warning_preference(
                self._warning_key(cleaner_id, option_id)):
            return True
        entry = (cleaner_id, option_id, warning)
        if entry not in self._pending_warnings:
            self._pending_warnings.append(entry)
        if not self._confirming_warnings:
            self._confirming_warnings = True
            wx.CallAfter(self._confirm_pending_warnings)
        return False

    def _confirm_pending_warnings(self):
        """Finish the native checkbox event before offering inline consent."""
        self._confirming_warnings = False
        if self._is_closing() or not self._pending_warnings:
            return
        # Reselecting an active notebook page on wxGTK can focus the
        # first button just as the inline review hides it.
        self._refresh_overview()
        if self.notebook.GetSelection() != OVERVIEW:
            self.notebook.SetSelection(OVERVIEW)
            self.tree.SetFocus()
        self.overview.Scroll(0, 0)
        review_key = 'Command+I' if wx.Platform == '__WXMAC__' else 'Ctrl+I'
        self._review_notice = _(
            'Review protected options in Overview.') + f' ({review_key})'
        self.show_infobar(self._review_notice, wx.ICON_WARNING)

    def _answer_warning(self, accept):
        """Only the explicit Enable button can check the displayed option."""
        if (not self._pending_warnings or
                self._pending_warnings[0] != self.overview.reviewing):
            return
        # Moving focus can deliver a tree selection event synchronously.
        # Capture consent before that event refreshes the controls.
        remember = self.overview.remember.GetValue()
        cid, oid, warning = self._pending_warnings.pop(0)
        # Move focus before a button or the Remember checkbox disappears.
        if self._pending_warnings and accept is not None:
            self.overview.decline.SetFocus()
        else:
            self.tree.SetFocus()
        cleaner = backends.get(cid)
        if accept is None:
            self._pending_warnings.clear()
        elif (accept and self._loader_thread is None and cleaner
              and options.get('expert_mode') and cleaner.get_warning(oid) == warning):
            if remember:
                options.remember_warning_preference(
                    self._warning_key(cid, oid))
            self._tree_model.set_option_checked(cid, oid, True)
        self._refresh_overview()
        self.overview.Scroll(0, 0)

    def _restore_geometry(self):
        """Restore the window position, size and maximized state.

        Mirrors ``GuiWindow.GUI.on_show``: only when *Remember window
        geometry* is on, and the position only when its top-left corner
        is on a connected display.  The wx window has no full screen
        mode, so ``window_fullscreen`` is not restored.

        Also sets ``_normal_rect`` to the geometry the window returns to
        when it is restored.  This happens before ``Maximize()``:
        on a hidden frame, wxMSW reports the maximized size right after
        it, so a window that starts maximized and is closed without
        being restored would otherwise save its maximized size.

        A window that starts maximized keeps that ``_normal_rect`` until
        it is maximized (``_maximize_pending``).  Before that, wxGTK
        reports sizes that are not the restore size, such as the restore
        size plus the window frame, while ``IsMaximized()`` is still
        false.  Saving one of them made the window grow at every start.
        """
        self._normal_rect = self.GetRect()
        self._maximize_pending = False
        if not options.get('remember_geometry'):
            return
        keys = ('window_x', 'window_y', 'window_width', 'window_height')
        try:
            if all(options.has_option(key) for key in keys):
                values = [options.get(key) for key in keys]
                x, y, width, height = values
                if (None not in values and wx.Display.GetFromPoint(
                        wx.Point(x, y)) != wx.NOT_FOUND):
                    self.SetRect(wx.Rect(x, y, width, height))
                    self._normal_rect = self.GetRect()
            maximize = options.get('window_maximized')
        except ValueError:
            logger.exception('Invalid window geometry in the options')
            return
        if maximize:
            self._maximize_pending = True
            self.Maximize()

    def _is_normal_state(self):
        return not (self.IsIconized() or self.IsMaximized()
                    or self.IsFullScreen())

    def _track_normal_rect(self, evt):
        """Remember the geometry the window returns to when restored."""
        if self._maximize_pending:
            # The window is still becoming maximized at startup, so its
            # size is not the restore size; see _restore_geometry.
            if self.IsMaximized():
                self._maximize_pending = False
        elif self._is_normal_state():
            self._normal_rect = self.GetRect()
        evt.Skip()

    def _on_maximize(self, evt):
        """End the startup maximize, so restored sizes are tracked again.

        On wxGTK the window state may change after the last size event
        of the maximize, so ``_track_normal_rect`` may never see
        ``IsMaximized()`` true.
        """
        self._maximize_pending = False
        evt.Skip()

    def _save_geometry(self):
        """Save the window position, size and maximized state.

        Like the GTK GUI, they are saved even when *Remember window
        geometry* is off; the option only controls restoring them.  A
        maximized window saves the size it had before it was
        maximized, so restoring it later goes back to that size.  A
        window closed before its startup maximize is done saves the
        state it was opened with.
        """
        if self.IsIconized() or self.IsFullScreen():
            return
        maximized = self.IsMaximized() or self._maximize_pending
        options.set('window_maximized', maximized)
        if not maximized:
            self._normal_rect = self.GetRect()
        rect = self._normal_rect
        options.set('window_x', rect.x)
        options.set('window_y', rect.y)
        options.set('window_width', rect.width)
        options.set('window_height', rect.height)

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------
    def _no_selection(self):
        self.show_infobar(_('You must select an operation'))
        self.notebook.SetSelection(OVERVIEW)
        self.tree.SetFocus()

    def _start_worker(self, really_delete, operations=None):
        # The previous thread may have exited with UI callbacks still pending.
        if self._worker_thread is not None:
            return
        is_selection = operations is None
        if operations is None:
            operations = self._collect_operations()
        if not operations:
            self._no_selection()
            return
        if self._loader_thread is not None:
            # Registration clears and rebuilds ``backends`` (for example
            # after a language change), so even the transient ``_gui``
            # cleaner can be erased before the worker reads it.
            return
        # A search or Review errors from the last operation should not
        # hide the new run's diagnostics or totals.
        self.log_filter.ChangeValue('')
        self._log_query = ''
        self.chk_errors_only.SetValue(False)
        self._errors_only = False
        self.log.ChangeValue('')
        self._log_entries = []
        self._log_dirty = True
        self._log_display_count = 0
        self._log_truncated = False
        if really_delete:
            operations = self._filter_operations_for_expert_mode(operations)
            if not operations:
                self.show_infobar(REQUIRES_EXPERT_MODE, wx.ICON_WARNING)
                return
        try:
            worker_thread = WorkerThread(self, really_delete, operations)
        except RuntimeError as exc:
            # Worker refuses to delete files if settings could not be read.
            if '_gui' in operations:
                backends.pop('_gui', None)
            if self._auto_exit:
                wx.MessageBox(str(exc), APP_NAME, wx.OK | wx.ICON_ERROR, self)
                self.Close()
            else:
                self.show_infobar(str(exc), wx.ICON_ERROR)
            return
        # A refused operation must leave the previous details intact.
        self._dismiss_protection_notice()
        self._reset_run()
        self.gauge.SetValue(0)
        self.SetStatusText('')
        self.status.SetLabel('')
        self._current_really_delete = really_delete
        # Worker.run moves delayed options out of its copy of the lists.
        self._pending_warnings.clear()
        self._run_is_selection = is_selection
        self._run_scope = {cid: list(ids) for cid, ids in operations.items()}
        self._worker_thread = worker_thread
        focus = wx.Window.FindFocus()
        had_focus = (focus in (self.btn_preview, self.btn_clean)
                     or (focus and self._tree_panel.IsDescendant(focus)))
        self._set_busy(True)
        if self.notebook.GetSelection() != OVERVIEW:
            self.notebook.SetSelection(OVERVIEW)
        if had_focus:
            self.btn_abort.SetFocus()
        self.overview.Scroll(0, 0)
        self._refresh_overview()
        self._update_file_count()
        self._worker_thread.start()

    @staticmethod
    def _split_for_expert_mode(operations):
        """Apply the same rules to the buttons, confirmation and worker."""
        if options.get('expert_mode'):
            return operations, {}
        filtered = {}
        skipped = {}
        for cleaner_id, option_ids in operations.items():
            cleaner = backends.get(cleaner_id)
            if option_ids is None or cleaner is None:
                filtered[cleaner_id] = option_ids
                continue
            for option_id in option_ids:
                group = skipped if cleaner.get_warning(option_id) else filtered
                group.setdefault(cleaner_id, []).append(option_id)
        return filtered, skipped

    def _filter_operations_for_expert_mode(self, operations):
        """Drop protected options from Clean and log each one as in GTK."""
        filtered, skipped = self._split_for_expert_mode(operations)
        for cleaner_id, option_ids in skipped.items():
            cleaner = backends[cleaner_id]
            for option_id in option_ids:
                self.append_text(
                    # TRANSLATORS: Error message shown when a cleaner option
                    # cannot be used because expert mode is disabled.
                    # %(cleaner)s is the cleaner name, %(option)s is the option name.
                    _("%(cleaner)s - %(option)s cannot be cleaned because expert mode is disabled.") % {
                        'cleaner': cleaner.get_name(),
                        'option': self._option_name(cleaner_id, option_id)}
                    + '\n', 'error')
        return filtered

    @staticmethod
    def _option_name(cleaner_id, option_id):
        """Return the display name of an option, or its ID."""
        cleaner = backends.get(cleaner_id)
        if cleaner is not None:
            for o_id, o_name in cleaner.get_options():
                if o_id == option_id:
                    return o_name
        return option_id

    def _reset_run(self):
        self._outcome = None
        self._partial = False
        self._stale = ''
        self._run_scope = {}
        self._run_is_selection = False
        self._tree_model.clear_sizes()
        self.filter_entry.ChangeValue('')
        self._filter_text = ''
        self._clear_results()

    def _clear_results(self):
        self.results.RemoveSortIndicator()
        self._rows = []
        self._refresh_results()

    # ------------------------------------------------------------------
    # Worker UI callbacks (invoked on main thread via WxUIProxy)
    # ------------------------------------------------------------------
    def begin_batch(self):
        """Avoid repainting the log while delivering a batch of messages."""
        self.log.Freeze()

    def end_batch(self):
        self.log.Thaw()

    def _log_from_any_thread(self, msg, tag=None):
        """Route a logger record to :meth:`append_text` safely.

        Worker errors share the ordered progress queue. Background loaders
        also use this logger and have no worker queue.
        """
        if wx.IsMainThread():
            self.append_text(msg, tag)
        elif threading.current_thread() is self._worker_thread:
            self._worker_thread.log_message(msg, tag)
        else:
            wx.CallAfter(self.append_text, msg, tag)

    def append_text(self, msg, tag=None):
        if not self._is_closing():
            self.append_messages([(msg, tag)])

    def append_messages(self, entries):
        """Store diagnostics in order. Only paint them when reading Log."""
        self._log_entries.extend(entries)
        if self.notebook.GetSelection() == LOG:
            self._render_messages(entries)
        else:
            self._log_dirty = True

    def _render_messages(self, entries):
        if self._log_truncated:
            return
        lines = []
        for msg, tag in entries:
            if not self._log_entry_visible(msg, tag):
                continue
            if self._log_display_count >= _LOG_DISPLAY_LINE_CAP:
                self._log_truncated = True
                lines.append(_('\n\n[Log display truncated at %d lines; '
                               'refine the filter to see more.]\n')
                             % _LOG_DISPLAY_LINE_CAP)
                break
            lines.append(('[!] ' + msg) if tag == 'error' else msg)
            self._log_display_count += 1
        if lines:
            self.log.AppendText(sanitize_surrogates(''.join(lines)))
        if not self._log_display_count:
            if self._log_query:
                hint = _('No matching log messages.')
            elif self._errors_only:
                hint = _('No errors to show.')
            else:
                hint = _('No log messages yet.')
            self.log_hint.SetLabel(hint)
        if self.log_hint.Show(not self._log_display_count):
            self.log_hint.GetParent().Layout()

    def _receive_results(self):
        """Take ownership after the worker has stopped appending rows."""
        if self._worker_thread is not None:
            self._rows = self._worker_thread.results.rows
            self._files_pending = True
            if self.notebook.GetSelection() == FILES:
                self._refresh_results()

    def update_progress_bar(self, value):
        if isinstance(value, str):
            self.status.SetLabel(value)
            return
        try:
            frac = float(value)
        except (TypeError, ValueError):
            return
        frac = max(0.0, min(1.0, frac))
        if frac:
            self.gauge.SetValue(int(frac * 100))
        else:
            # A single cleaner may run for minutes without another
            # progress update. On macOS Pulse starts a native animation.
            self.gauge.Pulse()

    def update_total_size(self, size):
        human = FileUtilities.bytes_to_human(size)
        self.SetStatusText(_('Total: %s') % human, 1)

    def update_item_size(self, op, opid, size):
        if self._stale:
            return
        if opid == -1:
            node = self._tree_model.cleaner_node(op)
            base = node.name if node else op
        else:
            node = self._tree_model.option_node(op, opid)
            base = node.label if node else opid
        display = '%s   %s' % (base, FileUtilities.bytes_to_human(size))
        self._tree_model.set_display(op, opid, display)

    def _finish_worker(self):
        self._worker_thread = None
        backends.pop('_gui', None)
        had_focus = self.btn_abort.HasFocus()
        self._set_busy(False)
        if had_focus:
            if self.btn_preview.IsEnabled():
                self.btn_preview.SetFocus()
            else:
                self._focus_tree_search(None)
        self._refresh_overview()
        self._update_file_count()

    def worker_failed(self, message):
        self._partial = True
        self._receive_results()
        self._outcome = {
            'kicker': _('Cleaning') if self._current_really_delete else _('Preview'),
            'title': _('Operation failed'), 'summary': message,
            'files': bool(self._rows), 'errors': True}
        self._finish_worker()
        self.gauge.SetValue(0)
        self.status.SetLabel(message)
        self.SetStatusText(_('Operation failed'))
        if self._auto_exit:
            self.Close()

    def worker_done(self, worker, really_delete):
        self._partial = worker.is_aborted or bool(worker.total_errors)
        self._receive_results()
        self.gauge.SetValue(100)
        if worker.is_aborted:
            done_msg = _('Aborted.')
        elif worker.total_errors:
            done_msg = _('Partial results.')
        else:
            done_msg = _('Done.')
        # Results may be filtered and the final batch has not painted yet.
        # Folder removals count too. Cookie cleanup, for example, may
        # instead remove records from a database that stays the same size.
        items = (_("Items deleted: %d") if really_delete
                 else _("Items marked for deletion: %d"))
        summary = [done_msg, items % worker.total_deleted]
        if worker.total_special:
            summary.append(_("Special operations: %d") % worker.total_special)
        if worker.total_errors:
            summary.append(_("Errors: %d") % worker.total_errors)
        self.status.SetLabel('\u2003'.join(summary))
        self.SetStatusText(done_msg)
        if worker.total_special:
            summary.append(_('Special operations can remove data inside '
                             'files without freeing disk space.'))
        if really_delete:
            heading = _('Disk space recovered')
        else:
            heading = _('Preview · Estimated space to recover')
            summary.append(_('Nothing deleted.'))
        if '_gui' in self._run_scope:
            heading = _('Shred') + ' · ' + heading
        elif not self._run_is_selection and len(self._run_scope) == 1:
            cid, ids = next(iter(self._run_scope.items()))
            if len(ids) == 1:
                cleaner = backends.get(cid)
                heading += ' · ' + _('%(cleaner)s - %(option)s') % {
                    'cleaner': cleaner.get_name() if cleaner else cid,
                    'option': self._option_name(cid, ids[0])}
        if worker.is_aborted:
            heading = _('Aborted. Partial results.') + ' ' + heading
        elif self._partial:
            heading = _('Partial results.') + ' ' + heading
        self._outcome = {
            'kicker': heading,
            'title': FileUtilities.bytes_to_human(worker.total_bytes),
            'summary': '\n'.join(summary[1:]),
            'files': bool(self._rows), 'errors': bool(worker.total_errors)}
        self._refresh_overview()
        if not really_delete and '_gui' in worker.operations:
            # Keep the worker slot and temporary cleaner until the user
            # decides. Open the dialog after end_batch has thawed the log.
            self.btn_abort.Disable()
            wx.CallAfter(self._review_shred, worker)
            return
        self._finish_worker()
        if really_delete and options.get('exit_done') and not self._partial:
            # Keep partial results visible after an abort or error.
            self.Close()
            return
        if self._auto_exit and not worker.is_aborted:
            # Started from the CLI with ``--gui-wx --exit`` (typically
            # the context-menu shred invocation).  Close the window now
            # that the startup shred finished.  GTK handles this from
            # ``GUI.shred_paths``; the wx front-end closes here because
            # ``worker_done`` already runs on the main thread.
            self.Close()

    # ------------------------------------------------------------------
    # Results context menu
    # ------------------------------------------------------------------
    def _selected_indices(self):
        idxs = []
        idx = self.results.GetFirstSelected()
        while idx != -1:
            idxs.append(idx)
            idx = self.results.GetNextSelected(idx)
        return idxs

    def _selected_rows(self):
        """Return the records behind the selected ListCtrl rows."""
        visible = self.visible_rows()
        return [visible[i] for i in self._selected_indices()
                if i < len(visible)]

    def _selected_paths(self):
        return [r.path for r in self._selected_rows() if r.path]

    def _on_files_size(self, evt):
        """Give spare width to folders, keeping the other columns readable."""
        evt.Skip()
        other = sum(self.results.GetColumnWidth(i) for i in
                    (COL_NAME, COL_SIZE, COL_ACTION, COL_CLEANER, COL_OPTION))
        width = self.results.GetClientSize().width - other - self.FromDIP(4)
        self.results.SetColumnWidth(COL_FOLDER, max(self.FromDIP(150), width))

    def _on_file_selection(self, evt):
        evt.Skip()
        count = self.results.GetSelectedItemCount()
        if isinstance(evt, wx.UpdateUIEvent) and count == self._selected_count:
            return
        index = self.results.GetFirstSelected()
        path = self._visible[index].path if 0 <= index < len(
            self._visible) else ''
        self._show_file_selection(count, path)

    def _show_file_selection(self, count, path):
        # The layout differs only for no selection, one row or many.
        relayout = min(count, 2) != min(self._selected_count, 2)
        self._selected_count = count
        self.selected_path.ChangeValue(
            _('Selected rows: %d') % count if count > 1 else display_path(path))
        self.btn_copy.Enable(bool(path))
        self.btn_keep.Enable(bool(path) and os.path.isabs(path))
        if relayout:
            self.path_hint.Show(not count)
            self.selected_path.Show(bool(count))
            self.btn_copy.SetLabel(
                _('Copy paths') if count > 1 else _('Copy path'))
            self.selected_path.GetParent().Layout()

    def _on_copy_selected(self, _evt):
        paths = self._selected_paths()
        if paths:
            self._copy_paths(paths)

    def _on_keep_selected(self, _evt):
        self._whitelist_paths(self._selected_paths())

    def _on_result_key_context_menu(self, evt):
        """Open the Results menu for Shift+F10 and the Menu key.

        A keyboard-triggered ``wx.EVT_CONTEXT_MENU`` has
        ``wx.DefaultPosition``; mouse clicks are left to
        ``EVT_LIST_ITEM_RIGHT_CLICK``.
        """
        if evt.GetPosition() == wx.DefaultPosition:
            pos = wx.DefaultPosition
            row = self.results.GetNextItem(
                -1, wx.LIST_NEXT_ALL, wx.LIST_STATE_FOCUSED)
            if row != -1:
                rect = self.results.GetItemRect(row)
                pos = wx.Point(rect.GetLeft(), rect.GetBottom() + 1)
            self._on_result_context_menu(evt, pos)
        else:
            evt.Skip()

    def _can_shred_rows(self, rows):
        """Never turn a skip, database edit or folder into a broader action."""
        if self._worker_thread is not None or self._loader_thread is not None:
            return False
        if not rows or self._current_really_delete or self._partial or self._stale:
            return False
        for source in {row.source for row in rows}:
            cleaner = backends.get(source.cleaner_id)
            if not cleaner or cleaner.get_warning(source.option_id):
                # Use the original cleaner's warning and confirmation flow.
                return False
        return all(row.is_delete and os.path.isabs(row.path)
                   and FileUtilities.is_regular_file(row.path) for row in rows)

    def _on_result_context_menu(self, _evt, pos=wx.DefaultPosition):
        rows = self._selected_rows()
        paths = [r.path for r in rows if r.path]
        if not rows:
            return
        file_paths = list(dict.fromkeys(p for p in paths if os.path.isabs(p)))
        menu = wx.Menu()
        item_copy = menu.Append(
            wx.ID_ANY, _('Copy paths') if len(paths) > 1 else _('Copy path'))
        item_copy.Enable(bool(paths))
        item_open = menu.Append(wx.ID_ANY, _('Open file location'))
        # Select All can cover thousands of cache directories. Never
        # launch a separate file manager for every directory in the list.
        folders = (os.path.dirname(os.path.normpath(p)) for p in file_paths)
        folder = next(folders, None)
        if any(other != folder for other in folders):
            folder = None
        item_open.Enable(bool(folder))
        item_delete = menu.Append(
            wx.ID_ANY, _('Shred selected files\u2026'))
        item_delete.Enable(self._can_shred_rows(rows))
        item_skip = menu.Append(wx.ID_ANY, _('Add to keep list'))
        item_skip.Enable(bool(file_paths))
        # Build a de-duplicated list of (cleaner_id, option_id) pairs for
        # the "uncheck option" entry.  One menu item per distinct option
        # so the user can target exactly which cleaning option to drop.
        opt_keys = []
        seen = set()
        for row in rows:
            source = row.source
            key = (source.cleaner_id, source.option_id)
            if key in seen or not source.option_id or not options.get_tree(*key):
                continue
            seen.add(key)
            opt_keys.append((key, source.cleaner_name, source.option_name))
        if opt_keys:
            menu.AppendSeparator()
        uncheck_items = []
        for key, cname, oname in opt_keys:
            label = _('Uncheck option: %s \u2014 %s') % (cname, oname)
            item = menu.Append(wx.ID_ANY, label)
            uncheck_items.append((item, key))
        menu.Bind(wx.EVT_MENU,
                  lambda _e: self._copy_paths(paths), item_copy)
        if folder:
            target = file_paths[0] if len(file_paths) == 1 else None
            menu.Bind(wx.EVT_MENU,
                      lambda _e: self._open_folder(folder, target), item_open)
        menu.Bind(wx.EVT_MENU,
                  lambda _e: self._whitelist_paths(file_paths), item_skip)
        menu.Bind(wx.EVT_MENU,
                  lambda _e: self.shred_paths(
                      file_paths, force_preview=True, files_only=True), item_delete)
        for item, key in uncheck_items:
            menu.Bind(wx.EVT_MENU,
                      lambda _e, k=key: self._uncheck_option(*k), item)
        try:
            self.results.PopupMenu(menu, pos)
        finally:
            menu.Destroy()

    def _uncheck_option(self, cleaner_id, option_id):
        """Uncheck (cleaner_id, option_id) via the model and persist."""
        o = self._tree_model.option_node(cleaner_id, option_id)
        if o is None:
            return
        # Persist + notify the model so the row repaints and the
        # cleaner's check/bold state recomputes.
        options.set_tree(cleaner_id, option_id, False)
        self._tree_model.ValueChanged(
            self._tree_model.ObjectToItem(o), 0)
        cn = self._tree_model.cleaner_node(cleaner_id)
        if cn is not None:
            self._tree_model.ItemChanged(
                self._tree_model.ObjectToItem(cn))
        self._selection_changed()
        cleaner = backends.get(cleaner_id)
        cname = cleaner.get_name() if cleaner else cleaner_id
        self.SetStatusText(
            _('Unchecked %(cleaner)s \u2014 %(option)s.') % {
                'cleaner': cname, 'option': o.label})

    def _copy_paths(self, paths):
        if not _copy_text('\n'.join(display_path(p) for p in paths)):
            self.show_infobar(_('Could not copy to the clipboard. Try again.'),
                              wx.ICON_ERROR)
            return
        self.SetStatusText(
            _('Copied %d path(s) to clipboard.') % len(paths))

    def _open_folder(self, folder, target):
        """Reveal a single item when possible, otherwise open its folder."""
        if not os.path.isdir(FileUtilities.extended_path(folder)):
            self.show_infobar(
                _('The containing folder is missing or inaccessible.'),
                wx.ICON_WARNING)
            return
        reveal = target and os.path.lexists(
            FileUtilities.extended_path(target))
        try:
            if os.name == 'nt':
                if not reveal:
                    os.startfile(folder)  # pylint: disable=no-member
                    return
                args = ['explorer', '/select,', os.path.normpath(target)]
            elif sys.platform == 'darwin':
                args = ['open', '-R', target] if reveal else ['open', folder]
            else:
                args = ['xdg-open', folder]
            if run_external_nowait(args):
                return
        except OSError:
            logger.exception('Failed to open %s', folder)
        self.show_infobar(_('Could not open the file manager.'), wx.ICON_ERROR)

    def _whitelist_paths(self, paths):
        existing = options.get_whitelist_paths()
        existing_paths = {p for (_t, p) in existing}
        added = 0
        unavailable = 0
        new_entries = list(existing)
        for path in dict.fromkeys(paths):
            if not os.path.isabs(path) or path in existing_paths:
                continue
            # After a clean, isdir() would turn every deleted folder into
            # a file entry, leaving its future contents unprotected.
            try:
                mode = os.lstat(FileUtilities.extended_path(path)).st_mode
            except OSError:
                unavailable += 1
                continue
            entry_type = 'folder' if stat.S_ISDIR(mode) else 'file'
            new_entries.append((entry_type, path))
            added += 1
        if added:
            options.set_whitelist_paths(new_entries)
            self._invalidate_preview(
                _('The keep list changed. Preview again.'))
            self._refresh_overview()
        self.SetStatusText(
            _('Added %d path(s) to keep list.') % added)
        if unavailable:
            self.show_infobar(
                _('Could not add %d missing or inaccessible path(s) to the '
                  'keep list. Select files in Preview before cleaning.') %
                unavailable, wx.ICON_WARNING)

    def _on_result_col_click(self, evt):
        col = evt.GetColumn()
        keys = {
            COL_CLEANER: lambda r: r.source.cleaner_name.lower(),
            COL_OPTION: lambda r: r.source.option_name.lower(),
            COL_NAME: lambda r: r.filename.lower(),
            COL_FOLDER: lambda r: r.folder.lower(),
            COL_SIZE: lambda r: r.size if r.size is not None else -1,
            COL_ACTION: lambda r: r.action.lower(),
        }
        # A pending search may still be walking the previous row order.
        self._cancel_file_search()
        # Sort the underlying list, then rebuild the filter projection.
        ascending = self.results.GetUpdatedAscendingSortIndicator(col)
        self._rows.sort(key=keys[col], reverse=not ascending)
        self.results.ShowSortIndicator(col, ascending)
        self._refresh_results()

    # ------------------------------------------------------------------
    # Filtering (search + errors-only)
    # ------------------------------------------------------------------
    def _on_filter_changed(self, _evt):
        self._filter_text = self.filter_entry.GetValue().strip().lower()
        self._refresh_results()

    def _on_log_filter_changed(self, _evt):
        self._log_query = self.log_filter.GetValue().strip().lower()
        self._refresh_log()

    def _on_errors_only(self, _evt):
        self._errors_only = self.chk_errors_only.IsChecked()
        self._refresh_log()

    def _log_entry_visible(self, msg, tag):
        if self._errors_only and tag != 'error':
            return False
        if self._log_query and self._log_query not in msg.lower():
            return False
        return True

    def visible_rows(self):
        return self._visible

    def _cancel_file_search(self):
        if self._file_search is not None:
            self._file_search.cancel()
            self._file_search = None

    def _search_complete(self, search, matches):
        # A reply can already be in the event queue when the user changes
        # the query, sorts, starts another run, or closes the window.
        if self and search is self._file_search:
            self._file_search = None
            self._set_visible_rows(matches)

    def _refresh_results(self):
        """Rebuild the view without transferring selection to other files."""
        self._cancel_file_search()
        # Reset virtual selection in one operation, including large
        # multi-selections, before applying a new sort or filter.
        if self.results.GetSelectedItemCount():
            self.results.SetItemCount(0)
        self._show_file_selection(0, '')
        self._files_pending = False
        if not self._filter_text:
            self._set_visible_rows(self._rows)
        elif len(self._rows) < _BACKGROUND_SEARCH_ROWS:
            self._set_visible_rows(filter_rows(self._rows, self._filter_text))
        else:
            self._file_search = FileSearch(
                self._rows, self._filter_text,
                lambda search, rows: wx.CallAfter(self._search_complete, search, rows))
            self._set_visible_rows([])
            self._file_search.start()

    def _set_visible_rows(self, rows):
        self._visible = rows
        self.results.SetItemCount(len(rows))
        self.results.Refresh()
        self._update_file_count()

    def _update_file_count(self):
        if self._worker_thread is not None and not self._outcome:
            text = _('File details will be available when the operation finishes.')
        elif self._file_search is not None:
            text = _('Searching files\u2026')
        elif not self._outcome:
            text = (_('Run a preview to see files.') if self._selection else
                    _('Select options in Overview, then run a preview.'))
        elif not self._rows:
            text = _('No file actions to show.')
        elif self._filter_text:
            text = _('Showing %(shown)d of %(total)d actions') % {
                'shown': len(self._visible), 'total': len(self._rows)}
        else:
            text = _('Actions: %d') % len(self._rows)
        if self._partial:
            text = _('Partial results.') + ' ' + text
        if self._stale:
            text = self._stale + '   ' + text
        self.file_count.SetLabelText(text)
        self.file_count.GetParent().Layout()

    def _refresh_log(self):
        self.log.Freeze()
        try:
            self.log.ChangeValue('')
            self._log_display_count = 0
            self._log_truncated = False
            self._render_messages(self._log_entries)
            self._log_dirty = False
        finally:
            self.log.Thaw()

    # ------------------------------------------------------------------
    # Shred arbitrary files / folders
    # ------------------------------------------------------------------
    def _on_shred_files(self, _evt):
        self._choose_shred_paths(
            wx.FileDialog, _('Choose files to shred'),
            wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST)

    def _on_shred_folders(self, _evt):
        self._choose_shred_paths(
            wx.DirDialog, _('Choose folders to shred'),
            wx.DD_DEFAULT_STYLE | wx.DD_MULTIPLE | wx.DD_DIR_MUST_EXIST)

    def _choose_shred_paths(self, dialog, title, style):
        """Ask once. Cancel must never submit an earlier selection."""
        if self._worker_thread is not None:
            self.show_infobar(_('An operation is already running.'))
            return
        if self._loader_thread is not None:
            self.show_infobar(_('Loading native cleaners\u2026'),
                              wx.ICON_INFORMATION)
            return
        with dialog(self, title, style=style) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            paths = list(dlg.GetPaths())
        if paths:
            self.shred_paths(paths)

    def shred_paths(self, paths, *, force_preview=False, files_only=False):
        if self._is_closing():
            return
        if not paths:
            if self._auto_exit:
                self.Close()
            return
        if self._worker_thread is not None:
            self.show_infobar(_('An operation is already running.'))
            return
        if self._loader_thread is not None:
            self.show_infobar(_('Loading native cleaners\u2026'),
                              wx.ICON_INFORMATION)
            if self._auto_exit:
                self.Close()
            return
        # Resolve settings before registering a cleaner, even in expert mode.
        if not self._resolve_settings_read_error():
            if self._auto_exit:
                self.Close()
            return
        # The modal dialog can dispatch other pending events.
        if (self._is_closing() or self._worker_thread is not None
                or self._loader_thread is not None):
            return
        # Register a transient cleaner; the GTK UI uses the same hook.
        backends['_gui'] = Cleaner.create_simple_cleaner(
            paths, files_only=files_only)
        self._start_worker(
            really_delete=not (
                force_preview or self._delete_confirmation_required()),
            operations={'_gui': ['files']})

    def _review_shred(self, worker):
        """Only a successful preview can lead to a confirmed shred."""
        if self._is_closing():
            return
        approved = False
        try:
            if worker.total_errors or (self._worker_thread is not None
                                       and self._worker_thread.ui_errors):
                self.show_infobar(
                    _("Could not preview all files. See the log for details."),
                    wx.ICON_ERROR)
            elif not worker.is_aborted and worker.total_deleted and self._rows:
                with _ShredDialog(self, self._rows, worker.total_deleted) as dlg:
                    approved = dlg.ShowModal() == wx.ID_OK
                    if approved and dlg.confirm is not None:
                        options.set('delete_confirmation',
                                    dlg.confirm.GetValue())
                    if not approved:
                        message = _('Shredding cancelled.')
                        self.SetStatusText(message)
                        self._outcome = {
                            'kicker': _('Shred'), 'title': message,
                            'summary': _('Nothing deleted.'),
                            'files': True, 'errors': False}
        finally:
            if not approved:
                self._finish_worker()
                if self._auto_exit:
                    self.Close()
        if approved:
            self._worker_thread = None
            self._start_worker(True, worker.operations)

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------
    def _on_preferences(self, _evt):
        self._show_preferences()

    def _show_preferences(self, page=None):
        """Show the preferences dialog, optionally at a page such as
        ``'cookies'`` or ``'custom'``."""
        # The worker reads preferences during the operation, and its
        # completion callback can close the frame.
        if self._worker_thread is not None:
            self.show_infobar(_('An operation is already running.'))
            return
        self._dismiss_protection_notice()
        self._pending_warnings.clear()
        self._refresh_overview()
        dlg = PreferencesDialog(
            self, page, cleaner_load_status=self._cleaner_load_status)
        self._preferences_dialog = dlg
        try:
            while dlg.ShowModal() == wx.ID_OK:
                if dlg.commit() is not None:
                    break
            if dlg.preview_changed or dlg.refresh_operations:
                self._invalidate_preview(_('Settings changed. Preview again.'))
                self._selection_changed()
            refresh_operations = dlg.refresh_operations
        finally:
            self._preferences_dialog = None
            dlg.Destroy()
        if refresh_operations:
            self._reload_cleaners()

    def _reload_cleaners(self):
        """Reload the cleaners so their names use the new language.

        Mirrors ``GuiWindow.GUI.cb_refresh_operations``.  Skipped
        while cleaners are loading or a preview/clean is running,
        because registration replaces ``backends``; the restart notice
        shown by the dialog covers that case.
        """
        if self._loader_thread is not None:
            return
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._load_cleaners()
