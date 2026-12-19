#!/usr/bin/env python3

# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Launcher
"""

import os
import sys


def _add_posix_share_to_path():
    """Setup path on POSIX systems for AppImage"""
    if os.name != 'posix':
        return
    # Add the appropriate share directory to sys.path so we can import bleachbit.
    # This must happen before importing from bleachbit.Bootstrap.
    #
    _launcher_dir = os.path.dirname(os.path.abspath(__file__))
    if not (os.path.isfile(os.path.join(_launcher_dir, 'bleachbit', '__init__.py')) and
            os.path.isfile(os.path.join(_launcher_dir, 'bleachbit', 'Unix.py'))):
        _appdir = os.environ.get('APPDIR')
        # `make install` defaults to <prefix>/bin and <prefix>/share
        _prefix_share = os.path.normpath(
            os.path.join(_launcher_dir, '..', 'share'))
        if _appdir:
            _share = os.path.normpath(os.path.join(_appdir, 'usr/share/'))
            if os.path.isfile(os.path.join(_share, 'bleachbit', '__init__.py')):
                sys.path.insert(0, _share)
        elif os.path.isfile(os.path.join(_prefix_share, 'bleachbit', '__init__.py')):
            sys.path.append(_prefix_share)
        elif os.path.isfile('/usr/share/bleachbit/__init__.py'):
            sys.path.append('/usr/share/')


def _report_gui_unavailable():
    """Explain why a launch without arguments does not open the GUI

    Exit when there is no terminal to show the command line help, like
    when started from a desktop menu.
    """
    if os.name != 'posix' or not (
            os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return
    from bleachbit.GtkShim import get_gtk_unavailable_reason, report_gui_startup_error
    has_terminal = any(stream and stream.isatty()
                       for stream in (sys.stdin, sys.stdout, sys.stderr))
    report_gui_startup_error(
        get_gtk_unavailable_reason(), show_dialog=not has_terminal)
    if not has_terminal:
        sys.exit(1)


def main():
    """Main entry point"""
    _add_posix_share_to_path()
    from bleachbit.Bootstrap import bootstrap, check_wayland_and_root
    bootstrap()

    # Check for GUI only when needed: this avoids a Gtk warning when
    # a display is not available.
    if len(sys.argv) == 1 or '--gui' in sys.argv:
        from bleachbit.GtkShim import is_gtk_available
        have_gui = is_gtk_available()
    else:
        have_gui = False

    # If no arguments provided and display is available, then
    # assume the user wants to start the GUI.
    # If Wayland is a problem and no explicit CLI args were provided,
    # then fall back to CLI.
    if 1 == len(sys.argv) and have_gui and not check_wayland_and_root():
        # Import GUI inside the condition for Linux packagers to
        # separate GUI into another package.
        import bleachbit.GuiApplication
        app = bleachbit.GuiApplication.Bleachbit()
        sys.exit(app.run(sys.argv))

    # Check for --tui flag before defaulting to CLI
    if '--tui' in sys.argv:
        sys.argv.remove('--tui')
        from bleachbit.tui.app import BleachBitTUI
        BleachBitTUI().run()
        return

    if 1 == len(sys.argv) and not have_gui:
        _report_gui_unavailable()

    # Either CLI args were provided or no display is available
    import bleachbit.CLI
    # If no args and defaulting to CLI, print usage information
    if 1 == len(sys.argv) and not have_gui:
        sys.argv.append('--help')
    try:
        bleachbit.CLI.process_cmd_line()
    except BrokenPipeError:
        # The downstream pipe consumer (e.g., `less`) closed before we
        # finished writing.  Redirect stdout to devnull to suppress the
        # secondary BrokenPipeError raised by the interpreter while
        # flushing stdout at shutdown, then exit with the conventional
        # SIGPIPE status (128 + 13).
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
        sys.exit(141)


if __name__ == '__main__':
    main()
