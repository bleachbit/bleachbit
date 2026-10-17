# vim: ts=4:sw=4:expandtab

# BleachBit
# Copyright (C) 2008-2025 Andrew Ziem
# https://www.bleachbit.org
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""
Logging
"""

import errno
import logging
import os
import stat
import sys


def is_debugging_enabled_via_cli():
    """Return boolean whether user required debugging on the command line"""
    if 'unittest' in sys.modules:
        return True
    if os.getenv('BLEACHBIT_DEBUG') in ('1', 'true', 'True'):
        # Set by the parent process when launching a child (e.g. the
        # memory-wiping child via systemd-run) so that the child inherits
        # the parent's --debug state, which sys.argv alone would not
        # reflect because the child is launched with python -c.
        return True
    return any(arg.startswith('--debug') for arg in sys.argv)


class NoFollowFileHandler(logging.FileHandler):
    """FileHandler that creates the log private and follows no link to it"""

    def _open(self):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | \
            getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0) | \
            getattr(os, 'O_NONBLOCK', 0)
        try:
            lst = os.lstat(self.baseFilename)
        except FileNotFoundError:
            lst = None
        # os.open() has no O_NOFOLLOW on Windows, so refuse a link there
        if lst is not None and (stat.S_ISLNK(lst.st_mode) or getattr(
                lst, 'st_reparse_tag', 0) & 0x20000000):
            raise PermissionError(
                errno.EACCES, 'refusing the debug log', self.baseFilename)
        fd = os.open(self.baseFilename, flags, 0o600)
        st = os.fstat(fd)
        # Not a file someone else left there for root to append to
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or (
                hasattr(os, 'geteuid') and os.geteuid() == 0
                and st.st_uid != 0):
            os.close(fd)
            raise PermissionError(
                errno.EACCES, 'refusing the debug log', self.baseFilename)
        # FileHandler takes no errors argument before Python 3.9
        return open(fd, self.mode, encoding=self.encoding,
                    errors=getattr(self, 'errors', None))


class DelayLog:
    def __init__(self):
        self.queue = []
        self.msg = ''
        self.drained = False

    def read(self):
        yield from self.queue
        self.queue = []
        # The GUI reads once and then shows log records itself, but the
        # console handler keeps writing here.
        self.drained = True

    def write(self, msg):
        if self.drained:
            return
        self.msg += msg
        if self.msg and self.msg[-1] == '\n':
            self.queue.append(self.msg)
            self.msg = ''


def init_log():
    """Set up the root logger

    This is one of the first steps in __init___
    """
    logger = logging.getLogger('bleachbit')
    # On Microsoft Windows when running frozen without the console,
    # avoid py2exe redirecting stderr to bleachbit.exe.log by not
    # writing to stderr because py2exe redirects stderr to a file.
    #
    # sys.frozen = 'console_exe' means the console is shown, which
    # does not require special handling.
    if hasattr(sys, 'frozen') and sys.frozen == 'windows_exe':  # pylint: disable=no-member
        sys.stderr = DelayLog()

    # debug if command line asks for it or if this a non-final release
    if is_debugging_enabled_via_cli():
        logger.setLevel(logging.DEBUG)
    else:
        logger.setLevel(logging.INFO)
    logger_sh = logging.StreamHandler()
    console_formatter = logging.Formatter('%(message)s')
    logger_sh.setFormatter(console_formatter)
    logger.addHandler(logger_sh)

    # If --debug-log parameter was passed, set up the file handler here instead
    # of in CLI.py, so logs are captured from the very beginning.
    debug_log_path = None
    for i, arg in enumerate(sys.argv):
        # --debug-log /path/file format (space delimited)
        if arg == '--debug-log' and i + 1 < len(sys.argv):
            debug_log_path = sys.argv[i + 1]
            break
        # --debug-log=/path/file format (delimited with equals sign)
        if arg.startswith('--debug-log='):
            debug_log_path = arg.split('=', 1)[1]
            break

    if debug_log_path:
        try:
            # Private, as it may hold paths and the username, and not
            # through a link another user left at the path
            file_handler = NoFollowFileHandler(
                debug_log_path, encoding='utf-8')
        except OSError as e:
            logger.error('Cannot open debug log: %s', e)
            return logger
        # Keep lines with undecodable paths. FileHandler takes no errors
        # argument before Python 3.9.
        file_handler.stream.reconfigure(errors='backslashreplace')
        # Always use DEBUG level for log file.
        file_handler.setLevel(logging.DEBUG)
        # removed: %(name)s
        file_formatter = logging.Formatter(
            '%(asctime)s -  %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
        logger.debug('Debug log file initialized at %s', debug_log_path)

    return logger


def set_root_log_level(is_debug=False):
    """Adjust the root log level

    This runs later in the application's startup process when the
    configuration is loaded or after a change via the GUI.
    """
    root_logger = logging.getLogger('bleachbit')
    is_debug_effective = is_debug or is_debugging_enabled_via_cli()
    root_logger.setLevel(logging.DEBUG if is_debug_effective else logging.INFO)


class GtkLoggerHandler(logging.Handler):
    def __init__(self, append_text):
        logging.Handler.__init__(self)
        self.append_text = append_text
        self.msg = ''
        self.update_log_level()

    def update_log_level(self):
        """Set the log level"""
        from bleachbit.Options import options
        if is_debugging_enabled_via_cli() or options.get('debug'):
            self.min_level = logging.DEBUG
        else:
            self.min_level = logging.WARNING

    def emit(self, record):
        if record.levelno < self.min_level:
            return
        tag = 'error' if record.levelno >= logging.WARNING else None
        msg = record.getMessage()
        if record.exc_text:
            msg = msg + '\n' + record.exc_text
        self.append_text(msg + '\n', tag)

    def write(self, msg):
        self.msg += msg
        if self.msg and self.msg[-1] == '\n':
            tag = None
            self.append_text(self.msg, tag)
            self.msg = ''
