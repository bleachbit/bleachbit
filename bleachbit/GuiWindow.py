# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

import contextlib
import itertools
import logging
import os
import sys
import threading
import time
import xml.etree.ElementTree as ET

import bleachbit
from bleachbit import APP_NAME, Bootstrap, Cleaner, FileUtilities, GuiBasic, Language, SystemInformation, appicon_path, windows10_theme_path, IS_MAC, IS_WINDOWS
from bleachbit.Cleaner import backends, register_cleaners
from bleachbit.Constant import requires_expert_mode
from bleachbit.GUI import logger
from bleachbit.General import sanitize_surrogates
from bleachbit.GtkShim import GLib, Gdk, Gio, Gtk, require_gtk
from bleachbit.GuiInfoBar import InfoBarMixin
from bleachbit.GuiStartup import get_startup_messages
from bleachbit.GuiTreeModels import TreeDisplayModel, TreeInfoModel
from bleachbit.GuiUtil import (clear_clipboard, detect_dark_background, fit_geometry, get_font_size_from_name,
                               get_window_info, notify, rescale_geometry, resolve_icon_name, threaded)
from bleachbit.Language import get_text as _
from bleachbit.Options import options
from bleachbit.Wipe import detect_orphaned_wipe_files

if IS_WINDOWS:
    from bleachbit import Windows

# Ensure GTK is available for this GUI module
require_gtk()

bleachbit.log_startup_time('GuiWindow imported')


def _iter_rows(model, parent=None):
    """Yield the tree iter of each row under parent, or of each top-level row"""
    if parent is None:
        tree_iter = model.get_iter_first()
    else:
        tree_iter = model.iter_children(parent)
    while tree_iter:
        yield tree_iter
        tree_iter = model.iter_next(tree_iter)


class GUI(InfoBarMixin, Gtk.ApplicationWindow):
    """The main application GUI"""
    _destroyed = False
    _style_provider = None
    _style_provider_regular = None
    _style_provider_dark = None
    _error_tag_color = None
    _showed_startup_messages = False
    _scroll_pending = False
    _scroll_again = False
    _register_generation = 0
    _app_menu_generation = None
    _quit_after_worker = False
    _refresh_pending = False
    _maximize_pending = False
    _geometry_ready = False
    _restore_size = None
    _restore_size_retried = False
    _maximize_deadline = 0.0
    _refresh_holds = 0
    _clearing_clipboard = False
    _worker_run = None
    _worker_source = None
    # Text appended during a worker step, inserted when the step ends
    _text_batch = None
    recognized_cleanerml = False

    def __init__(self, auto_exit, *args, **kwargs):
        super().__init__(*args, **kwargs)
        bleachbit.log_startup_time('window created')

        self._show_splash_screen()
        bleachbit.log_startup_time('splash checked')

        self._auto_exit = auto_exit
        self._gui_cleaner_cleanup_pending = None

        self.set_property('name', APP_NAME)
        self.set_property('role', APP_NAME)
        # Before populate_window(): its show_all() reads the geometry
        invalid = options.remove_invalid_values()
        if invalid:
            # Goes to the delayed log, shown in the window below
            logger.error(
                # TRANSLATORS: Error message shown in the log on the main window.
                # %(file)s is the configuration file path. %(options)s is a
                # comma-separated list of setting names, not their invalid values.
                # Do not translate variables.
                _('Removed invalid values from the configuration file %(file)s: %(options)s'),
                {'file': bleachbit.options_file, 'options': ', '.join(invalid)})
        self.populate_window()

        # Redirect logging to the GUI.
        bb_logger = logging.getLogger('bleachbit')
        from bleachbit.Log import GtkLoggerHandler
        self.gtklog = GtkLoggerHandler(self.append_text)
        bb_logger.addHandler(self.gtklog)

        # process any delayed logs
        from bleachbit.Log import DelayLog
        if isinstance(sys.stderr, DelayLog):
            for msg in sys.stderr.read():
                self.append_text(msg)
            # if stderr was redirected - keep redirecting it
            sys.stderr = self.gtklog

        GLib.idle_add(self.cb_refresh_operations)

        # Close the application when user presses CTRL+Q or CTRL+W.
        accel = Gtk.AccelGroup()
        self.add_accel_group(accel)
        key, mod = Gtk.accelerator_parse("<Control>Q")
        accel.connect(key, mod, Gtk.AccelFlags.VISIBLE, self.on_quit)
        key, mod = Gtk.accelerator_parse("<Control>W")
        accel.connect(key, mod, Gtk.AccelFlags.VISIBLE, self.on_quit)
        if IS_MAC:
            # Gtk.AccelGroup does not reliably fire for Cmd+Q on this
            # GTK/Quartz build (the key-press-event carries the correct
            # META_MASK|MOD2_MASK combination, but the accelerator group
            # never activates), so handle it directly instead.
            mac_cmd_q_mods = Gdk.ModifierType.META_MASK | Gdk.ModifierType.MOD2_MASK

            def _on_mac_key_press(_widget, event):
                if event.keyval == Gdk.KEY_q and event.state & mac_cmd_q_mods == mac_cmd_q_mods:
                    self.on_quit(None)
                    return True
                return False
            self.connect("key-press-event", _on_mac_key_press)

        # Enable the user to change font size with keyboard or mouse.
        gtk_font_name = None
        try:
            gtk_font_name = Gtk.Settings.get_default().get_property('gtk-font-name')
        except TypeError as e:
            logger.debug("Error getting font name from GTK settings: %s", e)
        self.font_size = get_font_size_from_name(gtk_font_name) or 12
        self.default_font_size = self.font_size
        self.textview.connect("scroll-event", self.on_scroll_event)
        self.connect("key-press-event", self.on_key_press_event)
        self._font_css_provider = None
        if options.has_option("window_font_size"):
            self.set_font_size(absolute_size=options.get("window_font_size"))
        bleachbit.log_startup_time('window init done')

    def populate_window(self):
        """Create the main application window"""
        screen = self.get_screen()
        display = screen.get_display()
        monitor = display.get_primary_monitor()
        if monitor is None:
            # See https://github.com/bleachbit/bleachbit/issues/1793
            if display.get_n_monitors() > 0:
                monitor = display.get_monitor(0)
        if monitor is None:
            self.set_default_size(800, 600)
        else:
            geometry = monitor.get_geometry()
            self.set_default_size(min(geometry.width, 800),
                                  min(geometry.height, 600))
        self.set_position(Gtk.WindowPosition.CENTER)
        self.connect("configure-event", self.on_configure_event)
        self.connect("size-allocate", self.on_size_allocate)
        self.connect("window-state-event", self.on_window_state_event)
        self.connect("delete-event", self.on_delete_event)
        self.connect("destroy", self._mark_destroyed)
        self.connect("destroy", self.on_destroy)
        self.connect("show", self.on_show)

        if appicon_path and os.path.exists(appicon_path):
            self.set_icon_from_file(appicon_path)
        bleachbit.log_startup_time('icon set')

        # add headerbar
        self.headerbar = self.create_headerbar()
        self.set_titlebar(self.headerbar)
        bleachbit.log_startup_time('headerbar built')

        # split main window twice
        hbox = Gtk.Box(homogeneous=False)
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, homogeneous=False)
        self.add(vbox)

        # add InfoBar for non-blocking messages
        self._build_infobar(vbox)
        bleachbit.log_startup_time('infobar built')

        vbox.add(hbox)

        # add operations to left
        operations = self.create_operations_box()
        hbox.pack_start(operations, False, True, 0)
        bleachbit.log_startup_time('operations box built')

        # create the right side of the window
        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.progressbar = Gtk.ProgressBar()
        right_box.pack_start(self.progressbar, False, True, 0)

        # add output display on right
        self.textbuffer = Gtk.TextBuffer()
        swindow = Gtk.ScrolledWindow()
        swindow.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        swindow.set_property('expand', True)
        self.textview = Gtk.TextView.new_with_buffer(self.textbuffer)
        self.textview.set_editable(False)
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD)
        swindow.add(self.textview)
        right_box.add(swindow)
        hbox.add(right_box)

        # add markup tags
        tt = self.textbuffer.get_tag_table()

        style_operation = Gtk.TextTag.new('operation')
        style_operation.set_property('size-points', 14)
        style_operation.set_property('weight', 700)
        style_operation.set_property('pixels-above-lines', 10)
        style_operation.set_property('justification', Gtk.Justification.CENTER)
        tt.add(style_operation)

        style_description = Gtk.TextTag.new('description')
        style_description.set_property(
            'justification', Gtk.Justification.CENTER)
        tt.add(style_description)

        style_option_label = Gtk.TextTag.new('option_label')
        style_option_label.set_property('weight', 700)
        style_option_label.set_property('left-margin', 20)
        tt.add(style_option_label)

        style_operation = Gtk.TextTag.new('error')
        tt.add(style_operation)
        # This event fires when the theme changes, e.g., the system
        # theme changes or the application changes its style.
        self.textview.connect('style-updated', self._update_error_tag_color)
        self._update_error_tag_color()
        bleachbit.log_startup_time('text view built')

        self.status_bar = Gtk.Statusbar()
        vbox.add(self.status_bar)
        # setup drag&drop
        self.setup_drag_n_drop()
        bleachbit.log_startup_time('widgets built')
        # done
        self.show_all()
        self.progressbar.hide()
        self.infobar.hide()
        bleachbit.log_startup_time('window shown')

    def _update_error_tag_color(self, *_args):
        """Ensure error messages stay high contrast in current theme"""
        if not self.textbuffer:
            return

        tag_table = self.textbuffer.get_tag_table()
        if not tag_table:
            return

        error_tag = tag_table.lookup('error')
        if not error_tag:
            return

        light_theme_color = '#b00000'
        dark_theme_color = '#ff6b6b'
        dark_background = options.get('dark_mode')

        detected_dark = detect_dark_background(self.textview)
        if detected_dark is not None:
            dark_background = detected_dark

        chosen_color = dark_theme_color if dark_background else light_theme_color
        if self._error_tag_color is not None and not self._error_tag_color == chosen_color:
            logger.debug("Updating error tag color from %s to %s",
                         self._error_tag_color, chosen_color)
        error_tag.set_property('foreground', chosen_color)
        self._error_tag_color = chosen_color

    def _get_windows10_theme_css(self):
        """Load the Windows 10 theme CSS files (if not already loaded)"""
        if not IS_WINDOWS:
            return None

        if not options.get("win10_theme"):
            return None

        # Load regular theme CSS
        dark_mode = options.get('dark_mode')
        if not dark_mode:
            if not self._style_provider_regular:
                self._style_provider_regular = Gtk.CssProvider()
                regular_path = os.path.join(windows10_theme_path, 'gtk.css')
                logger.debug(
                    'Loading Windows 10 regular theme from: %s', regular_path)
                try:
                    self._style_provider_regular.load_from_path(regular_path)
                    logger.debug('Successfully loaded regular theme')
                except Exception as e:
                    logger.error(
                        'Failed to load Windows 10 regular theme: %s', e)
                    self._style_provider_regular = None
            return self._style_provider_regular

        # Load dark theme CSS
        if not self._style_provider_dark:
            self._style_provider_dark = Gtk.CssProvider()
            dark_path = os.path.join(windows10_theme_path, 'gtk-dark.css')
            logger.debug('Loading Windows 10 dark theme from: %s', dark_path)
            try:
                self._style_provider_dark.load_from_path(dark_path)
                logger.debug('Successfully loaded dark theme')
            except Exception as e:
                logger.error('Failed to load Windows 10 dark theme: %s', e)
                self._style_provider_dark = None
        return self._style_provider_dark

    def set_windows10_theme(self):
        """Apply or remove the Windows 10 theme based on current settings"""
        if not IS_WINDOWS:
            return

        # Get the screen - if not available yet (e.g., during __init__), return early
        screen = self.get_screen()
        if screen is None:
            logger.info(
                'Screen not available yet, deferring theme application')
            return

        # Remove the current style provider if it's active
        if self._style_provider is not None:
            Gtk.StyleContext.remove_provider_for_screen(
                screen, self._style_provider)
            self._style_provider = None

        # Apply the theme if the option is enabled
        if options.get("win10_theme"):
            self._style_provider = self._get_windows10_theme_css()

            if self._style_provider is not None:
                Gtk.StyleContext.add_provider_for_screen(
                    screen, self._style_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            else:
                logger.warning(
                    'Windows 10 theme style provider is None, cannot apply theme')
        else:
            logger.debug('Windows 10 theme disabled, using default theme')

    def _show_splash_screen(self):
        """Show the splash screen on Windows because startup may be slow"""
        if not IS_WINDOWS:
            return

        # Check if splash screen is forced via environment variable
        splash_delay = os.environ.get('BLEACHBIT_SPLASH_SCREEN_DELAY')
        if splash_delay is not None:
            # pylint: disable-next=possibly-used-before-assignment
            Windows.splash_thread.start()
            return

        # Only Pango's fontconfig backend builds the font cache on startup
        if os.environ.get('PANGOCAIRO_BACKEND') not in ('fc', 'fontconfig'):
            return

        font_conf_file = Windows.get_font_conf_file()
        if not os.path.exists(font_conf_file):
            logger.error('No fonts.conf file %s', font_conf_file)
            return

        has_cache = Windows.has_fontconfig_cache(font_conf_file)
        if not has_cache:
            Windows.splash_thread.start()

    def set_font_size(self, absolute_size=None, relative_size=None):
        """Set the font size of the entire application"""
        assert absolute_size is not None or relative_size is not None
        if absolute_size is None:
            absolute_size = self.font_size + relative_size
        absolute_size = max(5, min(25, absolute_size))
        self.font_size = absolute_size
        options.set("window_font_size", absolute_size)
        css = f"* {{ font-size: {absolute_size}pt; }}"
        provider = Gtk.CssProvider()
        provider.load_from_data(css.encode())

        # Remove any previous provider to avoid stacking rules.
        screen = self.get_screen()
        if self._font_css_provider is not None:
            Gtk.StyleContext.remove_provider_for_screen(
                screen, self._font_css_provider)

        # Add the new provider globally so it affects all widgets.
        Gtk.StyleContext.add_provider_for_screen(
            screen,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        self._font_css_provider = provider

    def on_key_press_event(self, _widget, event):
        """Handle key press events"""
        ctrl = event.state & Gdk.ModifierType.CONTROL_MASK

        if event.keyval == Gdk.KEY_F11 and not ctrl:
            is_fullscreen = self.get_window().get_state() & Gdk.WindowState.FULLSCREEN
            if is_fullscreen:
                self.unfullscreen()
            else:
                self.fullscreen()
            options.set("window_fullscreen", not is_fullscreen)
            return True
        if not ctrl:
            return False
        if event.keyval in (Gdk.KEY_plus, Gdk.KEY_KP_Add):
            self.set_font_size(relative_size=1)
            return True
        if event.keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self.set_font_size(relative_size=-1)
            return True
        if event.keyval == Gdk.KEY_0:
            self.set_font_size(absolute_size=self.default_font_size)
            return True

        return False

    def on_scroll_event(self, _widget, event):
        """Handle mouse scroll events

        The first smooth scroll event, whether up or down, has dy=0.
        """
        if not event.get_state() & Gdk.ModifierType.CONTROL_MASK:
            return False

        relative_size = 0
        if event.direction == Gdk.ScrollDirection.UP:
            logger.debug('scroll event ctrl + Gdk.ScrollDirection.UP')
            relative_size = 1
        elif event.direction == Gdk.ScrollDirection.DOWN:
            logger.debug('scroll event ctrl + Gdk.ScrollDirection.DOWN')
            relative_size = -1
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            try:
                finished, dx, dy = event.get_scroll_deltas()
            except TypeError as e:
                logger.warning("Could not unpack scroll deltas: %s", e)
                return False  # event not handled

            if dy < 0:
                relative_size = 1
            elif dy > 0:
                relative_size = -1
            else:
                logger.debug(
                    "Smooth scroll: finished=%s, dx=%s, dy=%s", finished, dx, dy)
        else:
            logger.debug(
                'scroll event ctrl + unknown direction %s', event.direction)

        if relative_size != 0:
            self.set_font_size(relative_size=relative_size)
            return True  # Event handled

        return False

    def on_quit(self, *_args):
        """Quit the application, used with CTRL+Q, CTRL+W, or Cmd+Q on macOS"""
        # Unlike closing via the window's own close button (which fires
        # delete-event -> on_delete_event() -> options.close()), calling
        # Gtk.main_quit() directly here never emits delete-event, so any
        # setting change still waiting on the delayed flush timer
        # (see Options.__schedule_flush) would otherwise be lost if the
        # process exits before that timer fires.
        self._save_window_geometry()
        options.commit()
        if Gtk.main_level() > 0:
            Gtk.main_quit()
        else:
            self.destroy()

    def _delete_confirmation_required(self):
        """Return True unless expert mode turned the confirmation off"""
        return options.get("delete_confirmation") or not options.get('expert_mode')

    # Application-defined Gtk.Dialog response IDs for the dialog shown
    # when the settings could not be read.
    _RESPONSE_RESET_SETTINGS = 1
    _RESPONSE_CLEAN_FOR_NOW = 2

    def _build_read_error_dialog(self):
        """Build the modal dialog shown when settings could not be read"""
        dialog = Gtk.Dialog(
            # TRANSLATORS: Title of the dialog shown when the settings
            # file could not be read and the user tries to clean.
            title=_("Settings could not be read"),
            transient_for=self,
            modal=True,
            destroy_with_parent=True)
        dialog.set_default_size(420, -1)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       homogeneous=False, spacing=10)
        vbox.set_border_width(12)

        notice = Gtk.Label(
            # TRANSLATORS: "Keep list" is the Preferences page for files and
            # folders to preserve. Use the translations of "_Reset settings"
            # and "_Clean for now", but leave out their shortcut underscores.
            label=_("BleachBit could not read the settings file, so cleaning "
                    "is paused.\n\n"
                    "If you added files or folders to your keep list (items "
                    "to never delete), cleaning now may delete them. If you "
                    "never set up a keep list, this warning does not apply "
                    "to you.\n\n"
                    'Click the "Reset settings" button to rename the current '
                    "settings file and restore the defaults. This does not "
                    "start cleaning.\n\n"
                    'Click the "Clean for now" button to allow cleaning for '
                    "this session without resetting your settings. Defaults "
                    "apply to settings that could not be read. If the "
                    "file is still unreadable after you restart BleachBit, "
                    "this warning will appear the next time you try to clean.\n\n"
                    "If you repair the settings file yourself, restart "
                    "BleachBit to load it."))
        notice.set_line_wrap(True)
        vbox.pack_start(notice, False, True, 0)

        detail = Gtk.Label(
            label="%s: %s" % (bleachbit.options_file, options.read_error))
        detail.set_line_wrap(True)
        detail.set_selectable(True)
        vbox.pack_start(detail, False, True, 0)

        dialog.get_content_area().pack_start(vbox, False, True, 0)
        dialog.get_content_area().set_spacing(10)

        dialog.add_button(GuiBasic.cancel_button_label(),
                          Gtk.ResponseType.CANCEL)
        dialog.add_button(
            # TRANSLATORS: Button that restores defaults and keeps the old
            # settings file under a new name. The underscore marks a shortcut key.
            _("_Reset settings"), self._RESPONSE_RESET_SETTINGS)
        dialog.add_button(
            # TRANSLATORS: Button that allows cleaning for the current session
            # without resetting settings. The underscore marks a shortcut key.
            _("_Clean for now"), self._RESPONSE_CLEAN_FOR_NOW)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        dialog.show_all()
        return dialog

    def _reset_settings_after_read_error(self):
        """Move the unreadable settings aside and report the outcome"""
        try:
            bad_file = options.reset()
        except OSError as e:
            logger.exception('Error resetting settings')
            self.show_infobar(
                # TRANSLATORS: %s is the error that prevented the reset.
                _("Could not reset the settings: %s") % e,
                Gtk.MessageType.ERROR)
            return
        if options.read_error:
            self.show_infobar(
                # TRANSLATORS: %s is the error from reading the settings
                # after attempting a reset.
                _("Could not read the settings file after the reset: %s")
                % options.read_error,
                Gtk.MessageType.ERROR)
            return
        if bad_file:
            self.show_infobar(
                # TRANSLATORS: %s is the new path of the previous settings file.
                _("Settings were reset to the default values. The previous "
                  "settings file was renamed to:\n%s") % bad_file,
                Gtk.MessageType.INFO)
        else:
            self.show_infobar(
                # TRANSLATORS: Reset confirmation when there was no previous
                # settings file to rename.
                _("Settings were reset to the default values."),
                Gtk.MessageType.INFO)

    def _resolve_settings_read_error(self):
        """Ask how to proceed when the settings could not be read.

        Returns True only when cleaning may proceed now.
        """
        if not options.read_error:
            return True
        dialog = self._build_read_error_dialog()
        response = dialog.run()
        dialog.destroy()
        if response == self._RESPONSE_CLEAN_FOR_NOW:
            # Session-only: the question comes back on the next start.
            options.read_error = None
            return True
        if response == self._RESPONSE_RESET_SETTINGS:
            # Unblocks future cleans, but does not start this one.
            self._reset_settings_after_read_error()
        return False

    def _confirm_delete(self, mention_preview, shred_settings=False):
        if not self._resolve_settings_read_error():
            return False
        if self._delete_confirmation_required():
            return GuiBasic.delete_confirmation_dialog(self, mention_preview, shred_settings=shred_settings)
        return True

    def _mark_destroyed(self, *_args):
        """Keep queued callbacks off the widgets

        GApplication still runs them after the window is gone. Closing the
        window emits the signal without calling destroy().
        """
        self._destroyed = True
        self.textbuffer = None

    def destroy(self, *_args):
        """Prevent textbuffer usage during UI destruction"""
        self._mark_destroyed()
        super().destroy()

    def get_preferences_dialog(self):
        # Keep the dialog and its minidom/cookie deps off the startup path.
        from bleachbit.GuiPreferences import PreferencesDialog  # pylint: disable=import-outside-toplevel
        return PreferencesDialog(
            self,
            self.cb_refresh_operations,
            self.set_windows10_theme)

    def show_preferences_dialog(self, page_name=None):
        """Show the preferences dialog.

        Args:
            page_name: The name of the page to open, or None for the default page.
        """
        if self.refuse_if_busy():
            return
        pref = self.get_preferences_dialog()
        pref.run(page_name)
        self.update_log_level()

    def shred_paths(self, paths, shred_settings=False, should_clear_clipboard=False):
        """Shred file or folders

        This function has several uses:
        1. Shred files or folders from the application menu.
        2. Shred objects in the clipboard, trigger by application menu.
        3. Shred objects in the clipboard, trigger by pasting.
        4. Shred objects by drag and drop.
        5. Shred application settings and quit.
        6. Integration with the Windows Explorer context menu.

        When shred_settings=True, return whether the deletion worker was queued.

        Otherwise, return False to remove from idle queue.
        """
        # Closed before the queued shred of the Explorer menu started
        if self._destroyed or self.refuse_if_busy():
            return False
        # Resolve the read error before registering a temporary cleaner:
        # the dialog runs a nested GTK main loop.
        if options.read_error and (
                not self._resolve_settings_read_error() or self.refuse_if_busy()):
            return False
        cleaner = Cleaner.create_simple_cleaner(paths)
        operations = {'_gui': ['files']}

        if self._delete_confirmation_required():
            backends['_gui'] = cleaner
            if not self.preview_or_run_operations(False, operations):
                backends.pop('_gui', None)
                return False
            preview = self.worker
            # The preview may finish inside the confirmation dialog.
            self._gui_cleaner_cleanup_pending = preview
            if not self._confirm_delete(False, shred_settings):
                return False
            if self.worker is preview and self._worker_source is not None:
                # It would write to the delete log and call worker_done()
                self._stop_worker()
            elif self.refuse_if_busy():
                # A reload or another shred started during the dialog
                return False
            self._gui_cleaner_cleanup_pending = None

        clipboard_error = None
        with self.hold_refresh():
            if should_clear_clipboard:
                # GTK can dispatch other operations while waiting for focus.
                self._clearing_clipboard = True
                try:
                    clear_clipboard()
                except Exception as e:
                    clipboard_error = e
                finally:
                    self._clearing_clipboard = False

            backends['_gui'] = cleaner
            is_queued = self.preview_or_run_operations(True, operations)
        if clipboard_error:
            # Starting the worker empties the log.
            logger.error('Failed to clear clipboard: %s', clipboard_error)
        if not is_queued:
            if self._worker_source is None:
                backends.pop('_gui', None)
            return False
        if shred_settings:
            # Exiting in worker_done() would skip the caller's config rebuild
            self._quit_after_worker = True
            return True

        if self._auto_exit:
            GLib.idle_add(self.close,
                          priority=GLib.PRIORITY_LOW)

        # Return False to remove from idle queue.
        return False

    def append_text(self, text, tag=None, __iter=None, scroll=True):
        """Add some text to the main log"""
        if threading.current_thread() is not threading.main_thread():
            # GTK isn't thread-safe, so push work from worker threads back
            # onto the main loop instead of touching the buffer directly.
            GLib.idle_add(self.append_text, text, tag, None, scroll)
            return
        if self.textbuffer is None:
            # textbuffer was destroyed.
            return
        text = sanitize_surrogates(text)
        if not __iter and self._text_batch is not None:
            # One insert per worker step instead of one per line
            self._text_batch.append((text, tag or None, scroll))
            return
        if not __iter:
            __iter = self.textbuffer.get_end_iter()
        if tag:
            self.textbuffer.insert_with_tags_by_name(__iter, text, tag)
        else:
            self.textbuffer.insert(__iter, text)
        # Scroll to end.  If the command is run directly instead of
        # through the idle loop, it may only scroll most of the way
        # as seen on Ubuntu 9.04 with Italian and Spanish.
        if scroll:
            self._queue_scroll()

    def _flush_text_batch(self):
        """Insert the text of a worker step, one insert per run of a tag"""
        batch, self._text_batch = self._text_batch, None
        if not batch or self.textbuffer is None:
            return
        for tag, group in itertools.groupby(batch, key=lambda item: item[1]):
            group = list(group)
            text = ''.join(item[0] for item in group)
            end = self.textbuffer.get_end_iter()
            if tag:
                self.textbuffer.insert_with_tags_by_name(end, text, tag)
            else:
                self.textbuffer.insert(end, text)
        if any(item[2] for item in batch):
            self._queue_scroll()

    def _queue_scroll(self):
        """Scroll the log to the end from the idle loop"""
        if self._scroll_pending:
            self._scroll_again = True
            return
        self._scroll_pending = True
        GLib.idle_add(self._scroll_to_end)

    def _scroll_to_end(self):
        """Scroll the log to the insert mark"""
        # While text keeps arriving, keep one scroll queued behind
        # whatever appends next, as one idle per line used to. Set the
        # flags first so a failed scroll cannot leave them stuck.
        again = self._scroll_again
        self._scroll_again = False
        self._scroll_pending = again
        if again:
            GLib.idle_add(self._scroll_to_end)
        if self.textbuffer is not None:
            self.textview.scroll_mark_onscreen(self.textbuffer.get_insert())
        return False

    def update_log_level(self):
        """This gets called when the log level might have changed via the preferences."""
        self.gtklog.update_log_level()

    def on_selection_changed(self, selection):
        """When the tree view selection changed"""
        model = self.view.get_model()
        selected_rows = selection.get_selected_rows()
        if not selected_rows[1]:  # empty
            # happens when searching in the tree view
            return
        paths = selected_rows[1][0]
        row = paths[0]
        name = model[row][0]
        cleaner_id = model[row][2]
        self.progressbar.hide()
        description = backends[cleaner_id].get_description()
        self.textbuffer.set_text("")
        self.append_text(name + "\n", 'operation', scroll=False)
        if not description:
            description = ""
        self.append_text(description + "\n\n\n", 'description', scroll=False)
        for (label, description) in backends[cleaner_id].get_option_descriptions():
            self.append_text(label, 'option_label', scroll=False)
            if description:
                self.append_text(': ', 'option_label', scroll=False)
                self.append_text(description, scroll=False)
            self.append_text("\n\n", scroll=False)

    def get_selected_operations(self):
        """Return a list of the IDs of the selected operations in the tree view"""
        model = self.tree_store.get_model()
        return [model[__iter][2]
                for __iter in _iter_rows(model) if model[__iter][1]]

    def get_operation_options(self, operation):
        """For the given operation ID, return a list of the selected option IDs."""
        model = self.tree_store.get_model()
        if model.get_iter_first() is None:
            return []
        for __iter in _iter_rows(model):
            if operation != model[__iter][2]:
                continue
            if not model.iter_children(__iter):
                return None
            # only the enabled options
            return [model[iterc][2]
                    for iterc in _iter_rows(model, __iter) if model[iterc][1]]
        return None

    def set_sensitive(self, is_sensitive):
        """Disable commands while an operation is running"""
        self.view.set_sensitive(is_sensitive)
        self.preview_button.set_sensitive(is_sensitive)
        self.run_button.set_sensitive(is_sensitive)
        self.stop_button.set_sensitive(not is_sensitive)

    def run_button_get_sensitive(self):
        """Return whether commands are enabled

        set_sensitive() leaves the window itself sensitive, so ask the button.
        """
        return not self._clearing_clipboard and self.run_button.get_sensitive()

    def refuse_if_busy(self):
        """Tell the user and return True if an operation is running

        Call it after the confirmation dialog: a reload can start during it.
        """
        if self.run_button_get_sensitive():
            return False
        self.show_infobar(
            # TRANSLATORS: Error message shown in the infobar when the user
            # starts an operation while another one is running.
            _("Wait for the current operation to finish."))
        return True

    def run_operations(self, __widget):
        """Event when the 'delete' toolbar button is clicked."""
        # fixme: should present this dialog after finding operations

        # Disable delete confirmation message.
        # if the option is selected under preference.

        if self._confirm_delete(True) and not self.refuse_if_busy():
            self.preview_or_run_operations(True)

    def _filter_operations_for_expert_mode(self, operations, really_delete):
        """Filter out options with warnings when expert mode is disabled.

        When cleaning (really_delete=True) without expert mode, options
        with warnings are removed and a log message is shown for each.
        Preview is always allowed.
        """
        if not really_delete or options.get('expert_mode'):
            return operations
        filtered = {}
        for cleaner_id, option_ids in operations.items():
            if option_ids is None:
                filtered[cleaner_id] = option_ids
                continue
            safe_options = []
            for option_id in option_ids:
                if not backends[cleaner_id].get_warning(option_id):
                    safe_options.append(option_id)
                    continue
                cleaner_name = backends[cleaner_id].get_name()
                option_name = option_id
                # Find the friendly option_name for option_id
                for (oid, oname) in backends[cleaner_id].get_options():
                    if oid == option_id:
                        option_name = oname
                        break
                self.append_text(
                    # TRANSLATORS: Error message shown when a cleaner option
                    # cannot be used because expert mode is disabled.
                    # %(cleaner)s is the cleaner name, %(option)s is the option name.
                    _("%(cleaner)s - %(option)s cannot be cleaned because expert mode is disabled.") % {
                        'cleaner': cleaner_name, 'option': option_name} + "\n",
                    'error')
            if safe_options:
                filtered[cleaner_id] = safe_options
        return filtered

    def preview_or_run_operations(self, really_delete, operations=None):
        """Queue a preview or deletion worker, returning whether it was queued"""

        assert isinstance(really_delete, bool)
        if self._worker_source is not None or self._clearing_clipboard:
            self.refuse_if_busy()
            return False
        from bleachbit import Worker
        self.start_time = None
        if not operations:
            operations = {
                operation: self.get_operation_options(operation)
                for operation in self.get_selected_operations()
            }
        assert isinstance(operations, dict)
        if not operations:  # empty
            self.show_infobar(
                # TRANSLATORS: Error message shown in the infobar when the user clicks
                # the preview or clean button without selecting any cleaner options.
                _("You must select an operation"),
                Gtk.MessageType.ERROR)
            return False
        if really_delete and options.read_error:
            # Backstop for destructive operations that skip the
            # confirmation dialog, such as wiping empty space.
            if not self._resolve_settings_read_error():
                return False
        try:
            self.set_sensitive(False)
            self.textbuffer.set_text("")
            self.progressbar.show()
            operations = self._filter_operations_for_expert_mode(
                operations, really_delete)
            if not operations:
                self.set_sensitive(True)
                self.progressbar.hide()
                return False
            self.worker = Worker.Worker(self, really_delete, operations)
        except Exception:
            logger.exception('Error in Worker()')
            self.set_sensitive(True)
            self.progressbar.hide()
            return False
        self.start_time = time.time()
        self._worker_run = self.worker.run()
        self._worker_source = GLib.idle_add(self._step_worker,
                                            self._worker_run)
        return True

    def _next_batched(self, worker_run):
        """Return next(worker_run), with the text it logged inserted at once"""
        if self._text_batch is not None:
            return next(worker_run)
        self._text_batch = []
        try:
            return next(worker_run)
        finally:
            self._flush_text_batch()

    def _step_worker(self, worker_run):
        """Run the worker up to its next yield"""
        try:
            return self._next_batched(worker_run)
        except (Exception, KeyboardInterrupt):
            # PyGObject drops the source after printing the error
            if worker_run is self._worker_run:
                self._worker_source = None
                backends.pop('_gui', None)
                self._gui_cleaner_cleanup_pending = None
                self.progressbar.hide()
                self.set_sensitive(True)
                if self._refresh_pending:
                    self._refresh_pending = False
                    self.cb_refresh_operations()
            raise
        finally:
            # A stop from inside this step, as on Ctrl+C, could not close
            # the running generator
            if worker_run is self._worker_run and self._worker_source is None:
                worker_run.close()

    def _stop_worker(self):
        """Stop the running worker without letting it finish"""
        if self._worker_source is None:
            return
        GLib.source_remove(self._worker_source)
        self._worker_source = None
        if not self._worker_run.gi_running:
            self._worker_run.close()

    def worker_done(self, worker, really_delete):
        """Callback for when Worker is done"""
        if worker is self.worker:
            self._worker_source = None
        # Remove the temporary _gui cleaner used for shred-paths and
        # wipe-empty-space operations, so it does not leak into the tree
        # view on the next refresh. For confirmed deletes, keep it through
        # the preview so the real delete worker can use it. If confirmation
        # is canceled, remove it when that preview worker finishes.
        if really_delete or worker is self._gui_cleaner_cleanup_pending:
            backends.pop('_gui', None)
            self._gui_cleaner_cleanup_pending = None
        # TRANSLATORS: Status message shown on the progress bar and in a popup
        # notification.
        done_msg = _("Done.")
        if self.progressbar is not None:
            self.progressbar.set_text("")
            self.progressbar.set_fraction(1)
            self.progressbar.set_text(done_msg)
        # No scroll here: append_text() has queued one, and scrolling
        # before GTK lays out the new text makes it do that twice.
        self.set_sensitive(True)
        if self._refresh_pending:
            self._refresh_pending = False
            self.cb_refresh_operations()

        # Close the program after cleaning is completed.
        # if the option is selected under preference.

        if really_delete:
            if options.get("exit_done") and not self._quit_after_worker:
                sys.exit()

        # notification for long-running process
        if self.start_time is None:
            return
        elapsed = time.time() - self.start_time
        logger.debug('elapsed time: %d seconds', elapsed)
        if elapsed < 10 or self.is_active():
            return
        notify(done_msg)

    def create_operations_box(self):
        """Create and return the operations box (which holds a tree view)"""
        scrolled_window = Gtk.ScrolledWindow()
        scrolled_window.set_policy(
            Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled_window.set_overlay_scrolling(False)
        self.tree_store = TreeInfoModel()
        display = TreeDisplayModel()
        mdl = self.tree_store.get_model()
        self.view = display.make_view(
            mdl, self, self.context_menu_event)
        self.view.get_selection().connect("changed", self.on_selection_changed)
        scrollbar_width = scrolled_window.get_vscrollbar().get_preferred_width()[
            1]
        # avoid conflict with scrollbar
        self.view.set_margin_end(scrollbar_width)
        scrolled_window.add(self.view)
        return scrolled_window

    def cb_refresh_operations(self):
        """Callback to refresh the list of cleaners and header bar labels"""
        if self._destroyed or self.in_destruction():
            return False
        if self._worker_source is not None or self._refresh_holds:
            # Registration empties backends, which the worker or a toggle
            # waiting on its warning dialog still reads
            self._refresh_pending = True
            return False
        bleachbit.log_startup_time('refresh started')
        # Only the newest registration may advance. A refresh can arrive
        # mid-way, e.g. from Preferences, and two would both fill backends.
        self._register_generation += 1
        generation = self._register_generation
        # In case language changed, update the header bar labels.
        self.update_headerbar_labels()
        # Is this the first time in this session?
        allow_local = True
        if not self.recognized_cleanerml and not self._auto_exit:
            from bleachbit import RecognizeCleanerML
            try:
                RecognizeCleanerML.RecognizeCleanerML(self)
            except Exception:
                logger.exception(
                    'Error recognizing CleanerML files, so they will not be loaded')
                allow_local = False
            else:
                self.recognized_cleanerml = True
            if self._worker_source is not None:
                # A shred or wipe started inside the dialog's main loop
                self._refresh_pending = True
                return False
        # reload cleaners from disk
        self.progressbar.show()
        # The tree shows stale rows until backends is refilled
        self.set_sensitive(False)
        self.stop_button.set_sensitive(False)
        rc = register_cleaners(self.update_progress_bar,
                               self.cb_register_cleaners_done,
                               allow_local=allow_local)

        def pump():
            if self._destroyed or generation != self._register_generation:
                rc.close()
                return False
            try:
                return next(rc)
            except Exception:
                if generation == self._register_generation:
                    self.progressbar.hide()
                    if self._worker_source is None:
                        self.set_sensitive(True)
                raise

        GLib.idle_add(pump)
        return False

    @contextlib.contextmanager
    def hold_refresh(self):
        """Defer cb_refresh_operations() until the block is done"""
        self._refresh_holds += 1
        try:
            yield
        finally:
            self._refresh_holds -= 1
            if self._refresh_pending and not self._refresh_holds:
                self._refresh_pending = False
                self.cb_refresh_operations()

    def cb_register_cleaners_done(self):
        """Called from register_cleaners()"""
        bleachbit.log_startup_time('cleaners registered')
        self.progressbar.hide()
        # A running worker re-enables the window when it is done
        if self._worker_source is None:
            self.set_sensitive(True)
        # update tree view
        self.tree_store.refresh_rows()
        bleachbit.log_startup_time('tree rows refreshed')
        # expand tree view
        self.view.expand_all()
        bleachbit.log_startup_time('tree filled')

        if self._showed_startup_messages:
            # remove from idle loop (see GObject.idle_add)
            return False
        self._showed_startup_messages = True
        # Let the tree paint first: the checks can block on antivirus or a
        # domain controller. Not PRIORITY_LOW, where --exit queues quit().
        GLib.idle_add(self._show_startup_messages)
        return False

    def _show_startup_messages(self):
        """Show startup messages once the cleaner tree is on screen"""
        if self.textbuffer is None:
            # window was destroyed before this callback ran
            return False
        # GDK's redraw ran before this idle, so the tree is on screen
        bleachbit.log_startup_time('startup messages begin')
        try:
            startup_msgs = get_startup_messages(self._auto_exit)
        except Exception:
            # must not also skip the update check below
            logger.exception('Error getting startup messages')
            startup_msgs = []
        bleachbit.log_startup_time('startup messages built')
        for (msg, is_error) in startup_msgs:
            self.append_text(msg + '\n', 'error' if is_error else None)

        # Check for online updates.
        # Do this after unset_sslkeylogfile.
        if not self._auto_exit and \
                bleachbit.online_update_notification_enabled and \
                options.get("check_online_updates"):
            self.check_online_updates()

        bleachbit.log_startup_time('startup messages done')
        return False

    def cb_run_option(self, widget, really_delete, cleaner_id, option_id):
        """Callback from context menu to delete/preview a single option"""
        operations = {cleaner_id: [option_id]}

        # preview
        if not really_delete:
            if not self.refuse_if_busy():
                self.preview_or_run_operations(False, operations)
            return

        # block cleaning of warning options without expert mode
        if not options.get('expert_mode') and backends[cleaner_id].get_warning(option_id):
            self.show_infobar(requires_expert_mode())
            return

        # delete
        if self._confirm_delete(False) and not self.refuse_if_busy():
            self.preview_or_run_operations(True, operations)
            return

    def cb_stop_operations(self, __widget):
        """Callback to stop the preview/cleaning process"""
        self.worker.abort()

    def cb_manage_cookies(self, widget):
        """Callback to launch the preferences dialog with Cookies page"""
        self.show_preferences_dialog('cookies')

    def cb_manage_custom_paths(self, widget):
        """Callback to launch the preferences dialog with Custom page"""
        self.show_preferences_dialog('custom')

    def _option_has_cookie_command(self, cleaner_id, option_id):
        """Return True if the given option runs a cookie command."""
        cleaner = backends.get(cleaner_id)
        return bool(cleaner) and cleaner.has_action_key(option_id, 'cookie')

    def context_menu_event(self, treeview, event):
        """When user right clicks on the tree view"""
        if event.button != 3:
            return False
        pathinfo = treeview.get_path_at_pos(int(event.x), int(event.y))
        if not pathinfo:
            return False
        path, col, _cellx, _celly = pathinfo
        treeview.grab_focus()
        treeview.set_cursor(path, col, 0)
        # context menu applies only to children, not parents
        if len(path) != 2:
            return False
        # find the selected option
        model = treeview.get_model()
        option_id = model[path][2]
        cleaner_id = model[path[0]][2]
        # make a menu
        menu = Gtk.Menu()
        menu.connect('hide', lambda widget: widget.detach())
        preview_item = Gtk.MenuItem(label=_('Preview'))
        preview_item.connect('activate', self.cb_run_option,
                             False, cleaner_id, option_id)
        menu.append(preview_item)
        clean_item = Gtk.MenuItem(label=_('Clean'))
        clean_item.connect('activate', self.cb_run_option,
                           True, cleaner_id, option_id)
        menu.append(clean_item)

        # Check if this option has a cookie command
        if self._option_has_cookie_command(cleaner_id, option_id):
            menu.append(Gtk.SeparatorMenuItem())
            # TRANSLATORS: Button in tree view's context menu to open the cookie
            # manager.
            # Preserve the ellipsis as literal Unicode (…) or as Unicode escape (\u2026).
            cookie_item = Gtk.MenuItem(label=_("Manage cookies to keep\u2026"))
            cookie_item.connect('activate', self.cb_manage_cookies)
            menu.append(cookie_item)

        # Check if this is the system.custom option
        if cleaner_id == 'system' and option_id == 'custom':
            menu.append(Gtk.SeparatorMenuItem())
            # TRANSLATORS: Context menu item in the tree view that opens the preferences dialog.
            # Preserve the ellipsis as literal Unicode (…) or as Unicode escape (\u2026).
            custom_paths_label = _("Manage custom paths\u2026")
            custom_paths_item = Gtk.MenuItem(label=custom_paths_label)
            custom_paths_item.connect('activate', self.cb_manage_custom_paths)
            menu.append(custom_paths_item)

        # show the context menu
        menu.attach_to_widget(treeview)
        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    def setup_drag_n_drop(self):
        def cb_drag_data_received(widget, _context, _x, _y, data, info, _time):
            if info == 80:
                uris = data.get_uris()
                paths = FileUtilities.uris_to_paths(uris)
                # uris_to_paths() logs the URIs it skipped
                if paths:
                    self.shred_paths(paths)
            # GtkTextView installs its own ::drag-data-received handler that
            # calls gtk_drag_finish(FALSE) when the view is not editable. On
            # Wayland that tears down the data offer in addition to the
            # GTK_DEST_DEFAULT_DROP handler, so stop emission and let the
            # default DROP handler finalize the drag exactly once.
            # The deprecated stop_emission() warns with its own docstring,
            # which the -OO Windows build strips, so warnings.warn(None) raises.
            widget.stop_emission_by_name('drag-data-received')

        def setup_widget(widget):
            widget.drag_dest_set(Gtk.DestDefaults.MOTION | Gtk.DestDefaults.HIGHLIGHT | Gtk.DestDefaults.DROP,
                                 [Gtk.TargetEntry.new("text/uri-list", 0, 80)], Gdk.DragAction.COPY)
            widget.connect('drag_data_received', cb_drag_data_received)

        setup_widget(self)
        setup_widget(self.textview)
        # The text view is not editable, so GtkTextView's own ::drag-motion
        # and ::drag-drop handlers reject drops (calling gtk_drag_finish(FALSE))
        # and, on Wayland, cancel the in-flight selection read with
        # "error reading selection buffer: Operation was cancelled". Returning
        # True stops those handlers via the boolean accumulator; the
        # GTK_DEST_DEFAULT_DROP handling then drives the data transfer.
        self.textview.connect('drag_motion', lambda *_: True)
        self.textview.connect('drag_drop', lambda *_: True)

    def update_progress_bar(self, status):
        """Callback to update the progress bar with number or text"""
        if self.progressbar is None:
            return
        if isinstance(status, float):
            self.progressbar.set_fraction(status)
        elif isinstance(status, str):
            self.progressbar.set_show_text(True)
            self.progressbar.set_text(status)
        else:
            raise RuntimeError('unexpected type: ' + str(type(status)))

    def update_item_size(self, option, option_id, bytes_removed):
        """Update size in tree control"""
        model = self.view.get_model()

        if model is None:
            # The tree view has been destroyed (e.g. window is closing).
            return

        text = FileUtilities.bytes_to_human(bytes_removed)
        if bytes_removed == 0:
            text = ""

        treepath = Gtk.TreePath(0)
        # get_iter() raises ValueError when the tree is empty
        try:
            model.get_iter(treepath)
        except ValueError:
            logger.warning(
                'ValueError in get_iter() when updating file size for tree path=%s', treepath)
            return
        # get_value() and set_value() skip building a row object per cell
        for __iter in _iter_rows(model):
            if model.get_value(__iter, 2) != option:
                continue
            if option_id == -1:
                model.set_value(__iter, 3, text)
            else:
                for child in _iter_rows(model, __iter):
                    if model.get_value(child, 2) == option_id:
                        model.set_value(child, 3, text)
            # Cleaner IDs are unique, so no later row can match
            return

    def update_total_size(self, bytes_removed):
        """Callback to update the total size cleaned"""
        if self.status_bar is None:
            return
        context_id = self.status_bar.get_context_id('size')
        text = FileUtilities.bytes_to_human(bytes_removed)
        if bytes_removed == 0:
            text = ""
        self.status_bar.push(context_id, text)

    def update_headerbar_labels(self):
        """Update the labels and tooltips in the headerbar buttons"""
        # The hamburger menu is not just a label -- it's a whole
        # Gtk.Builder-loaded Gio.MenuModel that only picks up a
        # language change if explicitly reloaded (see the comment in
        # _reload_app_menu()).
        if hasattr(self, 'menu_button'):
            self._reload_app_menu()

        # Preview button
        # TRANSLATORS: Button label on the headerbar and context menu item
        # in the treeview.
        # 'Preview' is a verb.
        self.preview_button.set_label(_('Preview'))
        self.preview_button.set_tooltip_text(
            # TRANSLATORS: Tooltip for the preview button on the headerbar.
            # 'Preview' is a verb, and 'selected operations' refers to
            # the cleaning options (e.g., Firefox - Cache).
            _("Preview files in the selected operations (without deleting any files)"))

        # Clean button
        # TRANSLATORS: Button label on the headerbar and context menu item
        # in the treeview.
        # 'Clean' is a verb.
        self.run_button.set_label(_('Clean'))
        self.run_button.set_tooltip_text(
            # TRANSLATORS: Tooltip for the clean button on the headerbar.
            # 'Clean' is a verb, and 'operations' are cleaning options (e.g.,
            #  Firefox - Cache).
            _("Clean files in the selected operations"))

        # TRANSLATORS: Button label on (1) the headerbar and (2) the chaff dialog.
        # 'Abort' is a verb.
        self.stop_button.set_label(_('Abort'))
        self.stop_button.set_tooltip_text(
            # TRANSLATORS: Tooltip for the abort button on the headerbar,
            # and 'abort' ia a verb.
            _('Abort the preview or cleaning process'))

    def on_update_button_clicked(self, _widget):
        """Callback when the update button on the headerbar is clicked"""
        if not (hasattr(self, '_available_updates') and self._available_updates):
            return

        self.update_button.get_style_context().remove_class('update-available')
        updates = self._available_updates
        if len(updates) == 1:
            _ver, url = updates[0]
            GuiBasic.open_url(url, self, False)
            return
        # If multiple updates are available, find out which one the user wants.
        from bleachbit import Update
        Update.update_dialog(self, updates)

    def create_headerbar(self):
        """Create the headerbar"""
        hbar = Gtk.HeaderBar()

        # The update button is on the right side of the headerbar.
        # It is hidden until an update is available.
        self.update_button = Gtk.Button()
        self.update_button.set_visible(False)
        self.update_button.connect('clicked', self.on_update_button_clicked)
        # TRANSLATORS: Button in headerbar to update the application.
        # 'Update' is a verb.
        self.update_button.set_label(_('Update'))
        self.update_button.set_tooltip_text(
            # TRANSLATORS: Tooltip for the update button in the headerbar.
            # 'Update' is a verb.
            _('Update BleachBit to the latest version'))

        # Add CSS to animate the update button.
        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(b"""
            @keyframes update-pulse {
                0% { opacity: 1; }
                50% { opacity: 0.2; }
                100% { opacity: 1; }
            }
            .update-available {
                background: @theme_selected_bg_color;
                color: @theme_selected_fg_color;
                animation: update-pulse 2s ease-in-out;
                animation-delay: 5s; /* delay until the animation starts */
                animation-iteration-count: 1; /* only animate once */
            }
        """)
        Gtk.StyleContext.add_provider_for_screen(
            self.get_screen(),
            css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        bleachbit.log_startup_time('headerbar css added')
        self.update_button.get_style_context().add_class('update-available')
        hbar.pack_end(self.update_button)
        self.update_button.set_no_show_all(True)
        self.update_button.hide()
        hbar.props.show_close_button = True
        hbar.props.title = APP_NAME

        box = Gtk.Box()
        Gtk.StyleContext.add_class(box.get_style_context(), "linked")

        if IS_WINDOWS:
            icon_size = Gtk.IconSize.BUTTON
        else:
            icon_size = Gtk.IconSize.LARGE_TOOLBAR

        # create the preview button
        self.preview_button = Gtk.Button.new_from_icon_name(
            resolve_icon_name('edit-find'), icon_size)
        self.preview_button.set_always_show_image(True)
        self.preview_button.connect(
            'clicked', lambda *dummy: self.preview_or_run_operations(False))
        box.add(self.preview_button)

        # create the delete button
        self.run_button = Gtk.Button.new_from_icon_name(
            resolve_icon_name('edit-clear-all'), icon_size)
        self.run_button.set_always_show_image(True)
        self.run_button.connect("clicked", self.run_operations)
        box.add(self.run_button)

        # stop cleaning
        self.stop_button = Gtk.Button.new_from_icon_name(
            resolve_icon_name('process-stop'), icon_size)
        self.stop_button.set_always_show_image(True)
        self.stop_button.set_sensitive(False)
        self.stop_button.connect('clicked', self.cb_stop_operations)
        box.add(self.stop_button)
        bleachbit.log_startup_time('headerbar buttons built')

        hbar.pack_start(box)

        # Add hamburger menu on the right
        self.menu_button = Gtk.MenuButton()
        app_menu_path = bleachbit.get_share_path('app-menu.ui')
        if app_menu_path:
            icon = Gio.ThemedIcon(name="open-menu-symbolic")
            image = Gtk.Image.new_from_gicon(icon, Gtk.IconSize.BUTTON)
            self.menu_button.add(image)
            hbar.pack_end(self.menu_button)
        else:
            hbar.pack_end(Gtk.Label('error: app-menu.ui not found'))

        # Update all labels and tooltips
        self.update_headerbar_labels()
        return hbar

    def _reload_app_menu(self, app_menu_path=None):
        """Rebuild the application menu once per translation change."""
        generation = Language.translation_generation
        if generation == self._app_menu_generation:
            return
        if app_menu_path is None:
            app_menu_path = bleachbit.get_share_path('app-menu.ui')
        if not app_menu_path:
            return
        # Gtk.Builder ignores LANGUAGE in the C locale, which is the
        # fallback when the selected locale is missing. Use the same
        # catalog as the header bar and let ElementTree escape the text.
        root = ET.parse(app_menu_path).getroot()
        for label in root.iterfind(".//attribute[@name='label'][@translatable='yes']"):
            label.text = _(label.text)
            del label.attrib['translatable']
        builder = Gtk.Builder()
        builder.add_from_string(ET.tostring(root, encoding='unicode'))
        self.menu_button.set_menu_model(builder.get_object('app-menu'))
        self._app_menu_generation = generation

    _TILING_STATES = (Gdk.WindowState.TILED |
                      Gdk.WindowState.TOP_TILED |
                      Gdk.WindowState.RIGHT_TILED |
                      Gdk.WindowState.BOTTOM_TILED |
                      Gdk.WindowState.LEFT_TILED)

    @staticmethod
    def _parse_window_state(state):
        """Return (maximized, fullscreen) for a Gdk.WindowState bitmask"""
        is_tiled = state & GUI._TILING_STATES != 0
        fullscreen = (state & Gdk.WindowState.FULLSCREEN != 0) and not is_tiled
        maximized = state & Gdk.WindowState.MAXIMIZED != 0
        return maximized, fullscreen

    def on_configure_event(self, _widget, _event):
        (x, y) = self.get_position()
        (width, height) = self.get_size()

        window = self.get_window()
        if window is not None:
            maximized, fullscreen = self._parse_window_state(
                window.get_state())
        else:
            maximized = False
            fullscreen = False

        # fixup maximized window position:
        # on Windows if a window is maximized on a secondary monitor it is moved off the screen
        if IS_WINDOWS and maximized:
            g = get_window_info(self)
            if x < g.x or x >= g.x + g.width or y < g.y or y >= g.y + g.height:
                logger.debug("Maximized window %s+%s: %s",
                             (x, y), (width, height), str(g))
                self.move(g.x, g.y)
                return True

        # Keep the normal geometry for when the window is restored.
        if maximized or fullscreen or self._maximize_pending:
            return False

        # Only the position: see on_size_allocate() for the size.
        options.set("window_x", x)
        options.set("window_y", y)
        options.set("window_scale", self.get_scale_factor())
        return False

    def on_size_allocate(self, _widget, _allocation):
        """Save the window size

        With client-side decorations, get_size() subtracts the decoration
        extents of the previous window state until GTK lays out the window
        again. After unmaximize, configure-event and idle callbacks can
        see the size inflated by the shadow width, and no further
        configure-event follows when the extents are corrected.
        """
        self._save_window_geometry()

    def _save_window_geometry(self):
        window = self.get_window()
        if window is None or not self._geometry_ready:
            return False
        maximized, fullscreen = self._parse_window_state(window.get_state())
        if maximized or fullscreen or self._maximize_pending:
            return False
        (x, y) = self.get_position()
        (width, height) = self.get_size()
        options.set("window_x", x)
        options.set("window_y", y)
        options.set("window_width", width)
        options.set("window_height", height)
        options.set("window_scale", self.get_scale_factor())
        return False

    def on_window_state_event(self, _widget, event):
        """Save window state

        GTK version 3.24.34 on Windows 11 behaves strangely:
        * It reports maximized only when application starts.
        * Later, it reports window is fullscreen when neither
          full screen nor maximized.

        Because of this issue, we check the tiling state.

        The options saved here restore the state on the next start.
        on_configure_event() instead reads the live Gdk.Window state,
        so it is not affected by these reporting quirks.
        """
        maximized, fullscreen = self._parse_window_state(
            event.new_window_state)
        options.set("window_fullscreen", fullscreen)
        options.set("window_maximized", maximized)
        if IS_WINDOWS:
            logger.debug(
                'window state = %s, full screen = %s, maximized = %s', event.new_window_state, fullscreen, maximized)
        return False

    def on_delete_event(self, _widget, _event):
        # commit options to disk
        self._save_window_geometry()
        options.close()
        return False

    def on_destroy(self, _widget):
        """Stop the running operation so it does not outlive the window"""
        self._stop_worker()

    def on_show(self, _widget):
        """Handle the show event.

        The event is triggered when the window is first shown.
        It is not emitted when the window is moved or unminimized.
        """
        # "show" is RUN_FIRST, so the window is already realized and mapped
        bleachbit.log_startup_time('show handler')
        if IS_WINDOWS and Windows.splash_thread.is_alive():
            Windows.splash_thread.join(0)

        # restore window position, size and state
        # GTK allocates the window before this handler runs, so saving
        # waits until the remembered geometry has been read.
        self._geometry_ready = False
        self._maximize_pending = False
        self._restore_size = None
        self._restore_size_retried = False
        if not options.get('remember_geometry'):
            self._geometry_ready = True
            return
        if options.has_option("window_x") and options.has_option("window_y") and \
           options.has_option("window_width") and options.has_option("window_height"):
            r = Gdk.Rectangle()
            scale = self.get_scale_factor()
            (r.x, r.y, r.width, r.height) = rescale_geometry(
                (options.get("window_x"), options.get("window_y"),
                 options.get("window_width"), options.get("window_height")),
                self._saved_window_scale(scale), scale)

            g = get_window_info(self)

            # only restore position and size if window left corner
            # is within the closest monitor
            if g.x <= r.x < g.x + g.width and \
               g.y <= r.y < g.y + g.height:
                (r.x, r.y, r.width, r.height) = fit_geometry(
                    (r.x, r.y, r.width, r.height), self._get_workarea(g))
                logger.debug("closest monitor %s, prior window geometry = %s+%s",
                             str(g), (r.x, r.y), (r.width, r.height))
                self._restore_size = (r.width, r.height)
                self.move(r.x, r.y)
                self.resize(r.width, r.height)
                self.check_resize()
        if options.get("window_fullscreen"):
            self.fullscreen()
            self.append_text(
                # TRANSLATORS: Hint shown when starting in fullscreen mode.
                _("Press F11 to exit fullscreen mode.") + '\n')
        elif options.get("window_maximized"):
            # maximize() asks the window manager for the restore rectangle
            # immediately. Defer maximizing to the next idle so the restored
            # size configure event has already landed.
            self._maximize_pending = True
            self._maximize_deadline = time.monotonic() + 0.5
            GLib.idle_add(self._maximize_after_restore)
        self._geometry_ready = True

        # Apply Windows 10 theme if on Windows and enabled
        if IS_WINDOWS:
            self.set_windows10_theme()

    @staticmethod
    def _saved_window_scale(scale):
        """Return the scale the saved geometry was saved under"""
        if options.has_option('window_scale'):
            saved = options.get('window_scale')
            if 1 <= saved <= 8:
                return saved
        # Older versions did not save the scale
        return Bootstrap.gtk_default_scale or scale

    def _get_workarea(self, info):
        """Return the work area of the window's monitor as (x, y, width, height)"""
        monitor = self.get_display().get_monitor_at_window(self.get_window())
        if monitor is not None:
            area = monitor.get_workarea()
            return (area.x, area.y, area.width, area.height)
        return (info.x, info.y, info.width, info.height)

    def _maximize_after_restore(self):
        """Maximize once the restored size has been applied.

        The map-time state event clears the saved maximized flag before
        this runs, so the flag must not be read again here.
        """
        if self.get_window() is None:
            self._maximize_pending = False
            return False
        self.check_resize()
        if self._restore_size is not None and self.get_size() != self._restore_size:
            if not self._restore_size_retried:
                self._restore_size_retried = True
                self.resize(*self._restore_size)
                self.check_resize()
            if (self.get_size() != self._restore_size and
                    time.monotonic() < self._maximize_deadline):
                return True
        self._maximize_pending = False
        self.maximize()
        return False

    def check_orphaned_wipe_files(self):
        """Check for orphaned wipe files and offer to delete them.

        These files are created by wipe_path() to fill empty disk space."""
        if self._destroyed:
            return False
        # Scan off the main loop: a sleeping drive can block it for seconds.
        # Read the option here, since Options.get_list() takes no lock.
        shred_drives = options.get_list('shred_drives')

        def _worker():
            try:
                orphaned_files = detect_orphaned_wipe_files(shred_drives)
            except Exception:
                logger.exception('Error detecting orphaned wipe files')
                return
            if orphaned_files:
                GLib.idle_add(self._prompt_orphaned_wipe_files, orphaned_files)

        threading.Thread(target=_worker, daemon=True).start()
        return False

    def _prompt_orphaned_wipe_files(self, orphaned_files):
        """Ask whether to preview orphaned wipe files, on the main thread"""
        if self.textbuffer is None:
            # window was destroyed while the scan was running
            return False
        if not self.run_button_get_sensitive():
            # an operation is running, and shred_paths() would replace it
            logger.debug(
                'skipping orphaned wipe file prompt: operation running')
            return False

        # TRANSLATORS: This message is shown when orphaned temporary files
        # from an interrupted disk wipe operation are detected.
        msg = _("BleachBit detected leftover files from an interrupted "
                "disk wipe operation. Would you like to preview them with an option to delete them?")

        # TRANSLATORS: Title of confirmation dialog for deleting orphaned wipe files.
        title = _("Confirm")
        resp = GuiBasic.message_dialog(self,
                                       msg,
                                       Gtk.MessageType.WARNING,
                                       Gtk.ButtonsType.YES_NO,
                                       title)

        if resp == Gtk.ResponseType.YES:
            self.shred_paths(orphaned_files)
        return False

    def check_appdata_permissions(self):
        """Check for broken %APPDATA%\\BleachBit permissions and offer to fix them."""
        # pylint: disable-next=possibly-used-before-assignment
        if self._destroyed or not IS_WINDOWS or not Windows.shell.IsUserAnAdmin():
            return False

        def _worker():
            try:
                has_broken_acl = Windows.has_broken_appdata_acl()
            except Exception:
                logger.exception(
                    'Error checking configuration folder permissions')
                return
            if has_broken_acl:
                GLib.idle_add(self._prompt_appdata_permissions)

        threading.Thread(target=_worker, daemon=True).start()
        return False

    def _prompt_appdata_permissions(self):
        """Ask whether to repair %APPDATA%\\BleachBit permissions, on the main thread."""
        if self.textbuffer is None:
            # window was destroyed while the check was running
            return False

        # TRANSLATORS: This message is shown on Windows when the configuration
        # folder (%APPDATA%\BleachBit) has broken file permissions that prevent
        # non-administrator processes from accessing it. %s is the folder path.
        msg = _("BleachBit detected a permissions issue with its configuration "
                "folder (%s). Would you like to repair it?") % bleachbit.options_dir

        # TRANSLATORS: Title of confirmation dialog for repairing folder permissions.
        title = _("Confirm")
        resp = GuiBasic.message_dialog(self,
                                       msg,
                                       Gtk.MessageType.WARNING,
                                       Gtk.ButtonsType.YES_NO,
                                       title)

        if resp == Gtk.ResponseType.YES:
            repaired = False
            try:
                # pylint: disable-next=possibly-used-before-assignment
                Windows.fix_appdata_acl()
                # The reset is a no-op if the parent folder's ACL is
                # itself broken, so verify instead of assuming success.
                repaired = not Windows.has_broken_appdata_acl()
            except Exception:
                logger.exception(
                    'Error repairing permissions for %s', bleachbit.options_dir)
            if repaired:
                self.append_text(
                    # TRANSLATORS: Message shown in the log after repairing
                    # folder permissions. %s is the folder path.
                    _("Repaired permissions for %s.") % bleachbit.options_dir + '\n')
            else:
                self.append_text(
                    # TRANSLATORS: Message shown in the log when repairing
                    # folder permissions did not fully succeed. %s is the
                    # folder path.
                    _("Could not fully repair permissions for %s.")
                    % bleachbit.options_dir + '\n')
        return False

    @threaded
    def check_online_updates(self):
        """Check for software updates in background"""
        # TRANSLATORS: Error message shown when checking for updates fails.
        # %s is the error details.
        log_msg = _("Error when checking for updates: %s")
        updates = None
        try:
            from bleachbit import Update
            updates = Update.check_updates(options.get('check_beta'),
                                           options.get('update_winapp2'),
                                           self.append_text,
                                           lambda: GLib.idle_add(self.cb_refresh_operations))
        except ImportError as e:
            logger.error(log_msg, e)
        except Exception as e:
            logger.exception(log_msg, e)
        if updates is not None:
            self._available_updates = updates

            def update_button_state():
                if updates and self.textbuffer is not None:
                    self.update_button.show()
            GLib.idle_add(update_button_state)
        else:
            # The online update check failed, so fall back to the
            # offline outdated-build notice.
            notice = SystemInformation.get_outdated_build_notice()
            if notice:
                GLib.idle_add(self.append_text, notice + '\n')
