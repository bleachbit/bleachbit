# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

import contextlib

from bleachbit import GuiBasic
from bleachbit.Cleaner import backends
from bleachbit.GUI import logger
from bleachbit.GtkShim import GObject, Gtk
from bleachbit.Language import get_text as _
from bleachbit.Options import options


def _find_row(model, row, cleaner_id, option_id=None):
    """Return an iter for the row, by its ids if the tree was rebuilt"""
    if row.valid():
        return model.get_iter(row.get_path())
    for cleaner in model:
        if cleaner[2] != cleaner_id:
            continue
        if option_id is None:
            return cleaner.iter
        for option in cleaner.iterchildren():
            if option[2] == option_id:
                return option.iter
    return None


class TreeDisplayModel:
    """Displays the info model in a view"""

    def make_view(self, model, parent, context_menu_event):
        """Create and return a TreeView object"""
        self.view = Gtk.TreeView.new_with_model(model)

        # hide headers
        # These commits disabled the header: 5d0b5b7ab,49ad443.
        self.view.set_headers_visible(False)

        # listen for right click (context menu)
        self.view.connect("button_press_event", context_menu_event)

        # first column: cleaner name
        renderer_name = Gtk.CellRendererText()
        # TRANSLATORS: Column header for the cleaner name.
        # Used in the tree view on the main screen.
        # 'Name' is a noun.
        column_name = Gtk.TreeViewColumn(_("Name"), renderer_name)
        if self.view.get_direction() == Gtk.TextDirection.RTL:
            column_name.set_cell_data_func(
                renderer_name, self._render_rtl_name)
        else:
            column_name.add_attribute(renderer_name, "text", 0)
        self.view.append_column(column_name)
        self.view.set_search_column(0)

        # second column: alert icon
        renderer_alert = Gtk.CellRendererPixbuf()
        column_alert = Gtk.TreeViewColumn("", renderer_alert)
        column_alert.add_attribute(renderer_alert, "icon-name", 4)
        self.view.append_column(column_alert)

        # third column: checkbox
        renderer_active = Gtk.CellRendererToggle()
        renderer_active.set_property('activatable', True)
        renderer_active.connect('toggled', self.col1_toggled_cb, model, parent)
        # TRANSLATORS: Column header indicating whether the cleaner is active/enabled.
        # Used in the tree view on the main screen.
        column_active = Gtk.TreeViewColumn(_("Active"), renderer_active)
        column_active.add_attribute(renderer_active, "active", 1)
        self.view.append_column(column_active)

        # fourth column: size
        renderer_size = Gtk.CellRendererText()
        renderer_size.set_alignment(1.0, 0.0)
        # TRANSLATORS: Column header for the size of the cleaner.
        # Used in the tree view on the main screen.
        # 'Size' is a noun and refers to the amount of space that the cleaner
        # would clean (preview mode) or did clean (cleaning mode).
        column_size = Gtk.TreeViewColumn(_("Size"), renderer_size, text=3)
        column_size.set_alignment(1.0)
        self.view.append_column(column_size)

        # finish
        self.view.expand_all()
        return self.view

    @staticmethod
    def _render_rtl_name(_column, renderer, model, row, _user_data=None):
        """Keep leading dots with LTR names in the RTL cleaner tree."""
        name = model.get_value(row, 0)
        if name and name.startswith('.'):
            # A left-to-right mark keeps the dot before the filename.
            name = '\u200e' + name
        renderer.set_property('text', name)

    def set_cleaner(self, path, model, parent_window, value):
        """Activate or deactivate option of cleaner."""
        assert isinstance(value, bool)
        assert isinstance(model, Gtk.TreeStore)
        cleaner_id = None
        option_id = None
        i = path
        if isinstance(i, str):
            # type is either str or gtk.TreeIter
            i = model.get_iter(path)
        parent = model.iter_parent(i)
        if parent:
            # this is an option (child), not a cleaner (parent)
            cleaner_id = model[parent][2]
            option_id = model[path][2]
        if cleaner_id and value:
            # When enabling an option, present any warnings.
            # (When disabling an option, there is no need to present warnings.)
            warning = backends[cleaner_id].get_warning(option_id)
            if warning and not options.get('expert_mode'):
                if hasattr(parent_window, 'show_infobar'):
                    parent_window.show_infobar(
                        # TRANSLATORS: Warning shown in the infobar.
                        _("This option is protected. To bypass protection, enable expert mode."))
                # Show an alert icon by the option name.
                model[path][4] = "dialog-warning"
                return
            warning_key = 'cleaner:' + cleaner_id + ':' + option_id
            if warning and not options.get_warning_preference(warning_key):
                # TRANSLATORS: %(cleaner) may be Firefox, System, etc.
                # %(option) may be cache, logs, cookies, etc.
                option_name = _("%(cleaner)s - %(option)s") % {
                    'cleaner': model[parent][0],
                    'option': model[path][0],
                }
                row = Gtk.TreeRowReference.new(model, model.get_path(i))
                confirmed, remember_choice = GuiBasic.warning_confirm_dialog(
                    parent_window, option_name, warning)
                if not confirmed:
                    # user cancelled, so don't toggle option
                    return
                if remember_choice:
                    options.remember_warning_preference(warning_key)
                path = _find_row(model, row, cleaner_id, option_id)
                if path is None:
                    return
        model[path][1] = value
        model[path][4] = ""

    def col1_toggled_cb(self, cell, path, model, parent_window):
        """Callback for toggling cleaners"""
        # A reload during a warning dialog would empty backends mid-way
        hold_refresh = getattr(parent_window, 'hold_refresh',
                               contextlib.nullcontext)
        with hold_refresh():
            self._toggle(path, model, parent_window)

    def _toggle(self, path, model, parent_window):
        """Toggle a cleaner or option and its children or parent"""
        is_toggled_on = not model[path][1]  # Is the new state enabled?
        i = model.get_iter(path)
        parent = model.iter_parent(i)
        # The tree can re-sort or be rebuilt during a warning dialog
        row = Gtk.TreeRowReference.new(model, model.get_path(i))
        ids = (model[parent][2], model[i][2]) if parent else (model[i][2],)
        children = [(Gtk.TreeRowReference.new(model, child.path), child[2])
                    for child in model[i].iterchildren()]
        self.set_cleaner(path, model, parent_window, is_toggled_on)
        i = _find_row(model, row, *ids)
        if i is None:
            return
        parent = model.iter_parent(i)
        if parent and is_toggled_on and model[i][1]:
            # If child is enabled, then also enable the parent.
            model[parent][1] = True
        # If all siblings were toggled off, then also disable the parent.
        if parent and not is_toggled_on:
            sibling = model.iter_nth_child(parent, 0)
            any_sibling_enabled = False
            while sibling:
                if model[sibling][1]:
                    any_sibling_enabled = True
                sibling = model.iter_next(sibling)
            if not any_sibling_enabled:
                model[parent][1] = False
        # If toggled and has children, then do the same for each child.
        for child_row, option_id in children:
            child = _find_row(model, child_row, ids[0], option_id)
            if child is not None:
                self.set_cleaner(child, model, parent_window, is_toggled_on)
        # If the parent was just enabled but all children were blocked
        # by expert mode, leave the parent unchecked.
        if not parent and is_toggled_on:
            i = _find_row(model, row, *ids)
            if i is None:
                return
            child = model.iter_children(i)
            any_child_enabled = False
            while child:
                if model[child][1]:
                    any_child_enabled = True
                child = model.iter_next(child)
            if not any_child_enabled:
                model[i][1] = False


class TreeInfoModel:
    """Model holds information to be displayed in the tree view"""

    def __init__(self):
        self.tree_store = Gtk.TreeStore(
            GObject.TYPE_STRING, GObject.TYPE_BOOLEAN, GObject.TYPE_PYOBJECT, GObject.TYPE_STRING, GObject.TYPE_STRING)
        if not self.tree_store:
            raise RuntimeError("cannot create tree store")
        self.row_changed_handler_id = None
        self.tree_store.set_sort_func(3, self.sort_func)
        self.refresh_rows()

    def get_model(self):
        """Return the tree store"""
        return self.tree_store

    def on_row_changed(self, __treemodel, path, __iter):
        """Event handler for when a row changes"""
        parent = self.tree_store[path[0]][2]
        child = None
        if len(path) == 2:
            child = self.tree_store[path][2]
        value = self.tree_store[path][1]
        options.set_tree(parent, child, value)

    def refresh_rows(self):
        """Clear rows (cleaners) and add them fresh"""
        if self.row_changed_handler_id:
            self.tree_store.disconnect(self.row_changed_handler_id)
        # A sorted store walks the siblings on every append, so sort once
        self.tree_store.set_sort_column_id(
            Gtk.TREE_SORTABLE_UNSORTED_SORT_COLUMN_ID, Gtk.SortType.ASCENDING)
        self.tree_store.clear()
        hidden_cleaners = []
        auto_hide_enabled = options.get('auto_hide')
        for key in sorted(backends):
            backend = backends[key]
            cleaner_options = list(backend.get_options())
            if not cleaner_options:
                # localizations has no options, so it should be hidden
                # https://github.com/az0/bleachbit/issues/110
                continue
            c_name = backend.get_name()
            c_id = backend.get_id()
            c_value = options.get_tree(c_id, None)
            if not c_value and auto_hide_enabled and backend.auto_hide():
                if not c_id:
                    logger.error("backends[%s].c_id is missing", key)
                    continue
                hidden_cleaners.append(c_id)
                continue
            parent = self.tree_store.append(
                None, (c_name, c_value, c_id, "", ""))
            for (o_id, o_name) in cleaner_options:
                o_value = options.get_tree(c_id, o_id)
                if not isinstance(o_name, str):
                    logger.error("Invalid option name type for %s.%s: expected str, got %s: %s",
                                 c_id, o_id, type(o_name).__name__, o_name)
                    continue
                if not isinstance(o_id, str):
                    logger.error("Invalid option id type for %s: expected str, got %s: %s",
                                 c_id, type(o_id).__name__, o_id)
                    continue
                self.tree_store.append(parent, (o_name, o_value, o_id, "", ""))
        if hidden_cleaners:
            logger.debug("automatically hid %d cleaners: %s", len(
                hidden_cleaners), ', '.join(hidden_cleaners))
        self.tree_store.set_sort_column_id(3, Gtk.SortType.ASCENDING)
        self.row_changed_handler_id = self.tree_store.connect("row-changed",
                                                              self.on_row_changed)

    def sort_func(self, model, iter1, iter2, _user_data):
        """Sort the tree by the id

        Index 0 is the display name
        Index 2 is the ID (e.g., cookies, vacuum).

        Sorting by ID is functionally important, so that vacuuming is done
        last, even for other languages. See https://github.com/bleachbit/bleachbit/issues/441
        """
        # model[iter][2] would build a TreeModelRow per comparison
        value1 = model.get_value(iter1, 2).lower()
        value2 = model.get_value(iter2, 2).lower()
        if value1 == value2:
            return 0
        if value1 > value2:
            return 1
        return -1
