# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test case for module Worker
"""

import errno
import os
import sqlite3
import tempfile
import time
from unittest import mock

from tests import TestCleaner, common
from tests.TestFileUtilities import _open_blocking_handle
import bleachbit
from bleachbit import CLI, Command, FileUtilities
from bleachbit.Action import ActionProvider
from bleachbit.Cleaner import backends
from bleachbit.Process import process_cache
from bleachbit.Worker import Worker, format_minutes_remaining

if bleachbit.IS_WINDOWS:
    import win32con
    import win32file


class AccessDeniedActionAction(ActionProvider):
    action_key = 'access.denied'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # access denied, should fail and continue
        def accessdenied():
            raise OSError(
                errno.EACCES, 'Permission denied: c:\\access\\denied', 'c:\\access\\denied')
        yield Command.Function(None, accessdenied, 'Test access denied')

        # real file, should succeed
        yield Command.Delete(self.pathname)


class DoesNotExistAction(ActionProvider):
    action_key = 'does.not.exist'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # non-existent file, should fail and continue
        if bleachbit.IS_WINDOWS:
            yield Command.Delete(r"c:\does\not\exist")
        else:
            yield Command.Delete("/does/not/exist")

        # real file, should succeed
        yield Command.Delete(self.pathname)


class ToctouAction(ActionProvider):
    """Simulate a TOCTOU race: a file exists at listing time but vanishes before getsize()"""

    action_key = 'toctou'
    ghost_path = None  # stored for test cleanup

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # Create a file that physically exists at listing time.
        # The test mocks getsize() to raise FileNotFoundError for it,
        # simulating the file vanishing between listing and size check.
        (fd, filename) = tempfile.mkstemp(
            prefix='bleachbit-test-worker-toctou-')
        os.close(fd)
        ToctouAction.ghost_path = filename
        yield Command.Delete(filename)

        # Real file, should succeed even after the prior TOCTOU failure.
        yield Command.Delete(self.pathname)


class FunctionGeneratorAction(ActionProvider):
    action_key = 'function.generator'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # function generator without path, should succeed
        def funcgenerator():
            yield 10
        yield Command.Function(None, funcgenerator, 'funcgenerator')

        # real file, should succeed
        yield Command.Delete(self.pathname)


class FunctionPathAction(ActionProvider):
    action_key = 'function.path'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # function with path, should succeed
        def pathfunc(_path):
            pass
        # self.pathname must exist because it checks the file size
        yield Command.Function(self.pathname, pathfunc, 'pathfunc')

        # real file, should succeed
        yield Command.Delete(self.pathname)


class InvalidEncodingAction(ActionProvider):
    action_key = 'invalid.encoding'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # file with invalid encoding
        (fd, filename) = tempfile.mkstemp('invalid-encoding-\xe4\xf6\xfc~')
        os.close(fd)
        yield Command.Delete(filename)

        # real file, should succeed
        yield Command.Delete(self.pathname)


class FunctionPlainAction(ActionProvider):
    action_key = 'function.plain'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # plain function without path, should succeed
        def intfunc():
            return int(5)
        yield Command.Function(None, intfunc, 'intfunc')

        # real file, should succeed
        yield Command.Delete(self.pathname)


class LockedAction(ActionProvider):

    action_key = 'locked'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # Open the file with a blocking handle that allows read/write but blocks delete.
        # This causes delete() to truncate and mark for deletion. Windows only.
        # pylint: disable-next=possibly-used-before-assignment
        share_mode = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE
        handle = _open_blocking_handle(self.pathname, share_mode)
        from bleachbit.FileUtilities import getsize
        # Without admin privileges, this delete fails.
        yield Command.Delete(self.pathname)
        assert os.path.exists(self.pathname)
        fsize = getsize(self.pathname)
        if fsize != 0:  # File should be truncated to 0 bytes
            raise RuntimeError('Locked file has size %dB (not 0B)' % fsize)
        # pylint: disable-next=possibly-used-before-assignment
        win32file.CloseHandle(handle)

        # Now that the file is not locked, admin privileges
        # are not required to delete it.
        yield Command.Delete(self.pathname)


class RuntimeErrorAction(ActionProvider):

    action_key = 'runtime'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # runtime exception, should fail and continue
        def runtime():
            raise RuntimeError('This is a test exception')

        yield Command.Function(None, runtime, 'Test runtime exception')

        # real file, should succeed
        yield Command.Delete(self.pathname)


class TruncateTestAction(ActionProvider):
    action_key = 'truncate.test'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.pathname = action_element.getAttribute('path')

    def get_commands(self):
        # truncate real file
        yield Command.Truncate(self.pathname)

        # real file, should succeed
        yield Command.Delete(self.pathname)


class WorkerTestCase(common.BleachbitTestCase):

    """Test case for module Worker"""

    def action_test_helper(self, command, special_expected, errors_expected,
                           bytes_expected_posix, count_deleted_posix,
                           bytes_expected_nt, count_deleted_nt):
        ui = CLI.CliCallback()
        (fd, filename) = tempfile.mkstemp(
            prefix='bleachbit-test-worker', dir=self.tempdir)
        os.write(fd, b'123')
        os.close(fd)
        self.assertExists(filename)
        astr = '<action command="%s" path="%s"/>' % (command, filename)
        cleaner = TestCleaner.action_to_cleaner(astr)
        backends['test'] = cleaner
        operations = {'test': ['option1']}
        worker = Worker(ui, True, operations)
        run = worker.run()
        while next(run):
            pass
        del backends['test']
        self.assertNotExists(filename, "Path still exists '%s'" % filename)
        self.assertEqual(worker.total_special, special_expected,
                         'For command %s expecting %s special operations but observed %d'
                         % (command, special_expected, worker.total_special))
        self.assertEqual(worker.total_errors, errors_expected,
                         'For command %s expecting %d errors but observed %d'
                         % (command, errors_expected, worker.total_errors))
        if bleachbit.IS_POSIX:
            self.assertEqual(worker.total_bytes, bytes_expected_posix)
            self.assertEqual(worker.total_deleted, count_deleted_posix)
        elif bleachbit.IS_WINDOWS:
            self.assertEqual(worker.total_bytes, bytes_expected_nt)
            self.assertEqual(worker.total_deleted, count_deleted_nt)

    def test_result_callback(self):
        """A collector can opt out of formatting without affecting totals."""
        ui = mock.Mock()
        cmd = mock.Mock()
        collect = mock.Mock()
        worker = Worker(ui, False, {'test': ['cache']},
                        result_callback=collect)
        with mock.patch.object(FileUtilities, 'bytes_to_human') as fmt:
            for label, size in (('Delete', 42), ('Clear', None), ('', 3)):
                cmd.execute.return_value = [
                    {'label': label, 'path': 'path', 'size': size,
                     'n_deleted': 1, 'n_special': 2}]
                list(worker.execute(cmd, 'test.cache'))
            fmt.assert_not_called()
        self.assertEqual([mock.call('test.cache', 'Delete', 42, 'path', is_delete=False),
                          mock.call('test.cache', 'Clear', None, 'path', is_delete=False)],
                         collect.call_args_list)
        self.assertEqual((45, 3, 6), (worker.total_bytes, worker.total_deleted,
                                      worker.total_special))
        ui.append_text.assert_not_called()
        ui.append_row.assert_not_called()

        # Other front-ends retain their plain text and optional row callback.
        worker = Worker(ui, False, {'test': ['cache']})
        cmd.execute.return_value = [
            {'label': 'Clear', 'path': 'path', 'size': None,
             'n_deleted': 0, 'n_special': 1}]
        list(worker.execute(cmd, 'test.cache'))
        ui.append_text.assert_called_once_with('Clear ?B path\n')
        ui.append_row.assert_called_once_with(
            'test.cache', 'Clear', None, 'path')

    def test_result_delete_flag(self):
        """Only unconditional whole-path deletions can be selected separately."""
        path = self.write_file('target', b'data')
        collect = mock.Mock()
        for cmd, expected in ((Command.Delete(path), True),
                              (Command.Shred(path), True),
                              (Command.Truncate(path), False),
                              (Command.DeleteRecycleBinMetadata(path, path), False)):
            with self.subTest(cmd=cmd):
                collect.reset_mock()
                worker = Worker(mock.Mock(), False, {'test': ['cache']},
                                result_callback=collect)
                list(worker.execute(cmd, 'test.cache'))
                collect.assert_called_once()
                self.assertEqual(
                    expected, collect.call_args.kwargs['is_delete'])

    def test_overlapping_file_previews(self):
        """A file in two selected caches counts once but remains searchable."""
        from bleachbit.Language import get_text as _
        folder = self.mkdir('cache')
        path = self.write_file(os.path.join(folder, 'image'), b'content')
        size = FileUtilities.getsize(path)
        cleaners = {
            'app': TestCleaner.action_to_cleaner(
                f'<action command="delete" search="file" path="{path}"/>'),
            'other': TestCleaner.action_to_cleaner(
                f'<action command="delete" search="walk.files" path="{folder}"/>')}
        with mock.patch.dict(backends, cleaners):
            for first, second in [('app', 'other'), ('other', 'app')]:
                collect = mock.Mock()
                ui = mock.Mock()
                worker = Worker(ui, False, {first: ['option1'], second: ['option1']},
                                result_callback=collect)
                list(worker.run())
                self.assertEqual(
                    (size, 1), (worker.total_bytes, worker.total_deleted))
                self.assertEqual(0, worker.total_errors)
                self.assertEqual([
                    mock.call(first + '.option1', _('Delete'), size,
                              path, is_delete=True),
                    mock.call(second + '.option1', _('Already counted'), 0,
                              path, is_delete=False)], collect.call_args_list)
                ui.update_item_size.assert_any_call(first, 'option1', size)
                ui.update_item_size.assert_any_call(second, 'option1', 0)
                self.assertExists(path)

    def test_preview_kept_parent_folders(self):
        """The preview and cleanup agree on a kept file's parent folders."""
        from bleachbit.Cleaner import create_simple_cleaner
        from bleachbit.Language import get_text as _
        from bleachbit.Options import options
        folder = self.mkdir('cache-with-exclusions')
        subfolder = self.mkdir(os.path.join(folder, 'images'))
        kept = self.write_file(os.path.join(subfolder, 'kept'), b'keep')
        other = self.write_file(os.path.join(subfolder, 'other'), b'remove')
        size = FileUtilities.getsize(other)
        self.addCleanup(options.set_whitelist_paths,
                        options.get_whitelist_paths())
        options.set_whitelist_paths([('file', kept)])
        with mock.patch.dict(backends, {'_gui': create_simple_cleaner([folder])}):
            for delete in (False, True):
                collect = mock.Mock()
                worker = Worker(mock.Mock(), delete, {'_gui': ['files']},
                                result_callback=collect)
                list(worker.run())
                self.assertEqual(0, worker.total_errors)
                self.assertEqual(1, worker.total_deleted)
                self.assertEqual(size, worker.total_bytes)
                for path in (kept, subfolder, folder):
                    collect.assert_any_call(
                        '_gui.files', _('Skip'), 0, path, is_delete=False)
                self.assertExists(kept)
                self.assertEqual(not delete, os.path.exists(other))

    def test_run_invalidates_process_cache(self):
        """Each run rescans instead of reusing a cached process list"""
        missing = os.path.join(self.tempdir, 'does-not-exist')
        backends['test'] = TestCleaner.action_to_cleaner(
            f'<action command="delete" search="file" path="{missing}"/>')
        self.addCleanup(backends.pop, 'test', None)
        process_cache.processes = ('stale',)
        process_cache.last_scan_time = time.time()
        self.addCleanup(process_cache.invalidate)

        for _dummy in Worker(CLI.CliCallback(), True, {'test': ['option1']}).run():
            pass

        self.assertIsNone(process_cache.last_scan_time)
        self.assertEqual(process_cache.processes, ())

    def test_init_clears_path_spellings(self):
        """A new worker forgets the path spellings of the last run"""
        with mock.patch(
                'bleachbit.FileUtilities.clear_path_spellings') as mock_clear:
            Worker(CLI.CliCallback(), False, {'test': ['option1']})
        mock_clear.assert_called_once_with()

    def test_format_minutes_remaining(self):
        """Test format_minutes_remaining() for issue #2305"""
        # The placeholder is substituted normally.
        self.assertEqual(format_minutes_remaining(
            "cooking for %d mins", 5), "cooking for 5 mins")
        # A translation without a placeholder (e.g., some Arabic and
        # Hebrew plural forms) is shown as-is.
        so_close = "almost done, like actually"
        self.assertEqual(format_minutes_remaining(so_close, 0), so_close)
        # A stray '%' that cannot be formatted must not crash either.
        self.assertEqual(format_minutes_remaining("100%| done", 1),
                         "100%| done")

    def test_AccessDenied(self):
        """Test Worker using Action.AccessDeniedAction"""
        with self.assertLogs(level='ERROR') as log_context:
            self.action_test_helper('access.denied', 0, 1, 4096, 1, 3, 1)
            if bleachbit.IS_WINDOWS:
                self.assertIn('Access denied: c:\\access\\denied',
                              log_context.output[0])
                self.assertNotIn('\\\\', log_context.output[0])

    def test_access_refused_no_traceback(self):
        """Report permission and symlink refusals without a traceback."""
        path = self.write_file('test_symlink_refused', b'')
        for err_no in (errno.EPERM, errno.EACCES, errno.ELOOP, errno.ENOTDIR):
            with self.subTest(errno=err_no):
                def refuse(p, err_no=err_no):
                    raise OSError(err_no, os.strerror(err_no), p)

                cmd = Command.Function(path, refuse, 'Test')
                worker = Worker(CLI.CliCallback(), True, {'test': ['option1']})
                with self.assertLogs('bleachbit.Worker', level='ERROR') as cm:
                    list(worker.execute(cmd, 'test.option1'))
                output = '\n'.join(cm.output)
                self.assertIn(f'Access denied: {path}', output)
                self.assertNotIn('Traceback', output)
                self.assertEqual(worker.total_errors, 1)

    @common.skipUnlessWindows
    def test_directory_link_refusal_explains_why_file_was_skipped(self):
        """A refused Windows junction is not reported as generic access denied"""
        import _winapi

        target = self.mkdtemp()
        subdir = self.mkdir(os.path.join(target, 'subdir'))
        junction = os.path.join(self.tempdir, 'junction')
        _winapi.CreateJunction(target, junction)
        for folder in (target, subdir):
            with self.subTest(folder=folder):
                file = self.write_file(os.path.join(folder, 'file'))
                path = os.path.join(junction, os.path.relpath(file, target))
                worker = Worker(CLI.CliCallback(), True, {'test': ['option1']})
                with mock.patch('bleachbit.Windows._delete_parent_lock_needed',
                                return_value=True), \
                        self.assertLogs('bleachbit.Worker', 'ERROR') as cm:
                    list(worker.execute(Command.Delete(path), 'test.option1'))
                self.assertEqual(1, len(cm.records))
                message = cm.records[0].getMessage()
                self.assertIn(f'Skipped deleting {path}', message)
                self.assertIn(
                    "use the item's path in the target folder", message)
                self.assertIsNone(cm.records[0].exc_info)
                self.assertEqual(worker.total_errors, 1)
                self.assertEqual(worker.total_deleted, 0)
                self.assertExists(file)

    def test_DoesNotExist(self):
        """Test Worker using Action.DoesNotExistAction"""
        with self.assertLogs(level='ERROR') as log_context:
            self.action_test_helper('does.not.exist', 0, 1, 4096, 1, 3, 1)
            if bleachbit.IS_WINDOWS:
                # Make sure there is a simple messages without double backslashes.
                self.assertIn(
                    'File not found: c:\\does\\not\\exist', log_context.output[0])
                self.assertNotIn('\\\\', log_context.output[0])

    def test_TOCTOU_vanished_during_preview(self):
        """Test Worker continues to the next file after a TOCTOU race

        A file that exists at listing time but vanishes before getsize()
        (simulated via mock) should log an error but not block the next file.
        """
        real_getsize = FileUtilities.getsize
        call_count = [0]

        def vanishing_getsize(path):
            call_count[0] += 1
            if call_count[0] == 1:
                raise FileNotFoundError(
                    errno.ENOENT, 'No such file or directory', path)
            return real_getsize(path)

        try:
            with mock.patch('bleachbit.FileUtilities.getsize',
                            side_effect=vanishing_getsize):
                with self.assertLogs(level='ERROR') as log_context:
                    # assert 1 file processed and 1 error
                    self.action_test_helper(
                        'toctou', 0, 1, 4096, 1, 3, 1)
            self.assertIn('File not found', '\n'.join(log_context.output))
        finally:
            # Clean up the ghost file that was not deleted by the worker
            if ToctouAction.ghost_path and os.path.exists(ToctouAction.ghost_path):
                os.unlink(ToctouAction.ghost_path)
            ToctouAction.ghost_path = None

    def test_FunctionGenerator(self):
        """Test Worker using Action.FunctionGenerator"""
        self.action_test_helper('function.generator', 1,
                                0, 4096 + 10, 1, 3 + 10, 1)

    def test_FunctionPath(self):
        """Test Worker using Action.FunctionPathAction"""
        self.action_test_helper('function.path', 1, 0, 4096, 1, 3, 1)

    def test_FunctionPlain(self):
        """Test Worker using Action.FunctionPlainAction"""
        self.action_test_helper('function.plain', 1, 0, 4096 + 5, 1, 3 + 5, 1)

    def test_InvalidEncoding(self):
        """Test Worker using Action.InvalidEncodingAction"""
        self.action_test_helper('invalid.encoding', 0, 0, 4096, 2, 3, 2)

    @common.skipUnlessWindows
    def test_Locked(self):
        """Test Worker using Action.LockedAction"""
        from win32com.shell import shell
        from bleachbit import Windows
        if not Windows.reboot_delete_allowed(self.tempdir):
            # Under LocalLow, as in the low integrity CI job, the first
            # attempt (locked) truncates and is skipped instead of being
            # marked for deletion at reboot.
            errors_expected = 0
            bytes_expected = 0
            total_deleted = 1
        elif shell.IsUserAnAdmin():
            # If an admin, the first attempt, with locking, will mark for
            # delete (3 bytes), and the second attempt will actually delete
            # it (0 bytes, already truncated).
            errors_expected = 0
            bytes_expected = 3 + 0
            total_deleted = 2
        else:
            # If not an admin, the first attempt (locked) truncates (to 0B) and fails,
            # then the second attempt (unlocked) deletes the 0-byte file.
            errors_expected = 1
            bytes_expected = 0
            total_deleted = 1
        self.action_test_helper(
            'locked', 0, errors_expected, None, None, bytes_expected, total_deleted)

    def test_SqliteDatabaseLocked(self):
        """Test Worker logs a locked SQLite database without a traceback"""
        path = self.write_file('test_sqlite_database_locked', b'')

        def sqlite_locked(_):
            raise sqlite3.OperationalError('database is locked')

        cmd = Command.Function(path, sqlite_locked,
                               'Test SQLite database locked')
        worker = Worker(CLI.CliCallback(), True, {'test': ['option1']})
        with self.assertLogs('bleachbit.Worker', level='ERROR') as log_context:
            list(worker.execute(cmd, 'option1'))
        output = '\n'.join(log_context.output)
        self.assertIn(f'Database is locked: {path}', output)
        self.assertNotIn('Traceback', output)
        self.assertEqual(worker.total_errors, 1)

    def test_RuntimeError(self):
        """Test Worker using Action.RuntimeErrorAction. It is normal to see a traceback.

        The Worker module handles these differently than
        access denied exceptions
        """
        self.action_test_helper('runtime', 0, 1, 4096, 1, 3, 1)

    def test_Truncate(self):
        """Test Worker using Action.TruncateTestAction
        """
        self.action_test_helper('truncate.test', 0, 0, 4096, 2, 3, 2)

    def test_refuses_to_clean_without_settings(self):
        """A configuration that could not be read stops cleaning, not preview"""
        from bleachbit.Options import options
        with mock.patch.object(options, 'read_error', 'refusing to open'):
            Worker(CLI.CliCallback(), False, {'test': ['option1']})
            with self.assertRaisesRegex(RuntimeError, 'refusing to open'):
                Worker(CLI.CliCallback(), True, {'test': ['option1']})

    def test_deep_scan(self):
        """Test for deep scan"""

        # load cleaners from XML
        from bleachbit import CleanerML
        list(CleanerML.load_cleaners())

        # DeepScan itself is tested elsewhere, so replace it here
        from bleachbit import DeepScan
        SaveDeepScan = DeepScan.DeepScan
        self.scanned = 0
        parent = self

        class MyDeepScan:
            def __init__(self, searches):
                for (path, path_searches) in searches.items():
                    parent.assertEqual(path, os.path.expanduser('~'))
                    for s in path_searches:
                        parent.assertIn(
                            s.regex, ['^Thumbs\\.db$', '^Thumbs\\.db:encryptable$'])

            def scan(self):
                parent.scanned += 1
                yield True

        DeepScan.DeepScan = MyDeepScan

        # test
        operations = {'deepscan': ['thumbs_db']}
        ui = CLI.CliCallback()
        worker = Worker(ui, False, operations).run()
        while next(worker):
            pass
        self.assertEqual(1, self.scanned)

        # clean up
        DeepScan.DeepScan = SaveDeepScan

    def test_multiple_options(self):
        """Test one cleaner with two options"""
        ui = CLI.CliCallback()
        filename1 = self.mkstemp(prefix='bleachbit-test-worker')
        filename2 = self.mkstemp(prefix='bleachbit-test-worker')

        astr1 = '<action command="delete" search="file" path="%s"/>' % filename1
        astr2 = '<action command="delete" search="file" path="%s"/>' % filename2
        cleaner = TestCleaner.actions_to_cleaner([astr1, astr2])
        backends['test'] = cleaner
        operations = {'test': ['option1', 'option2']}
        worker = Worker(ui, True, operations)
        run = worker.run()
        while next(run):
            pass
        del backends['test']
        self.assertNotExists(filename1)
        self.assertNotExists(filename2)
        self.assertEqual(worker.total_special, 0)
        self.assertEqual(worker.total_errors, 0)
        self.assertEqual(worker.total_deleted, 2)

    def test_abort(self):
        """Abort stops before the next option and skips the deep scan"""
        filename1 = self.mkstemp(prefix='bleachbit-test-worker')
        filename2 = self.mkstemp(prefix='bleachbit-test-worker')
        deep_dir = self.mkdtemp(prefix='bleachbit-test-worker')
        bak = self.write_file(os.path.join(deep_dir, 'x.bak'))
        backends['test'] = TestCleaner.actions_to_cleaner([
            f'<action command="delete" search="deep" regex="\\.bak$" path="{deep_dir}"/>',
            f'<action command="delete" search="file" path="{filename1}"/>',
            f'<action command="delete" search="file" path="{filename2}"/>'])
        self.addCleanup(backends.pop, 'test', None)
        ui = CLI.CliCallback(quiet=True)
        worker = Worker(ui, True, {'test': ['option1', 'option2', 'option3']})
        # Abort as the first file is deleted, after the deep search is queued
        with mock.patch.object(ui, 'append_text',
                               side_effect=lambda *_args: worker.abort()):
            list(worker.run())
        self.assertTrue(worker.deepscans)
        self.assertNotExists(filename1)
        self.assertExists(filename2)
        self.assertExists(bak)
        self.assertEqual(worker.total_deleted, 1)

    def test_abort_while_listing_files(self):
        """The wx thread may receive Abort while enumerating a directory."""
        path = self.write_file('still-listing', b'keep')
        cleaner = TestCleaner.action_to_cleaner(
            f'<action command="delete" search="file" path="{path}"/>')
        worker = Worker(mock.Mock(), True, {'test': ['option1']})

        def commands(_option):
            worker.abort()
            yield Command.Delete(path)

        with mock.patch.dict(backends, {'test': cleaner}), \
                mock.patch.object(cleaner, 'get_commands', commands):
            list(worker.run())
        self.assertTrue(worker.is_aborted)
        self.assertExists(path)
        self.assertEqual(0, worker.total_deleted)

    def test_abort_during_deletion(self):
        """A deletion that finished while aborting belongs in the report."""
        path = self.write_file('already-removed', b'gone')
        size = FileUtilities.getsize(path)
        collect = mock.Mock()
        worker = Worker(mock.Mock(), True, {'test': ['option1']},
                        result_callback=collect)
        delete = FileUtilities.delete

        def delete_then_abort(*args, **kwargs):
            removed = delete(*args, **kwargs)
            worker.abort()
            return removed

        with mock.patch.object(FileUtilities, 'delete', delete_then_abort):
            list(worker.execute(Command.Delete(path), 'test.option1'))
        self.assertNotExists(path)
        self.assertEqual((1, size), (worker.total_deleted, worker.total_bytes))
        collect.assert_called_once()

    def test_backends_cleared_mid_run(self):
        """A cleaner refresh during a run does not stop the worker"""
        filename1 = self.mkstemp(prefix='bleachbit-test-worker')
        filename2 = self.mkstemp(prefix='bleachbit-test-worker')
        backends['test1'] = TestCleaner.action_to_cleaner(
            f'<action command="delete" search="file" path="{filename1}"/>')
        backends['test2'] = TestCleaner.action_to_cleaner(
            f'<action command="delete" search="file" path="{filename2}"/>')
        self.addCleanup(backends.pop, 'test1', None)
        self.addCleanup(backends.pop, 'test2', None)
        worker = Worker(CLI.CliCallback(quiet=True), True,
                        {'test1': ['option1'], 'test2': ['option1']})
        run = worker.run()
        self.assertTrue(next(run))
        # register_cleaners() starts with backends.clear()
        del backends['test1']
        del backends['test2']
        while next(run):
            pass
        self.assertNotExists(filename1)
        self.assertNotExists(filename2)
        self.assertEqual(worker.total_errors, 0)

    def test_walk_files_cache_freed_after_run(self):
        """A finished run does not keep its walk.files listings"""
        dirname = self.mkdtemp(prefix='bleachbit-test-worker')
        self.write_file(os.path.join(dirname, 'foo'))
        backends['test'] = TestCleaner.action_to_cleaner(
            f'<action command="delete" search="walk.files" path="{dirname}"/>')
        self.addCleanup(backends.pop, 'test', None)
        worker = Worker(CLI.CliCallback(quiet=True), False,
                        {'test': ['option1']})
        list(worker.run())
        self.assertEqual(worker.total_deleted, 1)
        for plugin in ActionProvider.plugins:
            self.assertFalse(getattr(plugin, 'cache', (None,) * 4)[2], plugin)

    def test_walk_files_cache_per_run(self):
        """A run does not replay the files an earlier run deleted"""
        dirname = self.mkdtemp(prefix='bleachbit-test-worker')
        filename = self.write_file(os.path.join(dirname, 'foo'))
        backends['test'] = TestCleaner.action_to_cleaner(
            f'<action command="delete" search="walk.files" path="{dirname}"/>')
        self.addCleanup(backends.pop, 'test', None)
        for really_delete in (True, False):
            worker = Worker(CLI.CliCallback(quiet=True), really_delete,
                            {'test': ['option1']})
            list(worker.run())
        self.assertNotExists(filename)
        self.assertEqual(worker.total_deleted, 0)
        self.assertEqual(worker.total_errors, 0)
