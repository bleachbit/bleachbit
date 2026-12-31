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
from bleachbit.Constant import EMPTY_SPACE_WARNING
from bleachbit.GtkShim import ignore_pygobject_asyncio_warnings
from bleachbit.Language import get_text as _, nget_text as ngettext
from bleachbit.FileUtilities import close_delete_parent_lock
from bleachbit.Process import process_cache

if IS_WINDOWS:
    from bleachbit import Windows

logger = logging.getLogger(__name__)

# Delayed ops run last, sorted ascending: memory, then empty space
_DELAY_PRIORITY = {'empty_space': 100, 'memory': 99}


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

    def __init__(self, ui, really_delete, operations, *, result_callback=None):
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
        result_callback: optional collector for unformatted command results.
            Runs on the worker's thread instead of sending individual
            file lines to the UI. Errors and summaries still go to ui.
        """
        self.ui = ui
        self._result_callback = result_callback
        # The wx Files list already retains these paths. Avoid retaining
        # a preview's worth of names in streaming front-ends or on Clean.
        self._preview_deletes = (set() if result_callback is not None
                                 and not really_delete else None)
        self._preview_nonempty = set()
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

    def _preview_delete(self, result):
        """Count each deletion once and propagate known skips up a walk."""
        path = os.path.normcase(result['path']).rstrip(os.sep)
        if not result['n_deleted'] or path in self._preview_nonempty:
            # Walks yield children before parents. A skipped child
            # prevents rmdir on its parent, without another disk scan.
            self._preview_nonempty.add(os.path.dirname(path))
            return Command.ret_keep_list(result['path'])
        if path in self._preview_deletes:
            # Firefox and System can both walk the same browser cache
            # on macOS. Keep both cleaners searchable in Files.
            return dict(result, label=_('Already counted'), n_deleted=0,
                        size=0)
        self._preview_deletes.add(path)
        return result

    def execute(self, cmd, operation_option):
        """Execute or preview the command"""
        # The wx UI can request a stop while get_commands is still
        # looking for the next file.
        if self.is_aborted:
            return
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
                elif self.is_aborted:
                    # The command finished. Account for its result even
                    # if Abort arrived while it was changing the file.
                    break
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
                    errno.EPERM, errno.EACCES, errno.ELOOP, errno.ENOTDIR):
                # macOS can report EPERM for a denied privacy request.
                # ELOOP and ENOTDIR also occur when O_NOFOLLOW refuses
                # a symlink swapped in for a file or directory.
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
                    logger.error(_("Access denied: %s"), e.filename or cmd)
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
            # A translated label or deletion count cannot distinguish
            # deleting a path from truncating it or updating metadata.
            # Truncate and DeleteRecycleBinMetadata subclass Delete.
            is_delete = type(cmd) in (Command.Delete, Command.Shred)
            if self._preview_deletes is not None and is_delete:
                ret = self._preview_delete(ret)
            is_delete = is_delete and bool(ret['n_deleted'])
            if isinstance(ret['size'], int):
                self.size += ret['size']
                self.total_bytes += ret['size']
            self.total_deleted += ret['n_deleted']
            self.total_special += ret['n_special']
            if ret['label']:
                # the label may be a hidden operation
                # (e.g., win.shell.change.notify)
                if self._result_callback is not None:
                    self._result_callback(operation_option, ret['label'],
                                          ret['size'], ret['path'],
                                          is_delete=is_delete)
                    return
                size = (FileUtilities.bytes_to_human(ret['size'])
                        if isinstance(ret['size'], int) else "?B")
                line = "%s %s %s\n" % (ret['label'], size, ret['path'] or '')
                self.ui.append_text(line)
                # Optional structured-row hook for UIs that want a table
                # view instead of (or in addition to) the plain-text log.
                # The GTK UI does not implement this method; ignored there.
                append_row = getattr(self.ui, 'append_row', None)
                if append_row is not None:
                    append_row(operation_option, ret['label'],
                               ret['size'], ret['path'])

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

        total_size = 0
        for option_id in operation_options:
            if self.is_aborted:
                break
            self.size = 0
            assert isinstance(option_id, str)
            # normal scan
            for cmd in self.backends[operation].get_commands(option_id):
                for ret in self.execute(cmd, '%s.%s' % (operation, option_id)):
                    if ret is True:
                        # Return control to PyGTK idle loop to keep
                        # it responding allow the user to abort
                        self.yield_time = time.time()
                        yield True
                if time.time() - self.yield_time > 0.25:
                    if self.really_delete:
                        self.ui.update_total_size(self.total_bytes)
                    yield True
                    self.yield_time = time.time()
                if self.is_aborted:
                    break

            self.ui.update_item_size(operation, option_id, self.size)
            total_size += self.size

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
        self.ui.update_item_size(operation, -1, total_size)

    def run_delayed_op(self, operation, option_id):
        """Run one delayed operation"""
        self.ui.update_progress_bar(0.0)
        if 'empty_space' == option_id:
            # TRANSLATORS: 'empty' means 'unallocated'
            msg = _("Please wait. Wiping empty space.")
            self.ui.append_text(EMPTY_SPACE_WARNING)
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
            if self._preview_deletes is not None:
                self._preview_deletes.clear()
                self._preview_nonempty.clear()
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
