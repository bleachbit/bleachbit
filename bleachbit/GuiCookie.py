# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

# standard library
import json
import logging
import os
import threading
import time

# third party
from bleachbit.GtkShim import GLib, Gtk

# local import
import bleachbit
from bleachbit import General
from bleachbit.Constant import URL_COOKIE_MGR
from bleachbit.Cookie import list_unique_cookies, load_keep_list, COOKIE_KEEP_LIST_FILENAME
from bleachbit.FileUtilities import _open_nofollow_fd
from bleachbit.GuiBasic import message_dialog, open_url
from bleachbit.Language import get_text as _, nget_text as _n
from bleachbit.Options import _check_config_path, _open_config_write

logger = logging.getLogger(__name__)


COOKIE_DISCOVERY_WARN_THRESHOLD = 15.0  # seconds
COOKIE_DISCOVERY_DEBUG_THRESHOLD = 5.0  # seconds


class _CookieFilter:
    """Visible func for the cookie list, holding no reference to the pane

    GTK keeps the visible func where gc cannot see it, so a pane method
    there would keep every closed pane alive.
    """

    def __init__(self):
        self.search_text = ''
        self.selected_only = False

    def __call__(self, model, tree_iter, _data):
        if self.search_text and self.search_text not in model[tree_iter][1].lower():
            return False
        if self.selected_only:
            return bool(model[tree_iter][0])
        return True


def _open_keep_list(path, create):
    """Open the keep list for writing, exclusively when creating it"""
    if create:
        _check_config_path(path)
        # A hard link raced in is refused, not truncated and given to the user
        return open(path, 'x', encoding='utf-8', opener=_open_nofollow_fd)
    return _open_config_write(path, encoding='utf-8', errors=None)


def _mark_destroyed(pane):
    pane._destroyed = True  # pylint: disable=protected-access


class CookieManagerPane(Gtk.Box):
    """Widget for managing cookies to keep when cleaning."""

    def __init__(self, bottom_widget=None):
        Gtk.Box.__init__(
            self, orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._destroyed = False
        self.connect('destroy', _mark_destroyed)

        # Instructions label
        instructions = Gtk.Label()
        instructions.set_markup(
            # TRANSLATORS: Instruction label in the manage cookies dialog.
            "<b>" + _("Select the cookies to keep when cleaning cookies across browsers.") + "</b>")
        instructions.set_line_wrap(True)
        instructions.set_xalign(0)
        self.pack_start(instructions, False, False, 0)

        # Notice about supported cookie types
        notice_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        notice_label = Gtk.Label()
        notice_label.set_markup(
            # TRANSLATORS: This is a notice in the cookie manager about supported
            # cookie types. The hyperlink points to the documentation website.
            # Cookies refer to standard HTTP cookies.
            # Site data includes LocalStorage, IndexedDB, and other website storage.
            _("Only cookies are preserved. Site data is always deleted. "
              "<a href='{url}'>Learn more</a>").format(
                url=URL_COOKIE_MGR))
        notice_label.set_line_wrap(True)
        notice_label.set_xalign(0)
        notice_label.connect("activate-link", self.on_activate_link)
        notice_box.pack_start(notice_label, False, False, 0)
        self.pack_start(notice_box, False, False, 0)

        # Search box
        search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.pack_start(search_box, False, False, 0)

        # TRANSLATORS: Label for the search entry in the manage cookies dialog.
        search_label = Gtk.Label(label=_("Search:"))
        search_box.pack_start(search_label, False, False, 0)

        self.search_entry = Gtk.Entry()
        # TRANSLATORS: Placeholder text in the search entry in the manage cookies dialog.
        # 'Filter' is a verb meaning to narrow down the list by typing.
        self.search_entry.set_placeholder_text(_("Filter cookies..."))
        self.search_entry.connect("changed", self.on_search_changed)
        search_box.pack_start(self.search_entry, True, True, 0)

        # TRANSLATORS: Toggle button label in the manage cookies dialog.
        # "Show" is a command (imperative).
        # 'Selected' refers to selected cookies (the noun "cookies" is implied).
        self.selected_toggle = Gtk.ToggleButton(label=_("Show Selected"))
        self.selected_toggle.set_tooltip_text(
            # TRANSLATORS: Tooltip for the "Show Selected" toggle button.
            _("Only show cookies that are currently selected"))
        self.selected_toggle.connect("toggled", self.on_selected_toggle)
        search_box.pack_start(self.selected_toggle, False, False, 0)

        # Create scrollable window for cookie list
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
        self.pack_start(scrolled, True, True, 0)

        self.keep_list_path = os.path.join(
            bleachbit.options_dir, COOKIE_KEEP_LIST_FILENAME)
        try:
            self.saved_domains = load_keep_list()
        except (OSError, ValueError) as exc:
            # Start empty, so the next save replaces the unreadable file.
            logger.error("Failed to load cookie keep list %s: %s",
                         self.keep_list_path, exc)
            self.saved_domains = set()
            error_label = Gtk.Label(label=_(
                # TRANSLATORS: Warning in the manage cookies dialog when the
                # saved list is damaged or cannot be opened. Selected cookies
                # are kept, not deleted. Changing the selection replaces the list.
                "The list of cookies to keep could not be read, so cookies "
                "will not be deleted. Change the selection to save a new list."))
            error_label.set_line_wrap(True)
            error_label.set_xalign(0)
            self.pack_start(error_label, False, False, 0)
        self._is_loading = False

        # Create cookie list store: checkbox, domain
        self.cookie_store = Gtk.ListStore(bool, str)

        # Create filter for the list store
        self.cookie_filter = self.cookie_store.filter_new()
        self._filter = _CookieFilter()
        self.cookie_filter.set_visible_func(self._filter)

        # Create the TreeView
        self.treeview = Gtk.TreeView(model=self.cookie_filter)

        # Create columns
        renderer_toggle = Gtk.CellRendererToggle()
        renderer_toggle.connect("toggled", self.on_cell_toggled)
        column_toggle = Gtk.TreeViewColumn("", renderer_toggle, active=0)
        self.treeview.append_column(column_toggle)

        renderer_text = Gtk.CellRendererText()
        # TRANSLATORS: Column header in the manage cookies dialog.
        # 'Host' is a noun meaning the website hostname (domain name) of the cookie.
        column_domain = Gtk.TreeViewColumn(_("Host"), renderer_text, text=1)
        # Not sortable: a TreeModelFilter cannot sort, and rows are added sorted.
        column_domain.set_resizable(True)
        column_domain.set_expand(True)
        self.treeview.append_column(column_domain)

        scrolled.add(self.treeview)

        # Button box
        button_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        button_box.set_halign(Gtk.Align.END)
        self.pack_start(button_box, False, False, 0)

        # Stat label
        self.stat_label = Gtk.Label()
        self.update_stat_label()
        button_box.pack_start(self.stat_label, True, True, 0)

        # Select all / Deselect all buttons
        # TRANSLATORS: Button label in the manage cookies dialog.
        self.select_all_btn = Gtk.Button.new_with_label(_("Select All"))
        self.select_all_btn.connect("clicked", self.on_select_all_clicked)
        button_box.pack_start(self.select_all_btn, False, False, 0)

        # TRANSLATORS: Button label in the manage cookies dialog.
        self.deselect_all_btn = Gtk.Button.new_with_label(_("Deselect All"))
        self.deselect_all_btn.connect("clicked", self.on_deselect_all_clicked)
        button_box.pack_start(self.deselect_all_btn, False, False, 0)

        if bottom_widget is not None:
            self.pack_start(bottom_widget, False, False, 0)

        self._populate_cookie_store()

    def save_changes(self):
        """Save choices to a JSON file."""
        keep_list = sorted(self._iter_selected_domains())

        try:
            mkfile = not os.path.exists(self.keep_list_path)
            with _open_keep_list(self.keep_list_path, mkfile) as f:
                json.dump(keep_list, f, indent=2)
                if mkfile and General.sudo_mode():
                    General.chownself(self.keep_list_path, f.fileno())
            self.saved_domains = set(keep_list)
            return True
        except OSError as exc:
            logger.error("Failed to save cookie keep list %s: %s",
                         self.keep_list_path, exc)
            return False

    def _save_selection(self):
        """Save the choices, or go back to the saved ones and tell the user"""
        saved = self.save_changes()
        if not saved:
            for row in self.cookie_store:
                row[0] = row[1] in self.saved_domains
        self.update_stat_label()
        if not saved:
            # TRANSLATORS: Error message in the manage cookies dialog. The log
            # is the text in the main window.
            message_dialog(self.get_toplevel(),
                           _("The list of cookies to keep could not be saved, "
                             "so the change was undone. See the log for the reason."))

    def on_activate_link(self, _label, url):
        """Open the documentation link after asking the user"""
        open_url(url, parent_window=self.get_toplevel(), prompt=True)
        # Otherwise GTK opens the link too, even after Cancel
        return True

    def update_stat_label(self):
        """Update the stat label: how many selected"""
        total = len(self.cookie_store)
        selected = sum(1 for row in self.cookie_store if row[0])
        visible = sum(1 for _row in self.cookie_filter)
        if visible < total:
            self.stat_label.set_text(
                # TRANSLATORS: %(selected)d is the count of selected cookies,
                # %(total)d is the total count, %(visible)d is the visible count
                _n("%(selected)d of %(total)d cookie kept (%(visible)d visible)",
                   "%(selected)d of %(total)d cookies kept (%(visible)d visible)",
                   selected) % {'selected': selected, 'total': total, 'visible': visible})
        else:
            self.stat_label.set_text(
                # TRANSLATORS: %(selected)d is the count of selected cookies,
                # %(total)d is the total count
                _n("%(selected)d of %(total)d cookie kept",
                   "%(selected)d of %(total)d cookies kept",
                   selected) % {'selected': selected, 'total': total})

    def on_cell_toggled(self, _widget, path):
        """Toggle the checkbox in the child model"""
        # Convert path from filter model to child model
        filter_path = Gtk.TreePath.new_from_string(path)
        child_path = self.cookie_filter.convert_path_to_child_path(filter_path)

        # Toggle the checkbox in the child model
        self.cookie_store[child_path][0] = not self.cookie_store[child_path][0]
        self._save_selection()

    def on_select_all_clicked(self, _widget):
        """Select all cookies"""
        if self._is_loading:
            return
        self._set_filtered_selection(True)
        self._save_selection()

    def on_deselect_all_clicked(self, _widget):
        """Deselect all cookies"""
        if self._is_loading:
            return
        self._set_filtered_selection(False)
        self._save_selection()

    def _set_filtered_selection(self, is_selected):
        """Set selection state only for rows visible in the current filter."""
        # Collect paths first to prevent iterator invalidation when rows disappear
        # from the filter (e.g., deselecting while 'Show Selected' is active).
        paths = []
        tree_iter = self.cookie_filter.get_iter_first()
        while tree_iter:
            child_iter = self.cookie_filter.convert_iter_to_child_iter(
                tree_iter)
            if child_iter:
                paths.append(self.cookie_store.get_path(child_iter))
            tree_iter = self.cookie_filter.iter_next(tree_iter)

        for path in paths:
            self.cookie_store[path][0] = is_selected

    def on_selected_toggle(self, widget):
        """Toggle whether only selected cookies should be visible."""
        self._filter.selected_only = widget.get_active()
        self.cookie_filter.refilter()
        self.update_stat_label()

    def on_search_changed(self, _widget):
        """Called when the search text changes"""
        self._filter.search_text = self.search_entry.get_text().lower()
        self.cookie_filter.refilter()
        self.update_stat_label()

    def _populate_cookie_store(self):
        """Populate the list store with discovered and saved cookie hosts."""
        self._is_loading = True
        self._spinner = Gtk.Spinner()
        self._spinner.set_size_request(24, 24)
        self._spinner.start()
        # Insert spinner row placeholder so the button_box area is not empty
        # while loading; we embed the spinner above the treeview instead.
        self.treeview.set_sensitive(False)
        self.select_all_btn.set_sensitive(False)
        self.deselect_all_btn.set_sensitive(False)
        # Find the scrolled window's parent vbox and insert a spinner overlay
        scrolled = self.treeview.get_parent()
        vbox = scrolled.get_parent()
        spinner_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        spinner_box.set_halign(Gtk.Align.CENTER)
        spinner_box.pack_start(self._spinner, False, False, 0)
        # TRANSLATORS: Status message shown while the cookie list is loading
        # in the cookie manager dialog window.
        # "Loading" is a present participle (ongoing action).
        # To indicate an ongoing operation, include the ellipsis as literal
        # Unicode (…) or as Unicode escape (\u2026).
        self._loading_label = Gtk.Label(label=_("Loading cookies\u2026"))
        spinner_box.pack_start(self._loading_label, False, False, 0)
        vbox.pack_start(spinner_box, False, False, 0)
        vbox.reorder_child(spinner_box, vbox.get_children().index(scrolled))
        self._spinner_box = spinner_box
        self.show_all()

        def _worker():
            start = time.monotonic()
            discovered = []
            try:
                discovered = list_unique_cookies()
            except Exception as exc:  # pragma: no cover - defensive logging
                # Anything else would leave the page loading forever.
                logger.error("Failed to enumerate cookies: %s", exc)
            duration = time.monotonic() - start
            if duration >= COOKIE_DISCOVERY_WARN_THRESHOLD:
                logger.warning("Enumerating cookie hosts took %.2fs", duration)
            elif duration >= COOKIE_DISCOVERY_DEBUG_THRESHOLD:
                logger.debug("Enumerating cookie hosts took %.2fs", duration)
            GLib.idle_add(self._finish_populate, discovered)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

    def _finish_populate(self, discovered):
        """Called on the GTK main thread after cookie discovery finishes."""
        # Preferences was closed while discovery ran
        if self._destroyed:
            return False
        self._is_loading = False
        self._spinner.stop()
        self._spinner_box.destroy()
        self.treeview.set_sensitive(True)
        self.select_all_btn.set_sensitive(True)
        self.deselect_all_btn.set_sensitive(True)

        # Normalize like load_keep_list() so a saved '.example.com' still
        # matches its row.
        all_hosts = {h.strip().lstrip('.').lower() for h in discovered if h}
        all_hosts.update(self.saved_domains)
        sorted_hosts = sorted(all_hosts, key=lambda host: host.lower())

        for host in sorted_hosts:
            is_saved = host in self.saved_domains
            self.cookie_store.append([is_saved, host])

        self.update_stat_label()
        return False

    def _iter_selected_domains(self):
        """Yield domain names for all selected (checked) cookies."""
        for row in self.cookie_store:
            if row[0]:
                yield row[1]
