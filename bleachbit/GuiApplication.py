# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

import glob
import os
import stat
import sys

import bleachbit
from bleachbit import APP_NAME, Cleaner, FileUtilities, GuiBasic, appicon_path, portable_mode, IS_WINDOWS
from bleachbit.Cleaner import backends
from bleachbit.GtkShim import (
    GLib, Gdk, Gio, Gtk,
    require_gtk,
)
from bleachbit.GUI import logger
from bleachbit.GuiUtil import apply_dark_mode, get_clipboard_paths
from bleachbit.GuiWindow import GUI
from bleachbit.Language import get_text as _, get_active_language_code
from bleachbit.Options import options

# Ensure GTK is available for this GUI module
require_gtk()

# Constants for dialog response codes
RESPONSE_ANONYMIZE = 101
RESPONSE_COPY = 100

if IS_WINDOWS:
    from bleachbit import Windows
    from bleachbit.FontCheckDialog import (
        create_font_check_dialog,
        RESPONSE_TEXT_BLURRY,
        RESPONSE_TEXT_UNREADABLE,
    )

bleachbit.log_startup_time('GuiApplication imported')


def _protect_settings_links():
    """Return whether the settings directory link should not be followed."""
    if IS_WINDOWS:
        # Treat unknown launches conservatively, but keep same-account UAC behavior.
        return bool(Windows.shell.IsUserAnAdmin()) and \
            Windows.uac_account_changed() is not False
    return os.geteuid() == 0


def _is_settings_link(path):
    """Recognize directory links, including Windows junctions."""
    # pylint: disable-next=protected-access
    return stat.S_ISLNK(FileUtilities._file_type(path) or 0)


def _settings_paths(path):
    """Return path, or the entries in it if it links to a directory

    The user's own link is followed and kept for init_configuration().
    A protected link is not followed.
    """
    if _is_settings_link(path) and not _protect_settings_links() and os.path.isdir(path):
        try:
            return [os.path.join(path, name) for name in os.listdir(path)]
        except OSError:
            return []
    return [path]


class Bleachbit(Gtk.Application):
    _window = None
    _shred_paths = None
    _auto_exit = False

    def __init__(self, uac=True, shred_paths=None, auto_exit=False,
                 instance_handover=True):

        application_id_suffix = self._init_windows_misc(
            auto_exit, shred_paths, uac)
        # Support pytest-xdist parallel workers by making application ID unique
        xdist_worker = os.environ.get('PYTEST_XDIST_WORKER', '')
        if xdist_worker:
            application_id_suffix += xdist_worker
        application_id = '{}{}'.format(
            'org.gnome.Bleachbit', application_id_suffix)
        flags = Gio.ApplicationFlags.FLAGS_NONE
        if shred_paths:
            # The paths would never reach an already running instance
            flags |= Gio.ApplicationFlags.NON_UNIQUE
        self._accept_handover = False
        if IS_WINDOWS:
            if Windows.shell.IsUserAnAdmin():
                # The session bus is shared with unelevated processes:
                # NON_UNIQUE drops only the well-known name, so keep the
                # elevated instance off the bus altogether
                flags |= Gio.ApplicationFlags.NON_UNIQUE
                os.environ['DBUS_SESSION_BUS_ADDRESS'] = 'disabled:'
                # A fontconfig restart claims too: it waits for its parent
                if instance_handover and not (shred_paths or auto_exit or xdist_worker):
                    # Single instance without the bus
                    if Windows.hand_over_to_elevated_instance():
                        sys.exit(0)
                    self._accept_handover = True
        Gtk.Application.__init__(
            self, application_id=application_id, flags=flags)
        GLib.set_prgname('org.bleachbit.BleachBit')
        # Before any widget exists, so nothing gets styled twice
        apply_dark_mode(options.get('dark_mode'))

        self._font_check_prompt_scheduled = False

        if auto_exit:
            # This is used for automated testing of whether the GUI can start.
            # It is called from assert_execute_console() in windows/setup.py
            self._auto_exit = True

        if shred_paths:
            self._shred_paths = shred_paths

        if IS_WINDOWS:
            # clean up nonce files https://github.com/bleachbit/bleachbit/issues/858
            import atexit
            atexit.register(Windows.cleanup_nonce)
            # atexit runs last in, first out
            atexit.register(bleachbit.log_startup_time,
                            'nonce cleanup started')
        bleachbit.log_startup_time('application created')

    def run(self, *args, **kwargs):
        """Run the GTK application."""
        rc = Gtk.Application.run(self, *args, **kwargs)
        bleachbit.log_startup_time('main loop exited')
        return rc

    def _init_windows_misc(self, auto_exit, shred_paths, uac):
        application_id_suffix = ''
        is_context_menu_executed = auto_exit and shred_paths
        if not IS_WINDOWS:
            return ''
        env_suffix = os.environ.pop('BLEACHBIT_APP_INSTANCE_SUFFIX', '')
        if env_suffix:
            application_id_suffix = env_suffix
        if Windows.elevate_privileges(uac):
            # privileges escalated in other process
            sys.exit(0)

        if is_context_menu_executed:
            # When we have a running application and executing the Windows
            # context menu command we start a new process with new application_id.
            # That is because the command line arguments of the context menu command
            # are not passed to the already running instance.
            application_id_suffix = 'ContextMenuShred'
        return application_id_suffix

    def build_app_menu(self):
        """Register the actions used by the application menu

        The menu itself is built by the headerbar code in GuiWindow.
        """
        from bleachbit.Language import setup_translation
        setup_translation()

        # set up mappings between <attribute name="action"> in app-menu.ui and methods in this class
        actions = {'shredFiles': self.cb_shred_file,
                   'shredFolders': self.cb_shred_folder,
                   'shredClipboard': self.cb_shred_clipboard,
                   'wipeEmptySpace': self.cb_wipe_empty_space,
                   'makeChaff': self.cb_make_chaff,
                   'shredQuit': self.cb_shred_quit,
                   'preferences': self.cb_preferences_dialog,
                   'systemInformation': self.system_information_dialog,
                   'help': self.cb_help,
                   'about': self.about}

        for action_name, callback in actions.items():
            action = Gio.SimpleAction.new(action_name, None)
            action.connect('activate', callback)
            self.add_action(action)

    def cb_help(self, action, param):
        """Callback for help"""
        GuiBasic.open_url(bleachbit.help_contents_url, self._window)

    def cb_make_chaff(self, action, param):
        """Callback to make chaff"""
        from bleachbit.GuiChaff import ChaffDialog
        cd = ChaffDialog(self._window)
        cd.run()

    def cb_shred_file(self, action, param):
        """Callback for shredding a file"""

        # get list of files
        # TRANSLATORS: Title of a file chooser dialog.
        paths = GuiBasic.browse_files(self._window, _("Choose files to shred"))
        if not paths:
            return
        GUI.shred_paths(self._window, paths)

    def cb_shred_folder(self, action, param):
        """Callback for shredding a folder"""

        # TRANSLATORS: Title of a folder chooser dialog.
        title = _("Choose folder to shred")
        # TRANSLATORS: Button label in a folder chooser dialog.
        button_label = _('_Delete')
        paths = GuiBasic.browse_folder(self._window,
                                       title,
                                       multiple=True,
                                       stock_button=button_label)
        if not paths:
            return
        GUI.shred_paths(self._window, paths)

    def cb_shred_clipboard(self, action, param):
        """Callback for menu option: shred paths from clipboard"""
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        # wait_for_targets() avoids GLib warnings from request_targets() when
        # the clipboard is empty.
        has_targets, targets = clipboard.wait_for_targets()
        if not has_targets:
            targets = []
        self.cb_clipboard_uri_received(clipboard, targets, None)

    def cb_clipboard_uri_received(self, clipboard, targets, _data):
        """Callback for when URIs are received from clipboard

        With GTK 3.18.9 on Windows, there was no text/uri-list in targets,
        but there is with GTK 3.24.34. However, Windows does not have
        get_uris().
        """
        shred_paths = get_clipboard_paths(clipboard, targets)
        # TRANSLATORS: Warning log message when attempting to paste files/folders to shred.
        not_found_msg = _('No paths found in clipboard.')
        if shred_paths:
            GUI.shred_paths(self._window, shred_paths,
                            should_clear_clipboard=True)
        else:
            logger.warning(not_found_msg)

    def cb_shred_quit(self, action, param):
        """Shred settings (for privacy reasons) and quit"""
        if IS_WINDOWS and _protect_settings_links():
            settings_dirs = [bleachbit.options_dir]
            if portable_mode:
                settings_dirs.append(bleachbit.personal_cleaners_dir)
            for path in settings_dirs:
                if _is_settings_link(path):
                    self._window.show_infobar(
                        # TRANSLATORS: "Shred" means securely delete. %s is the
                        # path of a symbolic link or Windows junction.
                        _("Skipped shredding the settings because this "
                          "path is a folder link: %s\n"
                          "Restart BleachBit without administrator privileges and try again.")
                        % path)
                    return

        # build a list of paths to delete
        paths = []
        if IS_WINDOWS and portable_mode:
            # in portable mode on Windows, the options directory includes
            # executables
            paths.append(bleachbit.options_file)
            for f in glob.glob(glob.escape(bleachbit.options_file) + '.bad*'):
                paths.append(f)
            # left behind if a save was interrupted
            for f in glob.glob(glob.escape(bleachbit.options_file) + '.*.tmp'):
                paths.append(f)
            if os.path.isdir(bleachbit.personal_cleaners_dir):
                paths.extend(_settings_paths(bleachbit.personal_cleaners_dir))
            for f in glob.glob(os.path.join(bleachbit.options_dir, "*.bz2")):
                paths.append(f)
        else:
            paths.extend(_settings_paths(bleachbit.options_dir))

        if not GUI.shred_paths(self._window, paths, shred_settings=True):
            logger.debug('Settings shred did not start')
            return

        # Quit the application through the idle loop to allow the worker
        # to delete the files.  Use the lowest priority because the worker
        # uses the standard priority. Otherwise, this will quit before
        # the files are deleted.
        #
        # Rebuild a minimal bleachbit.ini when quitting
        GLib.idle_add(self.quit, None, None, True,
                      priority=GLib.PRIORITY_LOW)

    def cb_wipe_empty_space(self, action, param):
        """callback to wipe empty space in arbitrary folder"""
        # TRANSLATORS: Title of a folder chooser dialog.
        title = _("Choose a folder")
        # TRANSLATORS: Button label in a folder chooser dialog.
        # Underscore is for accelerator key.
        button_label = _('_OK')
        path = GuiBasic.browse_folder(self._window,
                                      title,
                                      multiple=False,
                                      stock_button=button_label)
        if not path:
            # user cancelled
            return
        if self._window.refuse_if_busy():
            return

        backends['_gui'] = Cleaner.create_wipe_empty_space_cleaner(path)

        # execute
        operations = {'_gui': ['empty_space']}
        self._window.preview_or_run_operations(True, operations)

    def get_preferences_dialog(self):
        return self._window.get_preferences_dialog()

    def cb_preferences_dialog(self, action, param):
        """Callback for preferences dialog"""
        self._window.show_preferences_dialog()

    def get_about_dialog(self):
        # TRANSLATORS: Title of the 'About' dialog.
        dialog = Gtk.AboutDialog(comments=_("Program to clean unnecessary files"),
                                 copyright=bleachbit.APP_COPYRIGHT,
                                 program_name=APP_NAME,
                                 version=bleachbit.APP_VERSION,
                                 website=bleachbit.APP_URL,
                                 transient_for=self._window)
        try:
            with open(bleachbit.license_filename, encoding='utf-8') as f_license:
                dialog.set_license(f_license.read())
        except (IOError, TypeError):
            # TRANSLATORS: License text shown in the 'About' dialog.
            license_msg = _("GNU General Public License version 3 or later.\n"
                            "See https://www.gnu.org/licenses/gpl-3.0.txt")
            dialog.set_license(license_msg)
        # TRANSLATORS: Maintain the names of translators here.
        # Launchpad does this automatically for translations
        # typed in Launchpad. This is a special string shown
        # in the 'About' box.
        dialog.set_translator_credits(_("translator-credits"))
        if appicon_path and os.path.exists(appicon_path):
            icon = Gtk.Image.new_from_file(appicon_path)
            dialog.set_logo(icon.get_pixbuf())

        return dialog

    def about(self, _action, _param):
        """Create and show the about dialog"""
        dialog = self.get_about_dialog()
        dialog.run()
        dialog.destroy()

    def do_startup(self):
        bleachbit.log_startup_time('startup signal')
        Gtk.Application.do_startup(self)
        bleachbit.log_startup_time('GTK startup done')
        self.build_app_menu()
        if IS_WINDOWS:
            # GTK initialized before the saved language was applied. Windows
            # can resolve its direction even when GTK's catalogs are missing.
            direction = (Gtk.TextDirection.RTL
                         if Windows.is_locale_rtl(get_active_language_code())
                         else Gtk.TextDirection.LTR)
            Gtk.Widget.set_default_direction(direction)
        bleachbit.log_startup_time('app menu built')

    def quit(self, _action=None, _param=None, init_configuration=False):
        if self._window is None:
            # Ctrl+C while GUI() runs. Raising stops it before show_all(),
            # quit() covers a raise swallowed by a GTK callback
            Gtk.Application.quit(self)
            raise KeyboardInterrupt
        bleachbit.log_startup_time('quit requested')
        if init_configuration:
            # Rebuild the minimal configuration, especially for portable mode.
            try:
                if (IS_WINDOWS and _is_settings_link(bleachbit.options_dir)
                        and _protect_settings_links()):
                    logger.warning(
                        'Skipping configuration rebuild through a linked settings directory: %s',
                        bleachbit.options_dir)
                else:
                    bleachbit.Options.init_configuration()
            except Exception:
                # Do not write the old settings while the dialog is open
                # or when the application exits.
                options.cancel_pending_flush()
                logger.exception(
                    'Could not rebuild configuration after shredding settings')
                try:
                    GuiBasic.message_dialog(
                        self._window,
                        _("BleachBit could not reset its settings. "
                          "Some personal settings may remain on disk."))
                except Exception:
                    logger.exception('Could not show the settings reset error')
        else:
            # Flush any pending preference changes immediately instead of
            # relying on the delayed background timer (FLUSH_DELAY_SECS),
            # which would otherwise silently lose changes made shortly
            # before quitting (e.g. toggling a checkbox and closing the
            # app within a few seconds).
            options.commit()
        self._window.destroy()
        bleachbit.log_startup_time('window destroyed')

    def get_system_information_dialog(self):
        """Show system information dialog"""
        # TRANSLATORS: Title of the system information dialog.
        dialog = Gtk.Dialog(title=_("System information"),
                            transient_for=self._window)
        dialog.set_default_size(600, 400)
        txtbuffer = Gtk.TextBuffer()
        from bleachbit.SystemInformation import get_system_information
        txt = get_system_information()
        txtbuffer.set_text(txt)
        textview = Gtk.TextView.new_with_buffer(txtbuffer)
        textview.set_editable(False)
        swindow = Gtk.ScrolledWindow()
        swindow.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        swindow.add(textview)
        dialog.get_content_area().pack_start(swindow, True, True, 0)
        # TRANSLATORS: Button label in the system information dialog to
        # replace the username with a placeholder.
        dialog.add_buttons(_("Anonymize"), RESPONSE_ANONYMIZE,
                           Gtk.STOCK_COPY, RESPONSE_COPY,
                           Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        return (dialog, txt, txtbuffer)

    def system_information_dialog(self, _action, _param):
        from bleachbit.SystemInformation import anonymize_system_information
        dialog, txt, txtbuffer = self.get_system_information_dialog()
        dialog.show_all()
        while True:
            rc = dialog.run()
            if rc == RESPONSE_COPY:
                clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                current_text = txtbuffer.get_text(
                    txtbuffer.get_start_iter(),
                    txtbuffer.get_end_iter(),
                    True)
                clipboard.set_text(current_text, -1)
            elif rc == RESPONSE_ANONYMIZE:
                anonymized_txt = anonymize_system_information(txt)
                txtbuffer.set_text(anonymized_txt)
                # The button is single use.
                dialog.get_widget_for_response(
                    RESPONSE_ANONYMIZE).set_sensitive(False)
            else:
                break
        dialog.destroy()

    def do_activate(self):
        is_first_activation = not self._window
        if is_first_activation:
            try:
                self._window = GUI(
                    application=self, title=APP_NAME, auto_exit=self._auto_exit)
            except KeyboardInterrupt:
                # The half-built window is already in the app's list
                for window in self.get_windows():
                    window.destroy()
                return
        self._window.present()
        if is_first_activation and self._accept_handover:
            Windows.mark_instance_window(self._window)
        if self._shred_paths:
            # A later activation must not shred the same paths again
            if is_first_activation:
                GLib.idle_add(GUI.shred_paths, self._window,
                              self._shred_paths, priority=GLib.PRIORITY_LOW)
            # When we shred paths and auto exit with the Windows Explorer context menu command we close the
            # application in GUI.shred_paths, because if it is closed from here there are problems.
            # Most probably this is something related with how GTK handles idle quit calls.
        elif self._auto_exit:
            GLib.idle_add(self.quit,
                          priority=GLib.PRIORITY_LOW)
            print('Success')
        else:
            # Check for orphaned wipe files from interrupted operations
            GLib.idle_add(self._window.check_orphaned_wipe_files,
                          priority=GLib.PRIORITY_LOW)
            if IS_WINDOWS:
                GLib.idle_add(self._window.check_appdata_permissions,
                              priority=GLib.PRIORITY_LOW)

        self._maybe_prompt_font_check()

    def _should_show_font_check_dialog(self):
        """Determine whether to show the font check dialog on Windows."""
        if not IS_WINDOWS:
            return False
        if self._auto_exit:
            return False
        if self._shred_paths:
            return False
        # User made an explicit choice of a backend.
        if os.environ.get('PANGOCAIRO_BACKEND', ''):
            return False
        if options.get('use_fontconfig_backend'):
            return False
        if options.get('font_check_completed'):
            return False
        # Skip for CJK languages (Chinese, Japanese, Korean).
        # They do not support Arial font, and they seem not to
        # be affected by the font bug.
        lang = get_active_language_code()
        if lang.startswith(('zh', 'ja', 'ko')):
            return False
        return True

    def _maybe_prompt_font_check(self):
        """Schedule the font check dialog if needed."""
        if not self._should_show_font_check_dialog():
            return
        if self._font_check_prompt_scheduled:
            return
        self._font_check_prompt_scheduled = True
        GLib.idle_add(self._show_font_check_dialog,
                      priority=GLib.PRIORITY_DEFAULT_IDLE)

    def _show_font_check_dialog(self):
        """Show the font check dialog and handle the response."""
        if not IS_WINDOWS:
            return False
        if not self._window:
            return False
        # pylint: disable-next=possibly-used-before-assignment
        dialog = create_font_check_dialog(self._window)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.YES:
            options.set('font_check_completed', True)
        # pylint: disable-next=possibly-used-before-assignment
        elif response in (RESPONSE_TEXT_BLURRY, RESPONSE_TEXT_UNREADABLE):
            self._restart_with_fontconfig_backend()
        # If user dismisses the dialog, ask again next time.
        return False

    def _restart_with_fontconfig_backend(self):
        """Restart BleachBit with the fontconfig Pango backend."""
        from bleachbit import General
        executable = General.get_executable()
        if getattr(sys, 'frozen', False):
            cmd = [executable] + sys.argv[1:]
        else:
            script_path = os.path.abspath(sys.argv[0])
            cmd = [executable, script_path] + sys.argv[1:]
        logger.info('Restarting BleachBit with fontconfig backend: %s', cmd)
        env = os.environ.copy()
        env['PANGOCAIRO_BACKEND'] = 'fc'
        env['BLEACHBIT_APP_INSTANCE_SUFFIX'] = f'Restart{os.getpid()}'
        options.set('font_check_completed', True)
        options.set('use_fontconfig_backend', True)
        # The replacement waits for this one to exit, not hands over to it
        marked = IS_WINDOWS and Windows.unmark_instance_window(self._window)
        if General.run_external_nowait(cmd, env=env):
            self.quit()
        else:
            if marked:
                Windows.mark_instance_window(self._window)
            # This logs to the main application window
            logger.error('Failed to restart BleachBit with fontconfig backend')
            options.set('font_check_completed', False)
            options.set('use_fontconfig_backend', False)
