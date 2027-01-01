# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Command line interface
"""

import contextlib
import errno
import logging
import optparse
import os
import signal
import sys
import threading

from bleachbit.Cleaner import backends, create_simple_cleaner, register_cleaners
from bleachbit.General import sanitize_surrogates
from bleachbit import APP_VERSION, stdout_encoding, IS_WINDOWS, log_startup_time
from bleachbit import SystemInformation, Options, Worker
from bleachbit.Bootstrap import bootstrap
from bleachbit.Language import get_text as _
from bleachbit.Log import set_root_log_level

logger = logging.getLogger(__name__)
log_startup_time('CLI imported')

_OUTPUT_CLOSED_ERRNOS = {errno.EINVAL, errno.EPIPE}


def _write_update_output(value):
    """Write output to stdout"""
    sys.stdout.write(f"{value}\n")


def _noop():
    """Do nothing"""
    return None


@contextlib.contextmanager
def _interrupt_on_termination():
    """Treat SIGTERM and SIGHUP as Ctrl+C so finally blocks and atexit run"""
    def raise_interrupt(_signum, _frame):
        raise KeyboardInterrupt
    # Leave ignored signals alone, e.g. SIGHUP under nohup
    names = [name for name in ('SIGTERM', 'SIGHUP', 'SIGBREAK')
             if hasattr(signal, name)
             and signal.getsignal(getattr(signal, name)) is not signal.SIG_IGN]
    old_handlers = {name: signal.signal(getattr(signal, name), raise_interrupt)
                    for name in names}
    try:
        yield
    finally:
        for name, handler in old_handlers.items():
            signal.signal(getattr(signal, name), handler)


class _TerminalBatch:
    """Write lines to a terminal in batches, at most 50 ms after each

    A terminal, the Windows console most of all, takes far longer for
    one write per line than for a few large writes.
    """
    interval = 0.05

    def __init__(self):
        self.closed = False
        self._lines = []
        self._error = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.wait(self.interval):
            self.flush()

    def add(self, line):
        """Queue a line, raising a write error an earlier flush kept"""
        with self._lock:
            self._raise_error()
            if not self.closed:
                self._lines.append(line)

    def flush(self):
        """Write the queued lines"""
        with self._lock:
            lines, self._lines = self._lines, []
            if not lines or self.closed:
                return
            try:
                sys.stdout.write('\n'.join(lines) + '\n')
                sys.stdout.flush()
            except BrokenPipeError:
                self.closed = True
            except OSError as e:
                if e.errno in _OUTPUT_CLOSED_ERRNOS:
                    self.closed = True
                else:
                    # The timer thread cannot raise it to the worker
                    self._error = e

    def _raise_error(self):
        if self._error is not None:
            error, self._error = self._error, None
            raise error

    def close(self, raise_error=True):
        """Stop the timer and write what is left"""
        self._stop.set()
        self._thread.join()
        self.flush()
        if raise_error:
            self._raise_error()


class _FlushFirst:
    """A stream that writes the queued lines of a batch before its own"""

    def __init__(self, stream, batch):
        self._stream = stream
        self._batch = batch

    def write(self, text):
        """Keep stderr in order with the queued stdout lines"""
        self._batch.flush()
        return self._stream.write(text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


@contextlib.contextmanager
def _batched_output(cb):
    """On the Windows console, batch the lines of cb, before stderr

    Only Windows: the timer thread must not be running when the memory
    wipe forks on Linux.
    """
    try:
        terminal = IS_WINDOWS and not cb.quiet and sys.stdout.isatty()
    except (AttributeError, OSError, ValueError):
        terminal = False
    if not terminal:
        yield
        return
    batch = _TerminalBatch()
    stderr = sys.stderr
    proxy = _FlushFirst(stderr, batch)
    handlers = [handler for handler in logging.getLogger('bleachbit').handlers
                if isinstance(handler, logging.StreamHandler)
                and handler.stream is stderr]
    for handler in handlers:
        handler.setStream(proxy)
    sys.stderr = proxy
    cb.batch = batch

    def restore():
        cb.batch = None
        sys.stderr = stderr
        for handler in handlers:
            handler.setStream(stderr)

    try:
        yield
    except BaseException:
        restore()
        # Keep the exception already on its way out
        batch.close(raise_error=False)
        raise
    restore()
    batch.close()


class CliCallback:
    """Command line's callback passed to Worker"""

    def __init__(self, quiet=False):
        self.quiet = quiet
        self._output_closed = False
        # A _TerminalBatch while preview_or_clean() writes to a terminal
        self.batch = None

    def append_text(self, msg, _tag=None):
        """Write text to the terminal"""
        msg = sanitize_surrogates(msg)
        if self.quiet or self._output_closed:
            return
        line = msg.strip('\n').encode(stdout_encoding,
                                      errors='replace').decode(stdout_encoding)
        if self.batch is not None:
            self.batch.add(line)
            self._output_closed = self.batch.closed
            return
        try:
            print(line)
        except BrokenPipeError:
            self._output_closed = True
        except OSError as e:
            if e.errno in _OUTPUT_CLOSED_ERRNOS:
                self._output_closed = True
                return
            raise

    def update_progress_bar(self, status):
        """Not used"""

    def update_total_size(self, size):
        """Not used"""

    def update_item_size(self, op, opid, size):
        """Not used"""

    def worker_done(self, worker, really_delete):
        """Not used"""


def cleaners_list():
    """Yield each cleaner-option pair"""
    list(register_cleaners())
    for key in sorted(backends):
        c_id = backends[key].get_id()
        for (o_id, _o_name) in backends[key].get_options():
            yield f"{c_id}.{o_id}"


def list_cleaners():
    """Display available cleaners"""
    for cleaner in cleaners_list():
        print(cleaner)


def preview_or_clean(operations, really_clean, quiet=False):
    """Preview deletes and other changes, and return False on failure"""
    cb = CliCallback(quiet)
    try:
        worker = Worker.Worker(cb, really_clean, operations)
        with _interrupt_on_termination(), _batched_output(cb):
            for ret in worker.run():
                if not ret:
                    break
    except BrokenPipeError:
        # Propagate to the top-level handler (e.g., when the downstream
        # pipe consumer like `less` or `head` closes early).
        raise
    except Exception:
        logger.exception('Failed to clean')
        return False
    # The worker counts individual failures and continues with the next item.
    return worker.total_errors == 0


def args_to_operations_list(preset, all_but_warning):
    """For --preset and --all-but-warning return list of operations as list

    Example return: ['google_chrome.cache', 'system.tmp']
    """
    args = []
    if not backends:
        list(register_cleaners())
    if not backends:
        raise RuntimeError('no cleaners registered')
    for key in sorted(backends):
        c_id = backends[key].get_id()
        for (o_id, _o_name) in backends[key].get_options():
            # restore presets from the GUI
            if preset and Options.options.get_tree(c_id, o_id):
                args.append('.'.join([c_id, o_id]))
            elif all_but_warning and not backends[c_id].get_warning(o_id):
                args.append('.'.join([c_id, o_id]))
    return args


def args_to_operations(args, preset, all_but_warning, excludes=None):
    """Convert command-line arguments to a dictionary of operations

    Args:
        args: List of cleaner.option strings (e.g., ['system.tmp', 'firefox.cache'])
        preset: Boolean indicating whether to use saved preset operations
        all_but_warning: Boolean indicating whether to include all non-warning operations
        excludes: Optional list of cleaner.option strings to remove from operations

    Returns:
        Dictionary mapping cleaner IDs to lists of option IDs
        Example: {'system': ['tmp'], 'firefox': ['cache']}
    """
    list(register_cleaners())
    operations = {}
    if not args:
        args = []

    if excludes is None:
        excludes = []
    positive_args = set(
        args + args_to_operations_list(preset, all_but_warning))

    def fix_deprecated(cid, oid):
        if 'system' == cid and 'free_disk_space' == oid:
            logger.info(
                "Change 'system.free_disk_space' (deprecated) to 'system.empty_space'")
            return 'empty_space'
        return oid

    # TRANSLATORS: Error shown on CLI, and %s is the name of a cleaning action
    not_valid_cleaner_msg = _("not a valid cleaner: %s")

    for arg in positive_args:
        parts = arg.split('.')
        if 2 != len(parts):
            logger.warning(not_valid_cleaner_msg, arg)
            continue
        (cleaner_id, option_id) = parts
        # enable all options (for example, firefox.*)
        if '*' == option_id:
            if cleaner_id not in backends:
                logger.warning(not_valid_cleaner_msg, arg)
                continue
            if cleaner_id in operations:
                del operations[cleaner_id]
            operations[cleaner_id] = [
                option_id2
                for (option_id2, _o_name) in backends[cleaner_id].get_options()
            ]
            continue
        # backwards compatibility
        option_id = fix_deprecated(cleaner_id, option_id)
        if cleaner_id not in backends or option_id not in backends[cleaner_id].options:
            logger.warning(not_valid_cleaner_msg, arg)
            continue
        # add the specified option
        if cleaner_id not in operations:
            # initialize list of options for this cleaner
            operations[cleaner_id] = []
        if option_id not in operations[cleaner_id]:
            # add option to list
            operations[cleaner_id].append(option_id)

    for arg in excludes:
        if '*' in arg or '?' in arg:
            # TRANSLATORS: Error shown on CLI, and %s is the name of a cleaning action
            wildcard_msg = _("Wildcard characters are not allowed "
                             "in --except: %s")
            logger.error(wildcard_msg, arg)
            # Exit to avoid over-cleaning.
            sys.exit(1)
        parts = arg.split('.')
        if 2 != len(parts):
            logger.error(not_valid_cleaner_msg, arg)
            # Exit to avoid over-cleaning.
            sys.exit(1)
        (cleaner_id, option_id) = parts
        option_id = fix_deprecated(cleaner_id, option_id)
        if cleaner_id not in backends:
            logger.error(not_valid_cleaner_msg, arg)
            # Exit to avoid over-cleaning.
            sys.exit(1)
        if option_id not in backends[cleaner_id].options:
            if option_id in backends[cleaner_id].inactive_options:
                # Only another system has it, so there is nothing to protect
                continue
            logger.warning(not_valid_cleaner_msg, arg)
            if cleaner_id in operations:
                # Fail closed: drop the cleaner rather than clean what
                # the user tried to protect.
                logger.warning(
                    # TRANSLATORS: Command-line warning. %s is a cleaner ID,
                    # such as firefox. All options for this cleaner are skipped.
                    # Do not translate variables.
                    _("Skipping cleaner %s"), cleaner_id)
                del operations[cleaner_id]
            continue
        if cleaner_id in operations and option_id in operations[cleaner_id]:
            operations[cleaner_id].remove(option_id)
            if not operations[cleaner_id]:
                del operations[cleaner_id]

    for (k, v) in operations.items():
        operations[k] = sorted(v)
    return operations


def _split_excludes(values):
    excludes = []
    for value in values:
        if value is None:
            continue
        excludes.extend(item.strip()
                        for item in value.split(',') if item.strip())
    return excludes


def parse_cmd_line(argv=None):
    """Parse the command line and return parser, options, args, and excludes."""

    # TRANSLATORS: This is the command line usage.  Don't translate
    # %prog, but do translate options, cleaner, and option.
    # Don't translate and add "usage:" - it gets added by Python.
    # More information about the command line is here
    # https://www.bleachbit.org/documentation/command-line
    usage = _("usage: %prog [options] cleaner.option1 [cleaner.option2 ...]")
    parser = optparse.OptionParser(usage)

    parser.add_option("-l", "--list-cleaners", action="store_true",
                      # TRANSLATORS: Help for the --list-cleaners command on the CLI,
                      # and 'list' is a verb
                      help=_("list cleaners"))
    parser.add_option("-p", "--preview", action="store_true",
                      # TRANSLATORS: Help for the --preview command on the CLI,
                      # and 'preview' is a verb
                      help=_("preview files to be deleted and other changes"))
    parser.add_option("-c", "--clean", action="store_true",
                      # TRANSLATORS: Help for the --clean command on the CLI
                      help=_("run cleaners to delete files and make other permanent changes"))
    parser.add_option("-s", "--shred", action="store_true",
                      # TRANSLATORS: Help for the --shred command on the CLI,
                      # and 'shred' is a verb
                      help=_("shred specific files or folders"))
    parser.add_option("-w", "--wipe-empty-space", "--wipe-free-space",
                      action="store_true", dest="wipe_empty_space",
                      # TRANSLATORS: Help for the --wipe-empty-space
                      # command on the CLI, and 'wipe' is a verb
                      help=_("wipe empty space in the given paths"))
    parser.add_option("-o", "--overwrite", action="store_true",
                      # TRANSLATORS: Help for the --overwrite option on the CLI,
                      # and 'overwrite' is a verb
                      help=_("overwrite files to hide contents"))
    parser.add_option("--gui", action="store_true",
                      # TRANSLATORS: Help for the --gui option on the CLI,
                      # and 'launch' is a verb
                      help=_("launch the graphical interface"))
    parser.add_option("--preset", action="store_true",
                      # TRANSLATORS: Help for the --preset option on the CLI,
                      # and 'use' is a verb, referring to enabling options set earlier.
                      help=_("use options set in the graphical interface"))
    parser.add_option("--all-but-warning", action="store_true",
                      # TRANSLATORS: Help for the --all-but-warning option on the CLI,
                      # and 'enable' is a verb.
                      help=_("enable all options that do not have a warning"))
    parser.add_option("--except", dest="excludes", action="append", default=[],
                      # TRANSLATORS: Help for the --except option on the CLI,
                      # and 'exclude' is a verb.
                      help=_("exclude cleaner options (can be repeated, comma-separated)"))

    parser.add_option('--debug',
                      # TRANSLATORS: Help for the --debug option on the CLI,
                      # and 'set' is a verb.
                      help=_("set log level to verbose"), action="store_true")
    # TRANSLATORS: Help for --debug-log option on the CLI.
    parser.add_option('--debug-log', help=_("log debug messages to file"))
    parser.add_option("--sysinfo", action="store_true",
                      # TRANSLATORS: Help for --sysinfo option on the CLI.
                      help=_("show system information"))
    parser.add_option("-v", "--version", action="store_true",
                      # TRANSLATORS: Help for --version option on the CLI.
                      help=_("output version information and exit"))
    parser.add_option('--pot', action='store_true',
                      help=optparse.SUPPRESS_HELP)
    parser.add_option("--no-delete-confirmation", action="store_false",
                      dest="delete_confirmation",
                      help=optparse.SUPPRESS_HELP)
    parser.add_option("--no-load-cleaners", action="store_false",
                      dest="load_cleaners",
                      help=optparse.SUPPRESS_HELP)
    parser.add_option("--no-check-online-updates", action="store_false",
                      dest="check_online_updates",
                      help=optparse.SUPPRESS_HELP)
    parser.add_option("--no-first-start", action="store_false",
                      dest="first_start",
                      help=optparse.SUPPRESS_HELP)

    if IS_WINDOWS:
        # TRANSLATORS: Help for --no-uac option on the CLI.
        uac_help = _("do not prompt for administrator privileges")
        parser.add_option("--no-uac", action="store_true", help=uac_help)

        parser.add_option('--uac-sid-token', help=optparse.SUPPRESS_HELP)
        parser.add_option("--update-winapp2", action="store_true",
                          # TRANSLATORS: Help for --update-winapp2 command on the CLI.
                          help=_("update winapp2.ini, if a new version is available"))
        # Build-time smoke test for the bundled native extension.
        parser.add_option('--psutil-check', action='store_true',
                          help=optparse.SUPPRESS_HELP)

    # added for testing py2exe build
    # https://github.com/bleachbit/bleachbit/commit/befe244efee9b2d4859c6b6c31f8bedfd4d85aad#diff-b578cd35e15095f69822ebe497bf8691da1b587d6cc5f5ec252ff4f186dbed56
    parser.add_option('--exit', action='store_true',
                      help=optparse.SUPPRESS_HELP)

    # Build-time smoke test for network stack
    parser.add_option('--comms-check', action='store_true',
                      help=optparse.SUPPRESS_HELP)

    # some workaround for context menu added here
    # https://github.com/bleachbit/bleachbit/commit/b09625925149c98a6c79e278c35d5995e7526993
    def expand_context_menu_option(_option, _opt, _value, parser):
        setattr(parser.values, 'gui', True)
        setattr(parser.values, 'exit', True)
        setattr(parser.values, 'load_cleaners', False)
        setattr(parser.values, 'check_online_updates', False)
        setattr(parser.values, 'first_start', False)
    parser.add_option("--context-menu", action="callback", callback=expand_context_menu_option,
                      help=optparse.SUPPRESS_HELP)

    (options, args) = parser.parse_args(args=argv)
    excludes = _split_excludes(options.excludes)
    return parser, options, args, excludes


def process_cmd_line():
    """Parse the command line and execute given commands."""

    parser, options, args, excludes = parse_cmd_line()
    log_startup_time('command line parsed')

    for opt in ('delete_confirmation', 'load_cleaners',
                'check_online_updates', 'first_start'):
        if hasattr(options, opt) and getattr(options, opt) is not None:
            Options.options.set_override(opt, getattr(options, opt))

    cmd_list = (options.list_cleaners,
                options.clean,
                options.preview,
                options.shred,
                options.wipe_empty_space)
    cmd_count = sum(x is True for x in cmd_list)
    if cmd_count > 1:
        logger.error(
            # TRANSLATORS: Error message shown on CLI.
            _('Specify only one of these commands: --list-cleaners, --wipe-empty-space, '
              '--preview, --clean, --shred'))
        sys.exit(1)

    did_something = False
    if options.debug:
        # Debug is set in __init__ so it takes effect earlier.
        # Also, set the override.
        Options.options.set_override('debug', True)
    elif options.preset:
        # but if --preset is given, check if GUI option sets debug
        if Options.options.get('debug'):
            set_root_log_level(Options.options.get('debug'))
            logger.debug("Debugging is enabled in GUI settings.")
    if options.debug_log:
        # File handler is already set up in Log.py init_log() function
        # Just add system information to the log
        logger.info(SystemInformation.get_system_information())
    if options.version:
        version_message = f"""
BleachBit version {APP_VERSION}
Copyright (C) 2008-2026 Andrew Ziem.  All rights reserved.
License GPLv3+: GNU GPL version 3 or later <https://www.gnu.org/licenses/gpl-3.0.html>.
This is free software: you are free to change and redistribute it.
There is NO WARRANTY, to the extent permitted by law.
"""
        print(version_message)
        sys.exit(0)
    if options.comms_check:
        from bleachbit import Network
        sys.exit(Network.comms_check())
    if IS_WINDOWS and options.psutil_check:
        import psutil
        print(f"psutil imported: {psutil.__version__}")
        sys.exit(0)
    update_check_succeeded = False
    if IS_WINDOWS and options.update_winapp2:
        from bleachbit import Update
        # TRANSLATORS: Log message on the CLI.
        logger.info(_("Checking online for updates to winapp2.ini"))
        update_check_succeeded = Update.check_updates(
            False, True, _write_update_output, _noop) is not None
        # updates can be combined with --list-cleaners, --preview, --clean
        did_something = True
    if not options.gui and not update_check_succeeded:
        # The CLI does not run the online update check (except for
        # --update-winapp2 above), so fall back to the offline
        # outdated-build notice. With --gui, the GUI shows it instead.
        notice = SystemInformation.get_outdated_build_notice()
        if notice:
            logger.warning(notice)
    if options.list_cleaners:
        list_cleaners()
        sys.exit(0)
    if options.pot:
        from bleachbit.CleanerML import create_pot
        try:
            create_pot()
        except RuntimeError as e:
            logger.error(str(e))
            sys.exit(1)
        sys.exit(0)
    if options.wipe_empty_space:
        if len(args) < 1:
            # TRANSLATORS: Error message on the CLI.
            logger.error(_("No directories given for --wipe-empty-space"))
            sys.exit(1)
        # TRANSLATORS: Log message on the CLI.
        logger.info(_("Wiping empty space can take a long time."))
        had_error = False
        for wipe_path in args:
            # TRANSLATORS: Shows activity in the CLI, and %s is the path to the directory.
            logger.info(_("Wipe empty space in %s"), wipe_path)
            # wipe_path() only logs this, so check here to set the exit status
            if not os.path.isdir(wipe_path):
                logger.error(
                    # TRANSLATORS: Error message on the CLI. %s is the path to wipe.
                    _("Path to wipe must be an existing directory: %s"), wipe_path)
                had_error = True
                continue
            import bleachbit.Wipe
            try:
                with _interrupt_on_termination():
                    for _ret in bleachbit.Wipe.wipe_path(wipe_path):
                        pass
            except OSError as e:
                # Do not let one bad path abort the remaining ones.
                logger.error('%s: %s', wipe_path, e)
                had_error = True
        sys.exit(1 if had_error else 0)
    operations = {}
    if options.preview or options.clean:
        operations = args_to_operations(
            args, options.preset, options.all_but_warning, excludes)
        if not operations:
            # TRANSLATORS: Error message on the CLI.
            logger.error(_("No operations selected. Specify cleaner options."))
            sys.exit(1)
    if options.overwrite:
        if not options.clean or options.shred:
            logger.warning(
                # TRANSLATORS: '--overwrite' and '--clean' are command line options
                _("--overwrite is intended only for use with --clean"))
        Options.options.set_override('shred', True)
    if options.clean or options.preview:
        sys.exit(0 if preview_or_clean(operations, options.clean) else 1)
    if options.gui:
        from bleachbit.Bootstrap import check_wayland_and_root
        if check_wayland_and_root():
            sys.exit(1)
        try:
            import bleachbit.GuiApplication
        except RuntimeError as e:
            from bleachbit.GtkShim import report_gui_startup_error
            # Scripts can run --gui with a display and no terminal. Reserve
            # the blocking Zenity dialog for desktop launches without arguments.
            report_gui_startup_error(e, show_dialog=IS_WINDOWS)
            sys.exit(1)
        enable_uac = IS_WINDOWS and not options.no_uac
        app = bleachbit.GuiApplication.Bleachbit(
            uac=enable_uac, shred_paths=args, auto_exit=options.exit)
        sys.exit(app.run())
    if options.shred:
        # delete arbitrary files without GUI
        Options.options.set_override('first_start', False)
        # create a temporary cleaner object
        backends['_gui'] = create_simple_cleaner(args)
        operations = {'_gui': ['files']}
        sys.exit(0 if preview_or_clean(operations, True) else 1)
    if options.sysinfo:
        print(SystemInformation.get_system_information())
        sys.exit(0)
    if not did_something:
        parser.print_help()


if __name__ == '__main__':
    bootstrap()
    process_cmd_line()
