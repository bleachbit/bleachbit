# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Perform the preview or delete operations
"""

# standard imports
import errno
import logging
import math
import os
import sys
import time
import warnings

# first party imports
from bleachbit import Command, DeepScan, FileUtilities, IS_WINDOWS
from bleachbit.Action import FileActionProvider
from bleachbit.Cleaner import backends
from bleachbit.Constant import empty_space_warning
from bleachbit.GtkShim import ignore_pygobject_asyncio_warnings
from bleachbit.Language import get_text as _, nget_text as ngettext
from bleachbit.FileUtilities import close_delete_parent_lock
from bleachbit.Process import process_cache

if IS_WINDOWS:
    from bleachbit import Windows

logger = logging.getLogger(__name__)

# Delayed ops run last, sorted ascending: memory, then empty space
_DELAY_PRIORITY = {'empty_space': 100, 'memory': 99}


def _path_key(cmd):
    """Return one key for the ways actions can spell a command's path"""
    path = getattr(cmd, 'path', None)
    if not path or not isinstance(path, str):
        return None
    return os.path.normcase(os.path.normpath(path))


def format_minutes_remaining(msg2, eta_mins):
    """Format the localized time-remaining message.

    Some translations (e.g., Arabic and Hebrew) intentionally omit the
    %d placeholder for certain plural forms, so tolerate a failed
    formatting and show the message as-is. (Issue #2305)
    """
    try:
        return msg2 % eta_mins
    except (TypeError, ValueError):
        return msg2


class Worker:

    """Perform the preview or delete operations"""

    def __init__(self, ui, really_delete, operations):
        """Create a Worker

        ui: an instance with methods
            append_text()
            update_progress_bar()
            update_total_size()
            update_item_size()
            worker_done()
        really_delete: (boolean) preview or make real changes?
        operations: dictionary where operation-id is the key and
            operation-id are values
        """
        self.ui = ui
        self.really_delete = really_delete
        assert isinstance(operations, dict)
        self.operations = operations
        self.size = 0
        self.total_bytes = 0
        self.total_deleted = 0
        self.total_errors = 0
        self.total_special = 0  # special operations
        self.yield_time = None
        self.is_aborted = False
        if not self.operations:
            raise RuntimeError("No work to do")
        if really_delete:
            import bleachbit
            from bleachbit.Options import options
            if options.read_error:
                raise RuntimeError(
                    # TRANSLATORS: %(error)s is the read error, and %(file)s
                    # is the settings file path. Do not translate the
                    # placeholder names.
                    _("Cleaning did not start because the settings file "
                      "could not be read: %(error)s\n"
                      "To reset the settings, rename or delete this file: %(file)s")
                    % {'error': options.read_error,
                       'file': bleachbit.options_file})
        # A folder can have been replaced since the last run
        FileUtilities.clear_path_spellings()

    def abort(self):
        """Stop the preview/cleaning operation"""
        self.is_aborted = True

    def print_exception(self, operation):
        """Display exception"""
        # TRANSLATORS: This indicates an error.  The special keyword
        # %(operation)s will be replaced by 'firefox' or 'opera' or
        # some other cleaner ID.  The special keyword %(msg)s will be
        # replaced by a message such as 'Permission denied.'
        err = _("Exception while running operation '%(operation)s': '%(msg)s'") \
            % {'operation': operation, 'msg': str(sys.exc_info()[1])}

        logger.error(err, exc_info=True)
        self.total_errors += 1

    def execute(self, cmd, operation_option):
        """Execute or preview the command"""
        ret = None
        try:
            for ret in cmd.execute(self.really_delete):
                if ret is True or isinstance(ret, tuple):
                    # Temporarily pass control to the GTK idle loop,
                    # allow user to abort, and
                    # display progress (if applicable).
                    yield ret
                if self.is_aborted:
                    return
        except SystemExit:
            logger.debug('%s raised SystemExit, which we do not honor', cmd)
        except Exception as e:
            # pylint: disable-next=possibly-used-before-assignment
            if IS_WINDOWS and isinstance(e, Windows.UnsafeDeletePathError):
                logger.error(
                    # TRANSLATORS: %s is the path of the item not deleted.
                    # The target folder is where the link points.
                    _("Skipped deleting %s because its folder path could not "
                      "be verified. If the path includes a folder link, "
                      "use the item's path in the target folder."),
                    FileUtilities.extended_path_undo(e.filename))
            elif isinstance(e, OSError) and e.errno == errno.ENOENT:
                # ENOENT (Error NO ENTry) means file not found.
                # Normalize Windows extended paths (\\?\) before logging
                # so the user sees the canonical form and tests avoid
                # double-backslash sequences.
                filename = e.filename
                if IS_WINDOWS and filename:
                    filename = FileUtilities.extended_path_undo(filename)
                # Do not show traceback.
                logger.error(_("File not found: %s"), filename)
            elif isinstance(e, OSError) and e.errno in (
                    errno.EACCES, errno.ELOOP, errno.ENOTDIR):
                # EACCES means access denied; ELOOP and ENOTDIR also occur when
                # O_NOFOLLOW refuses a symlink swapped in for a file or dir.
                # Do not show traceback.
                if e.strerror == "Access denied in delete_locked_file()":
                    # This comes from Windows.delete_locked_file()
                    logger.error(
                        _("Access denied when flagging file for later delete: %s"), e.filename)
                elif e.strerror == "Access denied in delete_registry_value()":
                    # This comes from Windows.delete_registry_value()
                    logger.error(
                        _("Access denied when deleting registry value: %s"), e.filename)
                elif e.strerror == "Access denied in delete_registry_key()":
                    # This comes from Windows.delete_registry_key()
                    logger.error(
                        _("Access denied when deleting registry key: %s"), e.filename)
                else:
                    logger.error(_("Access denied: %s"), e.filename)
            elif (e.__class__.__module__ == 'sqlite3'
                  and e.__class__.__name__ == 'OperationalError'
                  and str(e).startswith('database is locked')):
                logger.error(_("Database is locked: %s"),
                             getattr(cmd, 'path', cmd))
            else:
                # For other errors, show the traceback.
                # TRANSLATORS: The special keyword {operation_option} will be
                # replaced by a cleaner and option such as 'firefox.cache'.
                # The special keyword {command} will be replaced by the
                # cleaning action that failed. Do not translate the placeholders.
                msg = _('Error: {operation_option}: {command}')
                # Strings only: a translation could walk an object's
                # attributes into the log
                data = {'command': str(cmd),
                        'operation_option': str(operation_option)}
                logger.error(msg.format(**data), exc_info=True)
            self.total_errors += 1
        else:
            if ret is None:
                return
            if isinstance(ret['size'], int):
                size = FileUtilities.bytes_to_human(ret['size'])
                self.size += ret['size']
                self.total_bytes += ret['size']
            else:
                size = "?B"

            path = ret['path'] or ''

            line = "%s %s %s\n" % (ret['label'], size, path)
            self.total_deleted += ret['n_deleted']
            self.total_special += ret['n_special']
            if ret['label']:
                # the label may be a hidden operation
                # (e.g., win.shell.change.notify)
                self.ui.append_text(line)
            if ret.get('message'):
                # Optional reason, such as why a file was skipped
                self.ui.append_text(ret['message'] + '\n')

    def clean_operation(self, operation):
        """Perform a single cleaning operation"""
        operation_options = self.operations[operation]
        assert isinstance(operation_options, list)
        logger.debug("clean_operation('%s'), options = '%s'",
                     operation, operation_options)

        if not operation_options:
            return

        if self.really_delete and self.backends[operation].is_process_running():
            # TRANSLATORS: %s expands to a name such as 'Firefox' or 'System'.
            err = _("%s cannot be cleaned because it is currently running.  Close it, and try again.") \
                % self.backends[operation].get_name()
            self.ui.append_text(err + "\n", 'error')
            self.total_errors += 1
            return
        self.yield_time = time.time()

        option_sizes = {}
        # Several actions often edit the same JSON or INI file, so merge
        # those commands and run them after the options: one rewrite, one
        # log line
        pending_edits = {}
        try:
            for option_id in operation_options:
                if self.is_aborted:
                    break
                yield from self._clean_option(operation, option_id,
                                              pending_edits, option_sizes)
        except BrokenPipeError:
            raise
        except Exception:
            # Without the batching these edits would already have run
            yield from self._run_pending_edits(operation, pending_edits,
                                               option_sizes)
            raise
        yield from self._run_pending_edits(operation, pending_edits,
                                           option_sizes)
        self.ui.update_item_size(operation, -1, sum(option_sizes.values()))

    def _clean_option(self, operation, option_id, pending_edits, option_sizes):
        """Run the commands of one option and queue its file edits"""
        self.size = 0
        assert isinstance(option_id, str)
        # normal scan
        for cmd in self.backends[operation].get_commands(option_id):
            is_edit = isinstance(cmd, (Command.Ini, Command.Json))
            key = _path_key(cmd) if pending_edits or is_edit else None
            if pending_edits and key is None and \
                    isinstance(cmd, Command.Function):
                # it names no path, so it may read or move a queued file
                yield from self._run_pending_edits(
                    operation, pending_edits, option_sizes, option_id)
                pending_edits.clear()
                if self.is_aborted:
                    break
            queued = pending_edits.get(key)
            if queued and not (type(queued[1]) is type(cmd)
                               and queued[1].same_file(cmd)):
                # keep the order of different commands on one file, and
                # of edits pinned to different tops
                del pending_edits[key]
                yield from self._run_queued(
                    operation, queued, option_sizes, option_id)
                if self.is_aborted:
                    break
                queued = None
                if hasattr(cmd.path, 'scan_size'):
                    # the edit changed the size the directory scan read
                    cmd.path = str(cmd.path)
            if not (is_edit and key):
                yield from self._run_command(cmd, operation, option_id)
            else:
                if queued:
                    queued[1].merge(cmd)
                else:
                    pending_edits[key] = (option_id, cmd)
                # nothing ran, but an action can list many files
                yield from self._yield_if_due()
            if self.is_aborted:
                break

        option_sizes[option_id] = self.size
        self.ui.update_item_size(operation, option_id, self.size)

        # deep scan
        for (path, search) in self.backends[operation].get_deep_scan(option_id):
            if '' == path:
                path = os.path.expanduser('~')
            if search.command not in ('delete', 'shred'):
                raise NotImplementedError(
                    'Deep scan only supports deleting or shredding now')
            if path not in self.deepscans:
                self.deepscans[path] = []
            self.deepscans[path].append(search)

    def _run_pending_edits(self, operation, pending_edits, option_sizes,
                           running=None):
        """Run the merged file edit commands"""
        for queued in pending_edits.values():
            if self.is_aborted:
                break
            yield from self._run_queued(
                operation, queued, option_sizes, running)

    def _run_queued(self, operation, queued, option_sizes, running=None):
        """Run a queued edit for the option that first asked for the file"""
        option_id, cmd = queued
        if option_id == running:
            yield from self._run_command(cmd, operation, option_id)
            return
        size = self.size
        self.size = option_sizes.get(option_id, 0)
        yield from self._run_command(cmd, operation, option_id)
        option_sizes[option_id] = self.size
        self.ui.update_item_size(operation, option_id, self.size)
        self.size = size

    def _run_command(self, cmd, operation, option_id):
        """Run one command, yielding to the UI as it goes"""
        for ret in self.execute(cmd, f'{operation}.{option_id}'):
            if ret is True:
                # Return control to PyGTK idle loop to keep
                # it responding allow the user to abort
                self.yield_time = time.time()
                yield True
        yield from self._yield_if_due()

    def _yield_if_due(self):
        """Yield to the UI when it has waited a quarter of a second"""
        if time.time() - self.yield_time > 0.25:
            if self.really_delete:
                self.ui.update_total_size(self.total_bytes)
            yield True
            self.yield_time = time.time()

    def run_delayed_op(self, operation, option_id):
        """Run one delayed operation"""
        self.ui.update_progress_bar(0.0)
        if 'empty_space' == option_id:
            # TRANSLATORS: 'empty' means 'unallocated'
            msg = _("Please wait. Wiping empty space.")
            self.ui.append_text(empty_space_warning())
            self.ui.append_text('\n\n')
            self.ui.append_text(
                # TRANSLATORS: Instruction shown while wiping a drive's empty space.
                _('To stop this process, press the abort button on the toolbar and wait.'))
            self.ui.append_text('\n\n')
            self.ui.append_text(
                # TRANSLATORS: Warning shown while wiping a drive's
                # empty space.
                _('If the application is force closed before the process is complete, '
                  'large files may remain on the disk, and they may use all available space. '
                  'To remove them, start BleachBit again.'))
            self.ui.append_text('\n')
        elif 'memory' == option_id:
            msg = _("Please wait.  Cleaning %s.") % _("Memory")
        else:
            raise RuntimeError("Unexpected option_id in delayed ops")
        self.ui.update_progress_bar(msg)
        for cmd in self.backends[operation].get_commands(option_id):
            if self.is_aborted:
                return
            for ret in self.execute(cmd, '%s.%s' % (operation, option_id)):
                if isinstance(ret, tuple):
                    # Display progress (for free disk space)
                    phase = ret[0]
                    # A while ago there were other phase numbers. Currently it's just 1
                    if phase != 1:
                        raise RuntimeError(
                            'While wiping empty space, unexpected phase %d' % phase)
                    percent_done = ret[1]
                    eta_seconds = ret[2]
                    self.ui.update_progress_bar(percent_done)
                    if isinstance(eta_seconds, int):
                        eta_mins = math.ceil(eta_seconds / 60)
                        # xgettext: no-python-format
                        # TRANSLATORS: %d is the estimated number of minutes remaining.
                        msg2 = ngettext("About %d minute remaining.",
                                        "About %d minutes remaining.", eta_mins)
                        msg2 = format_minutes_remaining(msg2, eta_mins)
                        self.ui.update_progress_bar(msg + ' ' + msg2)
                    else:
                        self.ui.update_progress_bar(msg)
                if self.is_aborted:
                    break
                if ret is True or isinstance(ret, tuple):
                    # Return control to PyGTK idle loop to keep
                    # it responding and allow the user to abort.
                    yield True

    def run(self):
        """Perform the main cleaning process which has these phases
        1. General cleaning
        2. Deep scan
        3. Memory
        4. Empty space"""
        # Otherwise a scan from an earlier run still reports an application
        # the user has just closed.
        process_cache.invalidate()
        # A cached walk.files listing goes stale once a run deletes files
        FileActionProvider.invalidate_cache()
        # Keep the cleaners in case a refresh clears backends mid-run
        self.backends = {operation: backends[operation]
                         for operation in self.operations}
        self.deepscans = {}
        # prioritize
        self.delayed_ops = []
        for operation in self.operations:
            if operation not in ('system', '_gui'):
                continue
            for delayable, priority in _DELAY_PRIORITY.items():
                if delayable in self.operations[operation]:
                    self.operations[operation].remove(delayable)
                    self.delayed_ops.append((priority, operation, delayable))

        try:
            # standard operations
            with warnings.catch_warnings(record=True) as ws:
                # This warning system allows general warnings. Duplicate will
                # be removed, and the warnings will show near the end of
                # the log.

                warnings.simplefilter('once')
                # simplefilter('once') prepends a catch-all filter that would
                # capture PyGObject's asyncio deprecation warnings and re-log
                # them as red errors in the GUI.  Re-install the ignore filter
                # so it takes precedence over the 'once' filter.
                ignore_pygobject_asyncio_warnings()
                for _dummy in self.run_operations(self.operations):
                    # yield to GTK+ idle loop
                    yield True
                for w in ws:
                    logger.warning(w.message)

            # run deep scan
            if self.deepscans and not self.is_aborted:
                yield from self.run_deep_scan()

            # After standard operations and deep scan, close the lock
            # of the parent directory.
            close_delete_parent_lock()

            # delayed operations
            for _priority, operation, option_id in sorted(
                    self.delayed_ops, key=lambda op: op[0]):
                if self.is_aborted:
                    break
                for _ret in self.run_delayed_op(operation, option_id):
                    # yield to GTK+ idle loop
                    yield True
        finally:
            # Wiping empty space takes the lock again
            close_delete_parent_lock()
            # Nothing replays the listings after the run, so free them
            FileActionProvider.invalidate_cache()

        # print final stats
        bytes_delete = FileUtilities.bytes_to_human(self.total_bytes)

        if self.really_delete:
            # TRANSLATORS: This refers to disk space that was
            # really recovered (in other words, not a preview)
            line = _("Disk space recovered: %s") % bytes_delete
        else:
            # TRANSLATORS: This refers to a preview (no real
            # changes were made yet)
            line = _("Disk space to be recovered: %s") % bytes_delete
        self.ui.append_text("\n%s" % line)
        if self.really_delete:
            # TRANSLATORS: This refers to the number of files really
            # deleted (in other words, not a preview).
            line = _("Files deleted: %d") % self.total_deleted
        else:
            # TRANSLATORS: This refers to the number of files that
            # would be deleted (in other words, simply a preview).
            line = _("Files to be deleted: %d") % self.total_deleted
        self.ui.append_text("\n%s" % line)
        if self.total_special > 0:
            # TRANSLATORS: %d is the number of special cleaning operations
            # completed. Special operations are cleaning actions that do
            # not delete a file, such as overwriting a file's contents,
            # truncating a file, or deleting a Windows registry key.
            line = _("Special operations: %d") % self.total_special
            self.ui.append_text("\n%s" % line)
        if self.total_errors > 0:
            # TRANSLATORS: %d is the count of errors that occurred
            # during the cleaning or preview operation.
            line = _("Errors: %d") % self.total_errors
            self.ui.append_text("\n%s" % line, 'error')
        self.ui.append_text('\n')

        if self.really_delete:
            self.ui.update_total_size(self.total_bytes)
        self.ui.worker_done(self, self.really_delete)

        yield False

    def run_deep_scan(self):
        """Run deep scans"""
        logger.debug(' deepscans=%s', self.deepscans)
        # TRANSLATORS: The "deep scan" feature searches over broad
        # areas of the file system such as the user's whole home directory
        # or all the system executables.
        self.ui.update_progress_bar(_("Please wait.  Running deep scan."))
        yield True  # allow GTK to update the screen
        ds = DeepScan.DeepScan(self.deepscans)

        for cmd in ds.scan():
            if self.is_aborted:
                break
            if cmd is True:
                yield True
                continue
            for _ret in self.execute(cmd, 'deepscan'):
                yield True

    def run_operations(self, my_operations):
        """Run a set of operations (general, memory, free disk space)"""
        for count, operation in enumerate(my_operations):
            if self.is_aborted:
                break
            self.ui.update_progress_bar(1.0 * count / len(my_operations))
            name = self.backends[operation].get_name()
            if self.really_delete:
                # TRANSLATORS: %s is replaced with Firefox, System, etc.
                msg = _("Please wait.  Cleaning %s.") % name
            else:
                # TRANSLATORS: %s is replaced with Firefox, System, etc.
                msg = _("Please wait.  Previewing %s.") % name
            self.ui.update_progress_bar(msg)
            yield True  # show the progress bar message now
            try:
                for _dummy in self.clean_operation(operation):
                    yield True
            except BrokenPipeError:
                # Propagate to the top-level handler (e.g., when the
                # downstream pipe consumer like `less` closes early).
                raise
            except Exception:
                self.print_exception(operation)
