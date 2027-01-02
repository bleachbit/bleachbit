# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Check local CleanerML files as a security measure
"""

# standard imports
import hashlib
import logging
import os
import sys

# first party imports
from bleachbit.Language import get_text as _, pget_text as _p
from bleachbit.CleanerML import list_cleanerml_files
from bleachbit.Options import _check_config_path, options


logger = logging.getLogger(__name__)

KNOWN = 1
CHANGED = 2
NEW = 3


def cleaner_change_dialog(changes, parent):
    """Present a dialog regarding the change of cleaner definitions

    Return the paths the user deleted.
    """

    def toggled(_cell, path, model):
        """Callback for clicking the checkbox"""
        __iter = model.get_iter_from_string(path)
        value = not model.get_value(__iter, 0)
        model.set(__iter, 0, value)

    # TODO: move to GuiBasic
    from bleachbit.GtkShim import Gtk, GObject
    from bleachbit.GuiUtil import load_icon_or_fallback

    dialog = Gtk.Dialog(title=_("Security warning"),
                        transient_for=parent,
                        modal=True, destroy_with_parent=True)
    dialog.set_default_size(600, 500)

    # create warning
    warnbox = Gtk.Box()
    image = load_icon_or_fallback("dialog-warning", Gtk.IconSize.DIALOG)
    warnbox.pack_start(image, False, True, 0)

    # TRANSLATORS: Cleaner definitions are XML data files that define
    # which files will be cleaned.
    label = Gtk.Label(
        label=_("These cleaner definitions are new or have changed. Malicious definitions can damage your system. If you do not trust these changes, delete the files or quit."))
    label.set_line_wrap(True)
    warnbox.pack_start(label, True, True, 0)
    dialog.vbox.pack_start(warnbox, False, True, 0)

    # create tree view
    liststore = Gtk.ListStore(GObject.TYPE_BOOLEAN, GObject.TYPE_STRING)
    treeview = Gtk.TreeView(model=liststore)

    renderer0 = Gtk.CellRendererToggle()
    renderer0.set_property('activatable', True)
    renderer0.connect('toggled', toggled, liststore)
    # TRANSLATORS: This is the column label (header) in the tree view for the
    # security dialog
    treeview.append_column(
        Gtk.TreeViewColumn(_p('column_label', 'Delete'), renderer0, active=0))
    renderer1 = Gtk.CellRendererText()
    # TRANSLATORS: This is the column label (header) in the tree view for the
    # security dialog
    treeview.append_column(
        Gtk.TreeViewColumn(_p('column_label', 'Filename'), renderer1, text=1))

    # populate tree view
    for change in changes:
        liststore.append([False, change[0]])

    # populate dialog with widgets
    scrolled_window = Gtk.ScrolledWindow()
    scrolled_window.add(treeview)
    dialog.vbox.pack_start(scrolled_window, True, True, 0)

    dialog.add_button(Gtk.STOCK_OK, Gtk.ResponseType.ACCEPT)
    dialog.add_button(Gtk.STOCK_QUIT, Gtk.ResponseType.CLOSE)

    # run dialog
    dialog.show_all()
    # A delete that fails propagates, so the caller skips the local
    # cleaners; close the dialog either way.
    delete = []
    try:
        while True:
            if Gtk.ResponseType.ACCEPT != dialog.run():
                sys.exit(0)
            delete = []
            for row in liststore:
                b = row[0]
                path = row[1]
                if b:
                    delete.append(path)
            if not delete:
                # no files selected to delete
                break
            from . import GuiBasic
            if not GuiBasic.delete_confirmation_dialog(parent, mention_preview=False):
                # confirmation not accepted, so do not delete files
                continue
            for path in delete:
                logger.info("deleting unrecognized CleanerML '%s'", path)
                # As root the directory may be a user's. A refusal must not
                # end up trusting the file.
                _check_config_path(path)
                try:
                    os.remove(path)
                except FileNotFoundError:
                    # Deleted by hand, or listed twice when the personal and
                    # local cleaner directories are the same (portable)
                    pass
            break
    finally:
        dialog.destroy()
    return delete


def hashdigest(string):
    """Return hex digest of hash for a string"""
    if isinstance(string, str):
        string = string.encode()
    return hashlib.sha512(string).hexdigest()


class RecognizeCleanerML:

    """Check local CleanerML files as a security measure"""

    def __init__(self, parent_window=None):
        self.parent_window = parent_window
        self.salt = options.get('hashsalt')
        if self.salt is None:
            self.salt = hashdigest(os.urandom(512))
            options.set('hashsalt', self.salt)
        self.__scan()

    def __recognized(self, pathname):
        """Is pathname recognized?"""
        # __init__ should set the salt.
        if not self.salt:
            raise RuntimeError('salt is not set')
        try:
            with open(pathname, 'rb') as f:
                body = f.read()
        except OSError:  # The file is locked, what to do next?
            return NEW, hashdigest(b"")
        new_hash = hashdigest(str.encode(self.salt, encoding='utf-8') + body)
        known_hash = options.get_hashpath(pathname)
        if known_hash is None:
            return NEW, new_hash
        if new_hash == known_hash:
            return KNOWN, new_hash
        return CHANGED, new_hash

    def __scan(self):
        """Look for files and act accordingly"""
        changes = []
        for pathname in sorted(list_cleanerml_files(local_only=True)):
            pathname = os.path.abspath(pathname)
            (status, myhash) = self.__recognized(pathname)
            if status in (NEW, CHANGED):
                changes.append([pathname, status, myhash])
        if changes:
            deleted = cleaner_change_dialog(changes, self.parent_window) or ()
            for change in changes:
                pathname = change[0]
                if pathname in deleted:
                    # Not a file put back under this name since
                    continue
                myhash = change[2]
                logger.info("remembering CleanerML file '%s'", pathname)
                if os.path.exists(pathname):
                    options.set_hashpath(pathname, myhash)
