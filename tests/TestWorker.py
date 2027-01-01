# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.


"""
Test case for module Worker
"""

import errno
import json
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
from bleachbit.Constant import clean_file_label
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


class PermissionErrorAction(ActionProvider):
    action_key = 'permission.error'

    def __init__(self, action_element):
        ActionProvider.__init__(self, action_element)
        self.err_no = getattr(errno, action_element.getAttribute('errno'))
        self.strerror = action_element.getAttribute('strerror')
        self.winerror = action_element.getAttribute('winerror')

    def get_commands(self):
        def fail():
            err = OSError(self.err_no, self.strerror, 'test path')
            if self.winerror:
                # Only Windows sets this by itself, so simulate it.
                err.winerror = int(self.winerror)
            raise err
        yield Command.Function(None, fail, 'Test permission error')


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
        if bytes_expected_posix is not None:
            # The 4096 in the expectations stands for this file's blocks
            bytes_expected_posix += common.disk_size(filename) - 4096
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

    def test_SymlinkRefusedNoTraceback(self):
        """Worker logs ELOOP and ENOTDIR refusals without a traceback"""
        path = self.write_file('test_symlink_refused', b'')
        for err_no in (errno.ELOOP, errno.ENOTDIR):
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

    @mock.patch('bleachbit.Worker._', lambda text: text)
    @mock.patch.object(FileUtilities, 'is_privileged')
    def test_access_denied_permission_hint(self, is_privileged):
        """Only suggest administrator privileges to unprivileged users."""
        eacces = os.strerror(errno.EACCES)
        cases = (
            # Permission error from the OS on POSIX
            ({'errno': 'EACCES', 'strerror': eacces}, True),
            # Permission error from the OS on Windows (winerror 5)
            ({'errno': 'EACCES', 'strerror': 'Access is denied',
              'winerror': '5'}, True),
            # Windows functions that wrap an OS permission error
            ({'errno': 'EACCES',
              'strerror': 'Access denied in delete_locked_file()'}, True),
            ({'errno': 'EACCES',
              'strerror': 'Access denied in delete_registry_value()'}, True),
            ({'errno': 'EACCES',
              'strerror': 'Access denied in delete_registry_key()'}, True),
            # Refusals raised by BleachBit
            ({'errno': 'EACCES', 'strerror': 'refusing to open a link'},
             False),
            ({'errno': 'ELOOP', 'strerror': os.strerror(errno.ELOOP)},
             False),
            ({'errno': 'ENOTDIR', 'strerror': os.strerror(errno.ENOTDIR)},
             False),
        )
        for attrs, counted in cases:
            astr = '<action command="permission.error" %s/>' % ' '.join(
                '%s="%s"' % item for item in attrs.items())
            cleaner = TestCleaner.action_to_cleaner(astr)
            for elevated in (False, True):
                with self.subTest(elevated=elevated, **attrs):
                    is_privileged.return_value = elevated
                    ui = mock.Mock(spec=CLI.CliCallback)
                    worker = Worker(ui, True, {'test': ['option1']})
                    with mock.patch.dict(backends, test=cleaner), \
                            self.assertLogs('bleachbit.Worker', level='ERROR'):
                        list(worker.run())
                    hints = sum('administrator privileges' in call.args[0]
                                for call in ui.append_text.call_args_list)
                    self.assertEqual(hints, int(counted and not elevated))
                    self.assertEqual(worker.total_errors, 1)
                    self.assertEqual(worker.total_access_denied_errors,
                                     int(counted))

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

    def test_message(self):
        """Worker shows a command's message under its row, not as an error"""
        class Skipped:
            def execute(self, _really_delete):
                yield {'label': 'Skip', 'n_deleted': 0, 'n_special': 0,
                       'path': 'path', 'size': 0, 'message': 'why'}

        ui = CLI.CliCallback(quiet=True)
        worker = Worker(ui, True, {'test': ['option1']})
        with mock.patch.object(ui, 'append_text') as append_text:
            list(worker.execute(Skipped(), 'option1'))
        self.assertEqual(append_text.call_count, 2)
        self.assertEqual(append_text.call_args, mock.call('why\n'))
        self.assertEqual(worker.total_errors, 0)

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

    def test_json_actions_rewrite_once_per_option(self):
        """Adjacent JSON actions on one file log one line per option"""
        dirname = self.mkdtemp()
        filename = self.write_file(os.path.join(dirname, 'merged.json'),
                                   text='{"a": 1, "b": 2, "c": 3}')
        other = self.write_file(os.path.join(dirname, 'other.json'),
                                text='{"a": 1}')
        cleaner = TestCleaner.actions_to_cleaner([
            f'<action command="json" search="file" path="{filename}" address="a"/>',
            f'<action command="json" search="file" path="{other}" address="a"/>',
            f'<action command="json" search="file" path="{filename}" address="b"/>'],
            one_option=True)
        option2 = TestCleaner.action_to_cleaner(
            f'<action command="json" search="file" path="{filename}" address="c"/>')
        cleaner.add_action('option2', option2.actions[0][1])
        cleaner.add_option('option2', 'name2', 'description2')
        backends['test'] = cleaner
        self.addCleanup(backends.pop, 'test', None)
        operations = {'test': ['option1', 'option2']}
        ui = CLI.CliCallback()
        for really_delete in (False, True):
            with mock.patch.object(ui, 'append_text') as append_text:
                worker = Worker(ui, really_delete, operations)
                for _ in worker.run():
                    pass
            self.assertEqual(worker.total_errors, 0)
            self.assertEqual(worker.total_special, 3)
            lines = [call.args[0] for call in append_text.call_args_list
                     if call.args[0].startswith(clean_file_label())]
            # one line per file in each option, not one per action
            self.assertEqual(len(lines), 3)
            self.assertEqual(2, sum(filename in line for line in lines))
        with open(filename, encoding='utf-8') as f:
            self.assertEqual(json.load(f), {})
        with open(other, encoding='utf-8') as f:
            self.assertEqual(json.load(f), {})

    def test_ini_actions_rewrite_once(self):
        """Adjacent INI actions on one file log one line"""
        dirname = self.mkdtemp()
        filename = self.write_file(
            os.path.join(dirname, 'vlc-qt-interface.ini'),
            text='[General]\nfiledialog-path=/x\nkeep=1\n\n'
                 '[RecentsMRL]\nlist=a\n\n[OpenDialog]\nnetMRL=b\n')
        other = self.write_file(os.path.join(dirname, 'other.ini'),
                                text='[RecentsMRL]\nlist=a\n')
        backends['test'] = TestCleaner.actions_to_cleaner([
            f'<action command="ini" search="file" path="{filename}" section="General" parameter="filedialog-path"/>',
            f'<action command="ini" search="file" path="{other}" section="RecentsMRL"/>',
            f'<action command="ini" search="file" path="{filename}" section="RecentsMRL"/>',
            f'<action command="ini" search="file" path="{filename}" section="OpenDialog" parameter="netMRL"/>'],
            one_option=True)
        self.addCleanup(backends.pop, 'test', None)
        ui = CLI.CliCallback()
        for really_delete in (False, True):
            with mock.patch.object(ui, 'append_text') as append_text:
                worker = Worker(ui, really_delete, {'test': ['option1']})
                for _ in worker.run():
                    pass
            self.assertEqual(worker.total_errors, 0)
            self.assertEqual(worker.total_special, 2)
            lines = [call.args[0] for call in append_text.call_args_list
                     if call.args[0].startswith(clean_file_label())]
            # one line per file, not one per action
            self.assertEqual(len(lines), 2)
            self.assertEqual(1, sum(filename in line for line in lines))
        with open(filename, encoding='utf-8') as f:
            self.assertEqual(f.read().split(), ['[General]', 'keep', '=', '1',
                                                '[OpenDialog]'])
        with open(other, encoding='utf-8') as f:
            self.assertEqual(f.read().strip(), '')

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
