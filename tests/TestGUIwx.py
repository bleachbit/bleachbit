# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
wxPython GUI tests
"""

# These tests reach into internals on purpose.
# pylint: disable=protected-access

import contextlib
import logging
import os
import unittest
from unittest import mock

from bleachbit.Options import options
from tests import common

try:
    import wx
except ImportError:
    wx = None
    HAVE_WX = False
else:
    HAVE_WX = True


WX_SMOKE_EXIT_MS = 500
# Loading Winapp2.ini cleaners on Windows can take several seconds.
LOADER_TIMEOUT_S = 60.0

BROWSER1_ID = '_fauxfox'
BROWSER2_ID = '_pseudromium'


@unittest.skipUnless(HAVE_WX, 'requires wxPython')
@common.pytest.mark.no_xdist
class GUIwxTestCase(common.BleachbitTestCase):
    app = None
    frame = None

    @classmethod
    def setUpClass(cls):
        """Create the shared wx App and main frame for all tests."""
        super().setUpClass()
        try:
            from bleachbit.GUIwx import Accessibility as AccessibilityModule
            from bleachbit.GUIwx import MainFrame as MainFrameModule
            from bleachbit.GUIwx import PreferencesDialog as PreferencesModule
            from bleachbit.GUIwx import WorkerThread as WorkerThreadModule
            from bleachbit.GUIwx.App import BleachBitWxApp
            cls.AccessibilityModule = AccessibilityModule
            cls.MainFrameModule = MainFrameModule
            cls.PreferencesModule = PreferencesModule
            cls.WorkerThreadModule = WorkerThreadModule
            cls.BleachBitWxApp = BleachBitWxApp
            # Keep the startup wipe scan inside the test sandbox.
            options.set_list('shred_drives', [cls.tempdir])
            cls.app = wx.GetApp() or BleachBitWxApp(False)
            cls.frame = cls.app.GetTopWindow()
            if cls.frame is not None:
                cls.frame.Hide()
        except (Exception, SystemExit) as exc:
            super().tearDownClass()
            raise unittest.SkipTest(
                'requires wx display support: %s' % (exc,)) from exc

    @classmethod
    def tearDownClass(cls):
        """Destroy the shared frame and clean up wx resources."""
        app = getattr(cls, 'app', None)
        frame = getattr(cls, 'frame', None)
        if frame is not None:
            loader = getattr(frame, '_loader_thread', None)
            if loader is not None:
                loader.join(timeout=5.0)
            handler = getattr(frame, '_log_handler', None)
            if handler is not None:
                logging.getLogger('bleachbit').removeHandler(handler)
                frame._log_handler = None
            frame.Destroy()
            cls.frame = None
        if app is not None:
            # Flush pending events so no stale callbacks access destroyed
            # widgets during app teardown.
            try:
                app.ProcessPendingEvents()
                # Destroy() defers top-level windows until idle. wxMSW 3.4
                # warns if they still exist when it unregisters their classes.
                if wx.Platform == '__WXMSW__':
                    wx.Yield()
            except Exception:
                pass
            # Exit the app's main loop if it is still running (e.g. after
            # the smoke test).  This releases internal wx threading state
            # (mutexes) that would otherwise segfault on interpreter exit.
            try:
                app.ExitMainLoop()
            except Exception:
                pass
            # wxGTK shares the GLib loop with subsequent GTK tests. Keep
            # the app alive while GLib can still dispatch its idle handler.
            if wx.Platform != '__WXGTK__':
                cls.app = None
        super().tearDownClass()

    def setUp(self):
        """Reset tree option state before each test."""
        super().setUp()
        if self._testMethodName != 'test_bleachbit_wx_app_smoke_mainloop':
            # The smoke test lets the MainLoop run the loader callbacks.
            self._wait_for_loader()
        for cleaner_id, option_id in (
                (BROWSER1_ID, 'cache'), (BROWSER1_ID, 'cookies'),
                (BROWSER2_ID, 'logs')):
            options.set_tree(cleaner_id, option_id, False)

    def _wait_for_loader(self):
        """Wait for the cleaner loader and run its completion callback.

        Starting the loader is itself queued with ``wx.CallAfter``, so
        drain pending events first: in a test run without the smoke
        test, it may not have started yet.  The loader posts
        ``_on_loader_done`` with ``wx.CallAfter`` too, so the thread can
        finish while that callback is still queued and
        ``_loader_thread`` is still set.  ``_start_worker`` then returns
        early, so join the thread first and drain the events after.
        """
        self.app.ProcessPendingEvents()
        loader = getattr(self.frame, '_loader_thread', None)
        if loader is None:
            return
        loader.join(timeout=LOADER_TIMEOUT_S)
        self.assertFalse(loader.is_alive(), 'Cleaners are still loading')
        self.app.ProcessPendingEvents()
        self.assertIsNone(self.frame._loader_thread)

    def _children(self, model, parent=None):
        """Return object children of a model item."""
        if parent is None:
            parent = self.MainFrameModule.dv.NullDataViewItem
        children = []
        count = model.GetChildren(parent, children)
        self.assertEqual(count, len(children))
        return [model.ItemToObject(child) for child in children]

    def test_bleachbit_wx_app_smoke_mainloop(self):
        """Run the wx App MainLoop briefly and exit."""
        self.assertIsInstance(self.app, self.BleachBitWxApp)
        self.assertIsNotNone(self.frame)
        self.assertIn('(wx alpha)', self.frame.GetTitle())
        wx.CallLater(WX_SMOKE_EXIT_MS, self.app.ExitMainLoop)
        self.app.MainLoop()
        # Run the callbacks queued during the MainLoop but not yet
        # dispatched, including the loader's, which can be queued after
        # the MainLoop exits.
        self._wait_for_loader()
        self.app.ProcessPendingEvents()
        self.assertIs(self.app.GetTopWindow(), self.frame)

    def test_about_version(self):
        """The native Mac About panel adds the bundle version itself."""
        import sys
        from wx import adv
        with mock.patch.object(adv, 'AboutBox') as show:
            self.frame._on_about(None)
            self.assertIn('wx alpha', show.call_args.args[0].GetVersion())
            if wx.Platform == '__WXMAC__':
                with mock.patch.object(sys, 'frozen', True, create=True):
                    self.frame._on_about(None)
                self.assertEqual(
                    'wx alpha', show.call_args.args[0].GetVersion())

    def test_system_information_copy(self):
        """Mask the account by default. Copy only what the user sees."""
        module = self.MainFrameModule
        original = 'Version = 1\nHome = /Users/tester'
        masked = 'Version = 1\nHome = ~'
        anonymize = mock.Mock(return_value=masked)
        with module._SystemInformationDialog(self.frame, original, anonymize) as dlg, \
                mock.patch.object(wx, 'TheClipboard') as clipboard:
            self.assertTrue(dlg._hide_names.GetValue())
            self.assertFalse(dlg._text_ctrl.IsEditable())
            anonymize.assert_called_once_with(original)
            for expected in (masked, original, masked):
                self.assertEqual(expected, dlg._text_ctrl.GetValue())
                dlg._on_copy(None)
                copied = clipboard.SetData.call_args.args[0].GetText()
                self.assertEqual(expected, copied)
                self.assertIn(module._('Copied system information to the clipboard.'),
                              dlg._copy_status.GetLabelText())
                dlg._hide_names.SetValue(not dlg._hide_names.GetValue())
                dlg._on_hide_names(None)
            clipboard.SetData.return_value = False
            dlg._on_copy(None)
            self.assertEqual(module._('Could not copy to the clipboard. Try again.'),
                             dlg._copy_status.GetLabelText())
            self.assertEqual(4, clipboard.Close.call_count)

    def test_copy_paths_busy_clipboard(self):
        """An unsuccessful transfer must not report that files were copied."""
        frame = self.frame
        with mock.patch.object(wx, 'TheClipboard') as clipboard, \
                mock.patch.object(frame, 'show_infobar') as notice, \
                mock.patch.object(frame, 'SetStatusText') as status:
            clipboard.Open.return_value = False
            frame._copy_paths(['first'])
            notice.assert_called_once()
            status.assert_not_called()
            clipboard.Close.assert_not_called()
            clipboard.Open.return_value = True
            clipboard.SetData.return_value = False
            frame._copy_paths(['second'])
            self.assertEqual(2, notice.call_count)
            status.assert_not_called()
            clipboard.Close.assert_called_once()
            clipboard.SetData.return_value = True
            frame._copy_paths(['first', 'second'])
            status.assert_called_once()
            self.assertEqual('first\nsecond',
                             clipboard.SetData.call_args.args[0].GetText())

    def test_gtk_menu_mnemonics_are_converted_for_wx(self):
        """GTK catalog labels retain mnemonics without leaking syntax."""
        convert = self.MainFrameModule._gtk_mnemonic_to_wx
        self.assertEqual('&Shred Files', convert('_Shred Files'))
        self.assertEqual('Sh&red Folders', convert('Sh_red Folders'))
        self.assertEqual(
            'Literal _ underscore && ampersand',
            convert('Literal __ underscore & ampersand'))
        self.assertEqual('Trailing_', convert('Trailing_'))

    def test_cleaner_tree_model_filters_and_toggles(self):
        """Test _CleanerTreeModel filtering and check-state toggles."""
        model = self.MainFrameModule._CleanerTreeModel()
        model.set_data([
            (BROWSER1_ID, 'Fauxfox', [
                ('cache', 'Cache'),
                ('cookies', 'Cookies'),
            ]),
            (BROWSER2_ID, 'Pseudromium', [
                ('logs', 'Logs'),
            ]),
        ])

        self.assertEqual(
            [BROWSER1_ID, BROWSER2_ID],
            [node.cleaner_id for node in self._children(model)])

        model.set_filter('cook')
        visible_cleaners = self._children(model)
        self.assertEqual(
            [BROWSER1_ID], [node.cleaner_id for node in visible_cleaners])
        b1_item = model.ObjectToItem(visible_cleaners[0])
        self.assertEqual(
            ['cookies'],
            [node.option_id for node in self._children(model, b1_item)])

        model.set_filter('faux')
        visible_cleaners = self._children(model)
        b1_item = model.ObjectToItem(visible_cleaners[0])
        self.assertEqual(
            ['cache', 'cookies'],
            [node.option_id for node in self._children(model, b1_item)])

        cache_item = model.ObjectToItem(
            model.option_node(BROWSER1_ID, 'cache'))
        self.assertTrue(model.SetValue(True, cache_item, 0))
        self.assertTrue(options.get_tree(BROWSER1_ID, 'cache'))
        self.assertTrue(model.GetValue(b1_item, 0))
        self.assertTrue(model.is_cleaner_partial(BROWSER1_ID))
        count = self.MainFrameModule._('%(count)d of %(total)d selected') % {
            'count': 1, 'total': 2}
        self.assertIn(count, model.GetValue(b1_item, 1))

        cleaner_attr = self.MainFrameModule.dv.DataViewItemAttr()
        self.assertTrue(model.GetAttr(b1_item, 1, cleaner_attr))

        self.assertTrue(model.SetValue(True, b1_item, 0))
        self.assertTrue(options.get_tree(BROWSER1_ID, 'cache'))
        self.assertTrue(options.get_tree(BROWSER1_ID, 'cookies'))
        self.assertFalse(model.is_cleaner_partial(BROWSER1_ID))
        self.assertNotIn(count, model.GetValue(b1_item, 1))

        self.assertTrue(model.SetValue(False, b1_item, 0))
        self.assertFalse(options.get_tree(BROWSER1_ID, 'cache'))
        self.assertFalse(options.get_tree(BROWSER1_ID, 'cookies'))
        self.assertFalse(model.GetValue(b1_item, 0))

    def test_filtered_parent_changes_only_visible_options(self):
        """Checking a Cache search result must never silently add Cookies."""
        model = self.MainFrameModule._CleanerTreeModel()
        model.set_data([(BROWSER1_ID, 'Fauxfox', [
            ('cache', 'Cache'), ('cookies', 'Cookies')])])
        model.set_filter('cache')
        parent = model.ObjectToItem(model.cleaner_node(BROWSER1_ID))
        self.assertTrue(model.SetValue(True, parent, 0))
        self.assertTrue(options.get_tree(BROWSER1_ID, 'cache'))
        self.assertFalse(options.get_tree(BROWSER1_ID, 'cookies'))
        self.assertFalse(model.is_cleaner_partial(BROWSER1_ID))
        model.set_filter('cookies')
        parent = model.ObjectToItem(model.cleaner_node(BROWSER1_ID))
        self.assertFalse(model.GetValue(parent, 0))
        self.assertTrue(model.SetValue(True, parent, 0))
        self.assertTrue(model.SetValue(False, parent, 0))
        self.assertTrue(options.get_tree(BROWSER1_ID, 'cache'))
        self.assertFalse(options.get_tree(BROWSER1_ID, 'cookies'))
        model.set_filter('')
        self.assertTrue(model.is_cleaner_partial(BROWSER1_ID))

    def test_results_rows_filter_and_sort(self):
        """Filtering or sorting must never transfer selection to another path."""
        from bleachbit.GUIwx.Results import ResultRow, Source
        frame = self.frame
        self.addCleanup(frame._clear_results)
        self.addCleanup(setattr, frame, '_filter_text', frame._filter_text)
        self.addCleanup(setattr, frame, '_errors_only', frame._errors_only)
        frame._filter_text = ''
        frame._errors_only = False
        frame._rows = [
            ResultRow(Source('system', 'cache', 'System', 'Cache'),
                      'delete', 20, '/tmp/b'),
            ResultRow(Source('firefox', 'cache', 'Firefox', 'Cache'),
                      'truncate', 5, '/home/user/.mozilla/cache'),
            ResultRow(Source('chromium', 'history', 'Chromium', 'History'),
                      'delete', 10, '/home/user/.config/chromium')]
        frame._refresh_results()
        self.assertIs(frame._visible, frame._rows)
        self.assertEqual(3, frame.results.GetItemCount())
        frame.results.Select(0)
        self.assertEqual(['/tmp/b'], frame._selected_paths())

        def assert_no_file_target():
            self.assertEqual([], frame._selected_paths())
            self.assertFalse(frame.btn_keep.IsEnabled())
            self.assertFalse(frame.btn_copy.IsEnabled())
            self.assertEqual('', frame.selected_path.GetValue())
            with mock.patch.object(frame.results, 'PopupMenu') as popup:
                frame._on_result_context_menu(None)
                popup.assert_not_called()

        for needle in ('mozilla', 'firefox', 'truncate'):
            frame._filter_text = needle
            frame._refresh_results()
            self.assertEqual([frame._rows[1]], frame._visible)
            assert_no_file_target()
        frame._errors_only = True
        frame._refresh_results()
        # The Errors only checkbox applies only to the Log.
        self.assertEqual(1, frame.results.GetItemCount())
        frame._errors_only = False
        frame._filter_text = ''
        frame._refresh_results()
        frame.results.Select(0)
        event = mock.Mock()
        event.GetColumn.return_value = self.MainFrameModule.COL_SIZE
        frame._on_result_col_click(event)
        self.assertEqual([5, 10, 20], [r.size for r in frame._rows])
        assert_no_file_target()
        frame.results.Select(0)
        frame.results.Select(1)
        frame._on_result_col_click(event)
        self.assertEqual([20, 10, 5], [r.size for r in frame._rows])
        assert_no_file_target()
        event.GetColumn.return_value = self.MainFrameModule.COL_NAME
        frame._on_result_col_click(event)
        self.assertEqual(['b', 'cache', 'chromium'],
                         [r.filename for r in frame._rows])
        event.GetColumn.return_value = self.MainFrameModule.COL_FOLDER
        frame._on_result_col_click(event)
        self.assertEqual(sorted(r.folder for r in frame._rows),
                         [r.folder for r in frame._rows])

    def test_files_with_common_prefix(self):
        """Names stay distinct and the original paths are used for actions."""
        from bleachbit.GUIwx.Results import Results
        frame = self.frame
        folder = os.path.join(self.tempdir, 'a' * 140)
        paths = [os.path.join(folder, name) for name in ('a.png', 'b.png')]
        data = Results()
        for path in paths:
            data.append('system.cache', 'Delete', 4, path)
        self.addCleanup(frame._clear_results)
        with mock.patch.object(frame, '_filter_text', ''):
            frame._rows = data.rows
            frame._refresh_results()
            self.assertEqual('a.png', frame.results.GetItemText(0))
            self.assertEqual('b.png', frame.results.GetItemText(1))
            self.assertEqual(folder, frame.results.GetItemText(1, 1))
            frame.results.Select(1)
            frame._on_file_selection(mock.Mock())
            self.assertTrue(frame.selected_path.IsMultiLine())
            self.assertEqual(paths[1], frame.selected_path.GetValue())
            frame.results.Select(0)
            # A range change on a virtual list may produce no per-row
            # event. Reproduce the old single selection until UI update.
            frame._show_file_selection(1, paths[1])
            update = wx.UpdateUIEvent(frame.results.GetId())
            frame.results.GetEventHandler().ProcessEvent(update)
            self.assertEqual(self.MainFrameModule._('Selected rows: %d') % 2,
                             frame.selected_path.GetValue())
            self.assertEqual(paths, frame._selected_paths())

    @common.skipUnlessLinux
    def test_file_list_displays_nonprintable_paths(self):
        """Keep a Linux path byte-for-byte while showing one readable row."""
        from bleachbit.GUIwx.Results import Results
        frame = self.frame
        self.addCleanup(options.set_whitelist_paths,
                        options.get_whitelist_paths())
        self.addCleanup(frame._clear_results)
        self.addCleanup(setattr, frame, '_filter_text', frame._filter_text)
        raw = os.fsdecode(b'line\nbreak-\x80')
        path = self.write_file(os.path.join(self.tempdir, raw), b'test')
        data = Results()
        data.append('system.tmp', 'Delete', 4, path)
        frame._rows = data.rows
        frame._filter_text = ''
        frame._refresh_results()
        self.assertEqual(repr(raw), frame.results.GetItemText(0))
        frame.results.Select(0)
        frame._on_file_selection(mock.Mock())
        shown = frame.selected_path.GetValue()
        self.assertEqual(repr(path), shown)
        self.assertTrue(shown.isprintable())
        frame._filter_text = shown.lower()
        frame._refresh_results()
        self.assertEqual(1, frame.results.GetItemCount())
        frame.results.Select(0)
        frame._on_file_selection(mock.Mock())
        self.assertEqual(shown, frame.selected_path.GetValue())
        self.assertEqual([path], frame._selected_paths())
        frame._on_keep_selected(None)
        self.assertIn(('file', path), options.get_whitelist_paths())

    def test_file_search_ignores_stale_replies(self):
        """A previous filter cannot replace the view after a newer request."""
        from bleachbit.GUIwx.Results import Results
        frame = self.frame
        module = self.MainFrameModule
        data = Results()
        for name in ('first', 'middle', 'last'):
            data.append('demo.cache', 'Delete', 12, name)
        data.append('demo.history', 'Skip', None, 'other')
        self.addCleanup(frame._clear_results)
        self.addCleanup(setattr, frame, '_filter_text', frame._filter_text)
        frame._rows = data.rows

        def search(text):
            frame._filter_text = text
            frame._refresh_results()
            job = frame._file_search
            self.assertIsNotNone(job)
            job.join(timeout=5)
            self.assertFalse(job.is_alive())
            # The reply is pending on the main thread.
            self.assertEqual(0, frame.results.GetItemCount())
            return job

        with mock.patch.object(module, '_BACKGROUND_SEARCH_ROWS', 2):
            old = search('first')
            search('last')
            self.app.ProcessPendingEvents()
            self.assertEqual(['last'], [r.path for r in frame._visible])
            frame.results.Select(0)
            frame._search_complete(old, [data.rows[0]])
            self.assertEqual(['last'], frame._selected_paths())
            search('cache')
            self.app.ProcessPendingEvents()
            self.assertEqual(3, frame.results.GetItemCount())
            self.assertEqual([], frame._selected_paths())
            search('skip')
            self.app.ProcessPendingEvents()
            self.assertEqual([data.rows[-1]], frame._visible)
            search('delete')
            frame._clear_results()
            self.app.ProcessPendingEvents()
            self.assertEqual([], frame._visible)

    def test_large_preview_keeps_detail_off_ui_queue(self):
        """The worker hands off all rows without per-file UI callbacks."""
        from bleachbit.Cleaner import Cleaner, backends
        from bleachbit.GUIwx import Results

        class Command:
            def __init__(self, number):
                self.number = number

            def execute(self, _delete):
                yield {'label': 'Delete', 'path': 'item-%d' % self.number,
                       'size': 20, 'n_deleted': 1, 'n_special': 0}

        count = 10000
        cleaner = Cleaner(BROWSER1_ID, 'Browser')
        cleaner.add_option('cache', 'Cache', 'Browser cache')
        cleaner.get_commands = lambda _oid: (Command(i) for i in range(count))
        frame = self.frame
        self.addCleanup(frame._clear_results)
        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}), \
                mock.patch.object(Results, 'bytes_to_human') as fmt:
            frame._start_worker(False, {BROWSER1_ID: ['cache']})
            thread = frame._worker_thread
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertFalse(frame._rows)
            self.assertLess(len(thread._ui_proxy._queue), 20)
            self.app.ProcessPendingEvents()
            self.assertEqual([], thread.ui_errors)
            self.assertIsNone(frame._worker_thread)
            self.assertEqual(count, thread.worker.total_deleted)
            self.assertEqual(count * 20, thread.worker.total_bytes)
            self.assertIs(frame._rows, thread.results.rows)
            self.assertEqual(count, len(frame._rows))
            self.assertIs(frame._rows[0].source, frame._rows[-1].source)
            self.assertNotIn('item-0', frame.log.GetValue())
            fmt.assert_not_called()
            fmt.return_value = '20 B'
            self.assertEqual('20 B', frame._rows[-1].size_human)
            fmt.assert_called_once_with(20)
        self.assertEqual('item-9999', frame._rows[-1].path)
        self.assertEqual('Browser', frame._rows[-1].source.cleaner_name)

    @common.skipUnlessMac
    def test_mac_access_note(self):
        """Only a source launch needs the explanation about Python."""
        frame = self.frame
        module = self.MainFrameModule
        with mock.patch.object(frame, '_focused', None), \
                mock.patch.object(frame, '_outcome', None), \
                mock.patch.object(frame, '_selection', {}):
            frame._refresh_overview()
            self.assertIn('Python', frame.overview.readable_text())
            with mock.patch.object(module.sys, 'frozen', True, create=True):
                frame._refresh_overview()
                self.assertIn('macOS', frame.overview.readable_text())
                self.assertNotIn('Python', frame.overview.readable_text())
        frame._refresh_overview()

    def test_overview_explains_focused_option(self):
        """The tree owns selection. Browsing explanations leaves it intact."""
        from bleachbit.Cleaner import Cleaner, backends
        module = self.MainFrameModule
        frame = self.frame
        cleaner = Cleaner(BROWSER1_ID, 'Fauxfox', 'A web browser.')
        # Match IDs even when the option names have identical translations.
        cleaner.add_option('cache', 'Cache', 'First description')
        cleaner.add_option('cookies', 'Cache', 'Second description')
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame.tree_search.SetValue, '')
        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}, clear=True), \
                mock.patch.object(frame, '_outcome', None), \
                mock.patch.object(frame, '_run_scope', {}):
            frame._populate_tree()
            frame.notebook.SetSelection(module.OVERVIEW)
            frame._find_options('cache')
            self.assertEqual('Cache', frame.tree_search.GetValue())
            self.assertEqual({}, frame._collect_operations())
            model = frame._tree_model
            evt = mock.Mock()
            for node, detail in (
                    (model.cleaner_node(BROWSER1_ID), 'A web browser.'),
                    (model.option_node(BROWSER1_ID, 'cookies'), 'Second description')):
                evt.GetItem.return_value = model.ObjectToItem(node)
                frame._on_tree_selection(evt)
                self.assertIn(detail, frame.overview.readable_text())
            self.assertEqual({}, frame._collect_operations())
            self.assertTrue(model.SetValue(True, evt.GetItem(), 0))
            self.assertEqual({BROWSER1_ID: ['cookies']}, frame._selection)
            frame._outcome = {'kicker': 'Run',
                              'title': '1 MB', 'summary': 'Done'}
            frame._focused = model.option_node(BROWSER1_ID, 'cache')
            frame._refresh_overview()
            self.assertIn(module._('Not selected'),
                          frame.overview.readable_text())
            with mock.patch.object(frame, '_current_really_delete', True):
                frame._refresh_overview()
                self.assertIn(module._('For your next clean'),
                              frame.overview.readable_text())
            frame.tree_search.SetValue('other')
            self.app.ProcessPendingEvents()
            hidden = module._('Hidden by search: %d') % 1
            self.assertIn(hidden, frame.GetStatusBar().GetStatusText(1))
            frame.tree_search.SetValue('Cache')
            frame.tree_search.SetValue('other')
            frame.tree_search.SetValue('')
            self.app.ProcessPendingEvents()
            self.assertNotIn(hidden, frame.GetStatusBar().GetStatusText(1))
            self.assertEqual(
                {BROWSER1_ID: ['cookies']}, frame._collect_operations())

    def test_files_from_preview_and_keep_list(self):
        """A kept file remains inspectable as Skip and reduces the real total."""
        from bleachbit.Cleaner import Cleaner, backends
        from bleachbit.Command import Delete
        frame = self.frame
        module = self.MainFrameModule
        paths = [self.write_file(os.path.join(self.tempdir, name), b'test')
                 for name in ('first.tmp', 'last.tmp')]
        cleaner = Cleaner(BROWSER1_ID, 'Fauxfox', 'Example browser')
        cleaner.add_option('cache', 'Cache', 'Temporary files')
        cleaner.get_commands = lambda _oid: (Delete(path) for path in paths)
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame._clear_results)
        self.addCleanup(options.set_whitelist_paths,
                        options.get_whitelist_paths())
        self.addCleanup(frame.notebook.SetSelection, module.OVERVIEW)
        self.addCleanup(frame.filter_entry.SetValue, '')
        self.addCleanup(frame.log_filter.SetValue, '')
        self.addCleanup(frame.chk_errors_only.SetValue, False)
        self.addCleanup(setattr, frame, '_errors_only', False)

        def preview():
            frame._on_preview(None)
            thread = frame._worker_thread
            thread.join(timeout=5)
            self.app.ProcessPendingEvents()
            self.assertEqual([], thread.ui_errors)
            self.assertIsNone(frame._worker_thread)
            self.assertEqual(module.OVERVIEW, frame.notebook.GetSelection())
            self.assertEqual(0, frame.results.GetItemCount())
            self.assertTrue(frame.overview.files.IsShown())
            self.assertFalse(frame._stale)
            return thread.worker

        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}, clear=True):
            frame._populate_tree()
            frame._tree_model.set_option_checked(BROWSER1_ID, 'cache', True)
            first = preview()
            self.assertEqual(2, first.total_deleted)
            before = frame.overview.readable_text()
            frame._show_files(None)
            self.assertFalse(frame._splitter.IsSplit())
            self.assertEqual(2, frame.results.GetItemCount())
            frame.filter_entry.SetValue('LAST.TMP')
            self.assertEqual(1, frame.results.GetItemCount())
            self.assertEqual(
                os.path.basename(paths[1]), frame.results.GetItemText(0))
            self.assertEqual(before, frame.overview.readable_text())
            frame.results.Select(0)
            frame._on_keep_selected(None)
            self.assertIn(('file', paths[1]), options.get_whitelist_paths())
            self.assertTrue(frame._stale)
            self.assertIn(frame._stale, frame.overview.readable_text())
            self.assertEqual(frame._stale, frame.overview.title.GetLabelText())
            self.assertNotIn(module._("Items marked for deletion: %d") % 2,
                             frame.overview.readable_text())
            self.assertIn('Fauxfox - Cache', frame.overview.readable_text())
            frame._focus_overview(None)
            self.assertTrue(frame._splitter.IsSplit())
            frame._show_files(None)
            self.assertEqual(2, frame.results.GetItemCount())
            second = preview()
            self.assertEqual(1, second.total_deleted)
            self.assertIn(module._("Items marked for deletion: %d") % 1,
                          frame.overview.readable_text())
            self.assertEqual(2, len(frame._rows))
            self.assertEqual(module._('Skip'), frame._rows[1].action)
            self.assertTrue(frame._can_shred_rows(frame._rows[:1]))
            self.assertFalse(frame._can_shred_rows(frame._rows))
            self.assertFalse(frame._can_shred_rows(frame._rows[1:]))
            frame.append_text('permission error', 'error')
            frame._show_errors(None)
            self.assertEqual(module.LOG, frame.notebook.GetSelection())
            self.assertEqual('[!] permission error', frame.log.GetValue())
            frame.log_filter.SetValue('nothing')
            self.assertEqual('', frame.log.GetValue())
            self.assertTrue(frame.log_hint.IsShown())
            self.assertEqual(module._('No matching log messages.'),
                             frame.log_hint.GetLabel())
            frame._show_files(None)
            self.assertEqual(2, frame.results.GetItemCount())
            frame._focus_tree_search(None)
            frame._tree_model.set_option_checked(BROWSER1_ID, 'cache', False)
            self.assertTrue(frame._stale)
            node = frame._tree_model.option_node(BROWSER1_ID, 'cache')
            self.assertEqual(node.label, node.display)
            self.assertFalse(frame.btn_clean.IsEnabled())
            frame._tree_model.set_option_checked(BROWSER1_ID, 'cache', True)
            self.assertTrue(frame.btn_clean.IsEnabled())
            preview()
            self.assertEqual('', frame.log_filter.GetValue())
            self.assertFalse(frame.chk_errors_only.GetValue())
            frame.notebook.SetSelection(module.LOG)
            self.assertIn(module._('Files to be deleted: %d') % 1,
                          frame.log.GetValue())
            self.assertFalse(frame.log_hint.IsShown())
            frame._show_errors(None)
            self.assertTrue(frame.log_hint.IsShown())
            self.assertEqual(module._('No errors to show.'),
                             frame.log_hint.GetLabel())
            frame._focus_overview(None)
            frame._on_deselect_all(None)
            self.assertFalse(frame.btn_clean.IsEnabled())
            self.assertIsNone(frame._outcome)
            self.assertFalse(frame.overview.files.IsShown())
            self.assertEqual([], frame._rows)
            self.assertEqual(0, frame.results.GetItemCount())
            frame._show_files(None)
            self.assertEqual(module._('Select options in Overview, then run a preview.'),
                             frame.file_count.GetLabelText())
            for path in paths:
                self.assertTrue(os.path.isfile(path))

    def test_find_in_current_page(self):
        """Find selects the current query without switching pages."""
        frame = self.frame
        module = self.MainFrameModule
        self.addCleanup(frame.notebook.SetSelection,
                        frame.notebook.GetSelection())
        for page, search in ((module.OVERVIEW, frame.tree_search),
                             (module.FILES, frame.filter_entry),
                             (module.LOG, frame.log_filter)):
            with self.subTest(page=page), mock.patch.object(search, 'SetFocus') as focus, \
                    mock.patch.object(search, 'SelectAll') as select:
                frame.notebook.SetSelection(page)
                frame._focus_filter(None)
                self.assertEqual(page, frame.notebook.GetSelection())
                focus.assert_called_once()
                select.assert_called_once()

    @unittest.skipUnless(
        HAVE_WX and wx.Platform == '__WXMAC__', 'requires wxMac')
    def test_space_toggles_cleaner_tree(self):
        """Space on macOS toggles the current row through the tree model."""
        frame = self.frame
        model = frame._tree_model
        self.addCleanup(frame._populate_tree)
        model.set_data([(BROWSER1_ID, 'Fauxfox', [('cache', 'Cache')])])
        item = model.ObjectToItem(model.option_node(BROWSER1_ID, 'cache'))

        def press_space():
            evt = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
            evt.SetKeyCode(wx.WXK_SPACE)
            evt.SetEventObject(frame.tree)
            frame.tree.GetEventHandler().ProcessEvent(evt)

        with mock.patch.object(frame.tree, 'GetSelection', return_value=item):
            press_space()
            self.assertTrue(options.get_tree(BROWSER1_ID, 'cache'))
            press_space()
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cache'))
            with mock.patch.object(model, 'confirm_enable', return_value=False):
                press_space()
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cache'))

    def _record_navigation(self, window):
        """Capture navigation events that reach ``window``.

        The events are not skipped, so keyboard focus does not move.
        """
        seen = []

        def on_navigate(evt):
            seen.append((evt.GetDirection(), evt.GetCurrentFocus()))

        window.Bind(wx.EVT_NAVIGATION_KEY, on_navigate)
        self.addCleanup(window.Unbind, wx.EVT_NAVIGATION_KEY,
                        handler=on_navigate)
        return seen

    @unittest.skipUnless(
        HAVE_WX and wx.Platform == '__WXMSW__', 'requires wxMSW')
    def test_tab_leaves_cleaner_tree(self):
        """Tab in the cleaner tree moves focus away (issue #2344)."""
        tree = self.frame.tree
        seen = self._record_navigation(tree.GetParent())
        for shift, key_code in ((False, wx.WXK_TAB), (True, wx.WXK_TAB),
                                (False, wx.WXK_RIGHT)):
            # Go through the real binding, as the key would on Windows.
            evt = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
            evt.SetKeyCode(key_code)
            evt.SetShiftDown(shift)
            evt.SetEventObject(tree.GetMainWindow())
            tree.GetMainWindow().GetEventHandler().ProcessEvent(evt)
        # Tab goes forward, Shift+Tab backward; Right stays in the tree.
        self.assertEqual([True, False], [fwd for fwd, _focus in seen])

    @unittest.skipUnless(
        HAVE_WX and wx.Platform == '__WXMSW__', 'requires wxMSW')
    def test_tab_leaves_results_list(self):
        """Tab leaves the Files list when no file is selected (issue #2344)."""
        frame = self.frame
        notebook = frame.notebook
        self.addCleanup(notebook.SetSelection, notebook.GetSelection())
        notebook.SetSelection(self.MainFrameModule.FILES)
        frame._clear_results()
        seen = self._record_navigation(notebook.GetParent())

        # On Windows the nearest ancestor with wx.TAB_TRAVERSAL turns
        # Tab into a navigation event it sends to itself.
        handler = frame.results
        while not handler.HasFlag(wx.TAB_TRAVERSAL):
            handler = handler.GetParent()
        evt = wx.NavigationKeyEvent()
        evt.SetDirection(True)
        evt.SetFromTab(True)
        evt.SetEventObject(handler)
        # The hidden frame has no reliable focus. Start at the list,
        # otherwise navigation can start at the preceding search box.
        evt.SetCurrentFocus(frame.results)
        handler.GetEventHandler().ProcessEvent(evt)

        # wxMSW skips the read-only single-line path. With Copy and Keep
        # disabled, Tab should leave the notebook.
        self.assertEqual([(True, notebook)], seen)

    def _send_context_menu(self, window, pos):
        """Send ``wx.EVT_CONTEXT_MENU`` from ``window`` at ``pos``."""
        evt = wx.ContextMenuEvent(
            wx.wxEVT_CONTEXT_MENU, window.GetId(), pos)
        evt.SetEventObject(window)
        window.GetEventHandler().ProcessEvent(evt)

    def test_keyboard_opens_tree_context_menu(self):
        """Shift+F10 in the cleaner tree opens its menu (issue #2352)."""
        tree = self.frame.tree
        option = self.MainFrameModule._OptionNode(
            BROWSER1_ID, 'cache', 'Cache')
        current = self.frame._tree_model.ObjectToItem(option)
        labels = []

        def popup_menu(menu, *_args):
            labels.extend(mi.GetItemLabelText()
                          for mi in menu.GetMenuItems())
            return True

        with mock.patch.object(tree, 'PopupMenu',
                               side_effect=popup_menu) as popup, \
                mock.patch.object(
                    tree, 'GetCurrentItem', return_value=current), \
                mock.patch.object(
                    tree, 'GetItemRect',
                    return_value=wx.Rect(10, 20, 30, 15)):
            # A mouse click is left to EVT_DATAVIEW_ITEM_CONTEXT_MENU.
            # wxOSX sends that from its own EVT_CONTEXT_MENU handler,
            # so the skipped event can still open one menu there.
            self._send_context_menu(tree.GetMainWindow(), wx.Point(5, 5))
            if wx.Platform == '__WXMAC__':
                self.assertLessEqual(popup.call_count, 1)
            else:
                popup.assert_not_called()
            popup.reset_mock()
            del labels[:]
            # Shift+F10 and the Menu key have no position; the menu is
            # for the focused option and opens at its row's rect.
            self._send_context_menu(
                tree.GetMainWindow(), wx.DefaultPosition)
            popup.assert_called_once()
            self.assertEqual(
                wx.Point(10, 35), popup.call_args[0][1])
        self.assertTrue(
            any(BROWSER1_ID in label for label in labels), labels)

    def test_open_file_location(self):
        """Open one containing folder and explain a removed location."""
        from bleachbit.GUIwx.Results import ResultRow, Source
        frame = self.frame
        module = self.MainFrameModule
        path = self.write_file('cached', b'test')
        folder = self.mkdir('old-cache')
        other = os.path.join(folder, 'removed')
        row = ResultRow(Source(BROWSER1_ID, 'cache', 'Browser', 'Cache'),
                        'Delete', 5, path)

        def open_from_popup(menu, _pos):
            item = menu.GetMenuItems()[1]
            if item.IsEnabled():
                event = wx.CommandEvent(wx.wxEVT_MENU, item.GetId())
                event.SetEventObject(menu)
                self.assertTrue(menu.ProcessEvent(event))
            return True

        with mock.patch.object(frame.results, 'PopupMenu', open_from_popup), \
                mock.patch.object(frame, '_selected_rows') as selected, \
                mock.patch.object(frame, 'show_infobar') as notice, \
                mock.patch.object(module, 'run_external_nowait') as launch:
            selected.return_value = [row, row._replace(path=other)]
            frame._on_result_context_menu(None)
            launch.assert_not_called()
            selected.return_value = [row, row._replace(path=folder)]
            with mock.patch.object(frame, '_open_folder') as show:
                frame._on_result_context_menu(None)
                show.assert_called_once_with(os.path.dirname(path), None)
            selected.return_value = [row]
            frame._on_result_context_menu(None)
            launch.assert_called_once()
            notice.assert_not_called()
            launch.reset_mock()
            os.rmdir(folder)
            selected.return_value = [row._replace(path=other)]
            frame._on_result_context_menu(None)
            launch.assert_not_called()
            notice.assert_called_once()

    def test_keep_only_available_results(self):
        """A deleted folder must not be saved as a single file."""
        frame = self.frame
        folder = self.mkdir('cache-folder')
        path = self.write_file('cache-file', b'test')
        missing = self.mkdir('removed-folder')
        os.rmdir(missing)
        self.addCleanup(options.set_whitelist_paths,
                        options.get_whitelist_paths())
        options.set_whitelist_paths([])
        with mock.patch.object(frame, 'show_infobar') as notice, \
                mock.patch.object(frame, '_invalidate_preview') as invalidate:
            frame._whitelist_paths([missing, folder, path, path])
            self.assertEqual([('folder', folder), ('file', path)],
                             options.get_whitelist_paths())
            notice.assert_called_once()
            self.assertEqual(wx.ICON_WARNING, notice.call_args[0][1])
            invalidate.assert_called_once()
            frame._whitelist_paths([folder, path])
            invalidate.assert_called_once()
            notice.assert_called_once()

    def test_shred_only_selected_file_deletions(self):
        """Shredding from Files requires a fresh review of safe targets."""
        from bleachbit.Cleaner import Cleaner, backends
        from bleachbit.GUIwx.Results import ResultRow, Source
        frame = self.frame
        cleaner = Cleaner(BROWSER1_ID, 'Browser')
        cleaner.add_option('cache', 'Cache', 'Temporary files')
        row = ResultRow(Source(BROWSER1_ID, 'cache', 'Browser', 'Cache'),
                        'Delete', 5, self.write_file('cache', b'test'), True)

        def choose_shred(menu, _pos):
            item = menu.GetMenuItems()[2]
            self.assertTrue(item.IsEnabled())
            event = wx.CommandEvent(wx.wxEVT_MENU, item.GetId())
            event.SetEventObject(menu)
            self.assertTrue(menu.ProcessEvent(event))
            return True

        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}), \
                mock.patch.object(frame, '_stale', ''), \
                mock.patch.object(frame, '_partial', False), \
                mock.patch.object(frame, '_current_really_delete', False), \
                mock.patch.object(frame.results, 'PopupMenu', choose_shred), \
                mock.patch.object(frame, '_selected_rows', return_value=[row, row]), \
                mock.patch.object(frame, 'shred_paths') as shred:
            frame._on_result_context_menu(None)
            shred.assert_called_once_with(
                [row.path], force_preview=True, files_only=True)
            for invalid in (row._replace(is_delete=False),
                            row._replace(path=self.tempdir),
                            row._replace(path='')):
                self.assertFalse(frame._can_shred_rows([row, invalid]))
            with mock.patch.object(cleaner, 'get_warning', return_value='Protected'):
                self.assertFalse(frame._can_shred_rows([row]))
            for attr in ('_stale', '_partial', '_current_really_delete'):
                with mock.patch.object(frame, attr, True):
                    self.assertFalse(frame._can_shred_rows([row]))

    def test_keyboard_opens_results_context_menu(self):
        """Shift+F10 in the Results list opens its menu (issue #2352)."""
        results = self.frame.results
        from bleachbit.GUIwx.Results import ResultRow, Source
        row = ResultRow(Source(BROWSER1_ID, 'cache', 'Browser', 'Cache'),
                        'delete', 5, os.path.join(self.tempdir, 'a.txt'))
        results.SetItemCount(1)
        results.Focus(0)
        rect = results.GetItemRect(0)
        pos = wx.Point(rect.GetLeft(), rect.GetBottom() + 1)

        def copy_from_popup(menu, _pos):
            item = menu.GetMenuItems()[0]
            event = wx.CommandEvent(wx.wxEVT_MENU, item.GetId())
            event.SetEventObject(menu)
            self.assertTrue(menu.ProcessEvent(event))
            return True

        with mock.patch.object(results, 'PopupMenu',
                               side_effect=copy_from_popup) as popup, \
                mock.patch.object(self.frame, '_copy_paths') as copy, \
                mock.patch.object(
                    self.frame, '_selected_rows', return_value=[row]):
            # A mouse click is left to EVT_LIST_ITEM_RIGHT_CLICK.
            self._send_context_menu(results, wx.Point(5, 5))
            popup.assert_not_called()
            # Shift+F10 and the Menu key have no position; the menu
            # opens at the focused row's rect.
            self._send_context_menu(results, wx.DefaultPosition)
            popup.assert_called_once()
            self.assertEqual(pos, popup.call_args[0][1])
            copy.assert_called_once_with([row.path])
        results.SetItemCount(0)

    def test_wx_ui_proxy_batches_callbacks(self):
        """Test WxUIProxy event batching and rescheduling."""
        class Target:
            def __init__(self):
                self.calls = []
                self.batches = []

            def begin_batch(self):
                self.batches.append('begin')

            def end_batch(self):
                self.batches.append('end')

            def append_text(self, *args, **kwargs):
                self.calls.append(('append_text', args, kwargs))

        scheduled_after = []
        scheduled_later = []

        def call_after(func, *args, **kwargs):
            scheduled_after.append((func, args, kwargs))

        def call_later(delay, func, *args, **kwargs):
            scheduled_later.append((delay, func, args, kwargs))

        proxy_class = self.WorkerThreadModule.WxUIProxy
        target = Target()
        with mock.patch.object(proxy_class, '_CHUNK_SIZE', 2), \
                mock.patch.object(self.WorkerThreadModule.wx, 'CallAfter', call_after), \
                mock.patch.object(self.WorkerThreadModule.wx, 'CallLater', call_later):
            proxy = proxy_class(target)
            proxy.append_text('one')
            proxy.append_text('two')
            proxy.append_text('three', tag='error')
            self.assertEqual(1, len(scheduled_after))
            callback, args, kwargs = scheduled_after[0]
            callback(*args, **kwargs)
            self.assertEqual(
                ['one', 'two'], [call[1][0] for call in target.calls])
            self.assertEqual(1, len(scheduled_later))
            # Second flush drains the queue; no further reschedule needed.
            delay, callback, args, kwargs = scheduled_later[0]
            self.assertGreater(delay, 0)  # wxOSX requires a positive timeout.
            callback(*args, **kwargs)

        self.assertEqual(
            ['one', 'two', 'three'],
            [call[1][0] for call in target.calls])
        self.assertEqual(['begin', 'end', 'begin', 'end'], target.batches)
        self.assertEqual([], proxy.errors)
        with self.assertRaises(AttributeError):
            getattr(proxy, 'not_forwarded')

    def test_worker_diagnostics_are_batched_until_log_is_open(self):
        """Keep a burst of errors searchable without painting a hidden log."""
        frame = self.frame
        module = self.MainFrameModule
        frame.notebook.SetSelection(module.OVERVIEW)
        frame.log_filter.ChangeValue('')
        frame.log.ChangeValue('')
        frame._log_query = ''
        frame._log_entries = []
        self.addCleanup(frame.notebook.SetSelection, module.OVERVIEW)
        self.addCleanup(frame.log_filter.SetValue, '')
        self.addCleanup(frame.chk_errors_only.SetValue, False)
        self.addCleanup(setattr, frame, '_errors_only', False)
        thread = self.WorkerThreadModule.WorkerThread(
            frame, False, {'system': ['tmp']})

        def run():
            for i in range(1000):
                frame._log_from_any_thread('error %d\n' % i, 'error')
            thread.worker.ui.append_text('summary\n')
            yield False

        with mock.patch.object(frame, '_worker_thread', thread), \
                mock.patch.object(thread.worker, 'run', run), \
                mock.patch.object(module, '_LOG_DISPLAY_LINE_CAP', 5):
            thread.start()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(2, len(thread._ui_proxy._queue))
            self.app.ProcessPendingEvents()
            self.assertEqual([], thread.ui_errors)
            self.assertEqual(1001, len(frame._log_entries))
            self.assertEqual(('summary\n', None), frame._log_entries[-1])
            self.assertEqual('', frame.log.GetValue())
            frame._show_errors(None)
            self.assertIn('[!] error 0', frame.log.GetValue())
            self.assertNotIn('error 999', frame.log.GetValue())
            frame.log_filter.SetValue('error 999')
            self.assertEqual('[!] error 999\n', frame.log.GetValue())

    def test_settings_read_error_cancel(self):
        """Cancel blocks both clean and shred, even with confirmations off."""
        frame = self.frame
        module = self.MainFrameModule
        for key, value in (('expert_mode', True), ('delete_confirmation', False)):
            self.addCleanup(options.set, key, options.get(key))
            options.set(key, value)
        with mock.patch.object(options, 'read_error', 'bad file'), \
                mock.patch.object(options, 'reset') as reset, \
                mock.patch.object(module.SettingsReadErrorDialog, 'ShowModal',
                                  return_value=wx.ID_CANCEL) as show, \
                mock.patch.object(frame, '_start_worker') as start:
            with module.SettingsReadErrorDialog(frame) as dlg:
                self.assertEqual(wx.ID_CANCEL, dlg.GetEscapeId())
                self.assertEqual(wx.ID_CANCEL, dlg.GetDefaultItem().GetId())
            self.assertFalse(frame._confirm_delete(True))
            frame.shred_paths([self.tempdir])
            self.assertEqual(2, show.call_count)
            self.assertEqual('bad file', options.read_error)
            self.assertNotIn('_gui', module.backends)
            start.assert_not_called()
            reset.assert_not_called()

    def test_settings_read_error_clean_for_now(self):
        """Session consent still requires the normal confirmation."""
        frame = self.frame
        module = self.MainFrameModule
        self.addCleanup(options.set, 'delete_confirmation',
                        options.get('delete_confirmation'))
        options.set('delete_confirmation', True)
        with mock.patch.object(options, 'read_error', 'bad file'), \
                mock.patch.object(module.SettingsReadErrorDialog, 'ShowModal',
                                  return_value=wx.ID_OK) as show, \
                mock.patch.object(module, 'delete_confirmation_dialog',
                                  return_value=False) as confirm:
            self.assertFalse(frame._confirm_delete(False))
            self.assertIsNone(options.read_error)
            self.assertFalse(frame._confirm_delete(True))
            show.assert_called_once()
            self.assertEqual(2, confirm.call_count)

    def test_settings_read_error_reset(self):
        """Reset reports the backup or failure and never starts a clean."""
        frame = self.frame
        module = self.MainFrameModule

        def reset():
            options.read_error = None
            return 'bleachbit.ini.bad'

        with mock.patch.object(options, 'read_error', 'bad file'), \
                mock.patch.object(module.SettingsReadErrorDialog, 'ShowModal',
                                  return_value=wx.ID_RESET), \
                mock.patch.object(options, 'reset') as do_reset, \
                mock.patch.object(frame, '_reload_cleaners') as reload_tree, \
                mock.patch.object(frame, '_start_worker') as start:
            do_reset.side_effect = OSError('rename failed')
            self.assertFalse(frame._confirm_delete(True))
            self.assertIn('rename failed', frame.infobar.get_message())
            self.assertEqual('bad file', options.read_error)
            do_reset.side_effect = None
            self.assertFalse(frame._confirm_delete(True))
            self.assertIn('bad file', frame.infobar.get_message())
            reload_tree.assert_not_called()
            do_reset.side_effect = reset
            frame.shred_paths([self.tempdir])
            self.assertIn('bleachbit.ini.bad', frame.infobar.get_message())
            reload_tree.assert_called_once()
            start.assert_not_called()

    def test_unreadable_settings_block_cleaning(self):
        """Refusing to clean leaves the action buttons usable."""
        frame = self.frame
        buttons = (frame.btn_preview, frame.btn_clean, frame.btn_abort)
        enabled = [btn.IsEnabled() for btn in buttons]
        with mock.patch.object(options, 'read_error', 'test read error'), \
                mock.patch.object(wx, 'MessageBox') as show_error:
            frame._start_worker(True, {'_gui': ['files']})
        show_error.assert_not_called()
        self.assertIn('test read error', frame.infobar.get_message())
        self.assertIsNone(frame._worker_thread)
        self.assertEqual(enabled, [btn.IsEnabled() for btn in buttons])

    def test_close_during_a_run(self):
        """Preview closes quietly. A clean can finish during the question."""
        frame = self.frame
        thread = mock.Mock()
        event = mock.Mock()

        def finish():
            frame._worker_thread = None
            return wx.ID_YES

        with mock.patch.object(frame, '_worker_thread', thread), \
                mock.patch.object(frame, '_current_really_delete', True), \
                mock.patch.object(frame, '_log_handler', None), \
                mock.patch.object(frame, '_save_geometry'), \
                mock.patch.object(wx.MessageDialog, 'ShowModal',
                                  return_value=wx.ID_NO) as ask:
            frame._on_close(event)
            event.Veto.assert_called_once()
            thread.shutdown.assert_not_called()
            ask.side_effect = finish
            frame._on_close(event)
            event.Skip.assert_called_once()
            thread.shutdown.assert_not_called()
            frame._worker_thread = thread
            frame._current_really_delete = False
            frame._on_close(event)
            self.assertEqual(2, ask.call_count)
            thread.shutdown.assert_called_once()

    def test_shutdown_drops_worker_callbacks(self):
        """An already queued completion should not touch a closed frame."""
        target = mock.Mock()
        thread = self.WorkerThreadModule.WorkerThread(
            target, False, {'system': ['tmp']})
        thread.worker.ui.worker_done(thread.worker, False)
        thread.shutdown()
        thread.log_message('late error', 'error')
        self.app.ProcessPendingEvents()
        self.assertEqual([], target.mock_calls)
        self.assertEqual([], thread.ui_errors)

    def test_close_drops_startup_callbacks(self):
        """Quit can arrive between loading cleaners and a deferred shred."""
        module = self.MainFrameModule
        path = self.write_file('startup', b'test')
        for loaded in (False, True):
            frame = module.MainFrame(shred_paths=[path])
            with self.subTest(loaded=loaded), \
                    mock.patch.object(module, 'LoaderThread') as loader, \
                    mock.patch.object(frame, '_save_geometry'), \
                    mock.patch.object(frame, '_populate_tree') as populate, \
                    mock.patch.object(frame, '_start_worker') as start, \
                    mock.patch.dict(module.backends):
                self.app.ProcessPendingEvents()
                loader.return_value.start.assert_called_once()
                if loaded:
                    frame._on_loader_done([])
                    populate.reset_mock()
                else:
                    wx.CallAfter(frame._on_loader_done, [])
                wx.CallAfter(frame.append_text, 'late message')
                self.assertTrue(frame.Close())
                self.app.ProcessPendingEvents()
                start.assert_not_called()
                populate.assert_not_called()
                self.assertNotIn(('late message', None), frame._log_entries)

    def test_selection_is_locked_during_work(self):
        """Changing a checkbox cannot stop a running job. Abort can."""
        frame = self.frame
        module = self.MainFrameModule
        self._register_fake_cleaner()
        with mock.patch.object(module, 'WorkerThread') as worker, \
                mock.patch.object(frame, '_set_all_checked') as change, \
                mock.patch.object(frame.tree, 'PopupMenu') as popup:
            for delete in (False, True):
                frame.SetStatusText('previous run')
                frame._start_worker(delete, {BROWSER1_ID: ['cookies']})
                try:
                    self.assertEqual('', frame.GetStatusBar().GetStatusText())
                    self.assertFalse(frame.tree.IsEnabled())
                    self.assertFalse(frame.tree_search.IsEnabled())
                    self.assertTrue(frame.btn_abort.IsEnabled())
                    self.assertIn('Fauxfox - Cookies',
                                  frame.overview.readable_text())
                    frame._on_quick_select(None)
                    frame._on_deselect_all(None)
                    frame._show_tree_context_menu(None)
                    popup.assert_not_called()
                    change.assert_not_called()
                    frame._on_abort(None)
                    frame._on_abort(None)
                    worker.return_value.abort.assert_called_once()
                    self.assertFalse(frame.btn_abort.IsEnabled())
                    self.assertIn(module._('Aborting\u2026'),
                                  frame.overview.readable_text())
                    worker.reset_mock()
                finally:
                    frame._finish_worker()
                self.assertTrue(frame.tree.IsEnabled())
                self.assertTrue(frame.tree_search.IsEnabled())

    def test_worker_abort_delivers_completion(self):
        """Let the generator send worker_done even after an abort."""
        target = mock.Mock()
        thread = self.WorkerThreadModule.WorkerThread(
            target, False, {'system': ['tmp']})

        def run():
            thread.abort()
            yield True
            thread.worker.ui.worker_done(thread.worker, False)

        with mock.patch.object(thread.worker, 'run', run):
            thread.run()
        self.app.ProcessPendingEvents()
        self.assertTrue(thread.worker.is_aborted)
        target.worker_done.assert_called_once_with(thread.worker, False)

    def test_worker_failure_restores_controls(self):
        """An exception during a preview must not leave the frame busy."""
        frame = self.frame
        with mock.patch.object(frame, '_loader_thread', None), \
                mock.patch('bleachbit.Worker.Worker.run',
                           side_effect=RuntimeError('test failure')), \
                self.assertLogs(self.WorkerThreadModule.logger, 'ERROR'):
            frame._start_worker(False, {'system': ['tmp']})
            frame._worker_thread.join(timeout=5)
            self.app.ProcessPendingEvents()
        self.assertIsNone(frame._worker_thread)
        self.assertEqual('test failure', frame.status.GetLabel())
        self.assertEqual(bool(frame._selection), frame.btn_preview.IsEnabled())
        self.assertEqual(bool(frame._selection), frame.btn_clean.IsEnabled())
        self.assertFalse(frame.btn_abort.IsEnabled())

    def _show_updates_page(self):
        """Show the Updates page during this test.

        ``tests/TestGUI.py`` turns off update notifications when it is
        imported, which hides the page if pytest imports it first.
        """
        patcher = mock.patch.multiple(
            self.PreferencesModule, online_update_notification_enabled=True,
            IS_MAC=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_preferences_updates_page_follows_build_setting(self):
        """The Updates page exists only when update notifications are on."""
        prefs = self.PreferencesModule
        with mock.patch.object(prefs, 'online_update_notification_enabled',
                               False):
            dialog = prefs.PreferencesDialog(self.frame)
        try:
            self.assertNotIn('updates', dialog._page_ids)
            self.assertNotIn('check_online_updates', dialog._checkboxes)
        finally:
            dialog.Destroy()

    def test_mac_preferences_omit_unavailable_settings(self):
        """The Mac build has no KDE integration, locale cleaner or GTK UI."""
        prefs = self.PreferencesModule
        with mock.patch.multiple(prefs, IS_POSIX=True, IS_MAC=True,
                                 online_update_notification_enabled=True), \
                prefs.PreferencesDialog(self.frame) as dialog:
            self.assertNotIn('updates', dialog._page_ids)
            self.assertNotIn('kde_shred_menu_option', dialog._checkboxes)
            panel = dialog.get_page('languages')
            self.assertIsNotNone(panel._choice)
            self.assertIsNone(panel._keep_list)

    def test_preferences_dialog_persists_options(self):
        """Test PreferencesDialog commits general and location options."""
        prefs = self.PreferencesModule
        self._show_updates_page()
        saved_whitelist = options.get_whitelist_paths()
        saved_custom = options.get_custom_paths()
        dialog = None
        saved = {}
        try:
            dialog = prefs.PreferencesDialog(self.frame)
            keys = list(dialog._checkboxes)
            saved = {key: options.get(key) for key in keys}
            dialog.Destroy()
            dialog = None
            # The pages and checkboxes of the GTK dialog, minus the
            # GTK rendering options.
            for key in ('shred', 'exit_done', 'delete_confirmation',
                        'auto_hide', 'units_iec', 'remember_geometry',
                        'debug', 'expert_mode', 'check_online_updates',
                        'check_beta'):
                self.assertIn(key, keys)
            self.assertNotIn('win10_theme', keys)
            self.assertNotIn('use_fontconfig_backend', keys)

            for key in keys:
                options.set(key, False)
            options.set_whitelist_paths([])
            options.set_custom_paths([])
            dialog = prefs.PreferencesDialog(self.frame)
            self.assertEqual(
                ['general', 'updates', 'languages', 'cookies', 'keep-list',
                 'custom', 'drives'], dialog._page_ids)
            for key, checkbox in dialog._checkboxes.items():
                if key != 'debug':
                    self.assertFalse(checkbox.GetValue(), key)
                checkbox.SetValue(True)
            with mock.patch(
                    'bleachbit.DesktopMenuOptions.install_kde_service_menu_file'):
                changed = dialog.commit()
            for key in keys:
                if key != 'debug':
                    self.assertTrue(options.get(key), key)
            self.assertTrue(options.config.getboolean('bleachbit', 'debug'))
            self.assertIn('auto_hide', changed)
            # Hiding irrelevant cleaners needs the tree to be reloaded.
            self.assertTrue(dialog.refresh_operations)

            keep_panel = dialog.get_page('keep-list')
            custom_panel = dialog.get_page('custom')
            keep_path = os.path.join(self.tempdir, 'bleachbit-wx-keep')
            custom_path = os.path.join(self.tempdir, 'bleachbit-wx-custom')
            keep_panel._add(keep_path, 'file')
            self.assertIn(keep_path,
                          dialog._infobar.get_message())
            with mock.patch.object(prefs.ProtectedPath,
                                   'check_protected_path', return_value=None):
                custom_panel._add(custom_path, 'folder')
            # Check against pending edits, before either list is saved.
            custom_panel._add(keep_path, 'file')
            self.assertEqual(1, len(custom_panel._pathnames))
            self.assertEqual([], options.get_whitelist_paths())
            self.assertEqual([], options.get_custom_paths())
            dialog.commit()
            self.assertEqual(
                [('file', keep_path)],
                options.get_whitelist_paths())
            self.assertEqual(
                [('folder', custom_path)],
                options.get_custom_paths())
            keep_panel._list.Select(0)
            keep_panel._on_remove(None)
            self.assertEqual([('file', keep_path)],
                             options.get_whitelist_paths())
            dialog.commit()
            self.assertEqual([], options.get_whitelist_paths())
        finally:
            if dialog is not None:
                dialog.Destroy()
            for key, value in saved.items():
                options.set(key, value)
            from bleachbit.Log import set_root_log_level
            set_root_log_level(options.get('debug'))
            options.set_whitelist_paths(saved_whitelist)
            options.set_custom_paths(saved_custom)

    def test_preferences_dialog_selects_interface_language(self):
        """Test the Languages page saves the interface language."""
        prefs = self.PreferencesModule
        langs = {'en_US': 'English', 'es': 'Español', 'zh_TW': '中文'}
        for key in ('auto_detect_lang', 'forced_language'):
            self.addCleanup(options.set, key, options.get(key))

        dialog = None
        try:
            options.set('auto_detect_lang', True)
            options.set('forced_language', '', section='bleachbit')
            with mock.patch.object(
                    prefs, 'get_supported_language_code_name_dict',
                    return_value=langs), \
                    mock.patch.object(prefs, 'get_active_language_code', return_value='en_US'), \
                    mock.patch.object(prefs, 'get_system_language_code', return_value='en_US'), \
                    mock.patch.object(prefs, 'setup_translation') as setup:
                dialog = prefs.PreferencesDialog(self.frame)
                panel = dialog.get_page('languages')
                self.assertIsInstance(panel, prefs._LanguagesPanel)
                self.assertFalse(dialog.language_changed)
                self.assertTrue(panel._cb_auto.GetValue())
                self.assertFalse(panel._choice.IsEnabled())
                self.assertEqual(
                    ['English (en_US)', 'Español (es)', '中文 (zh_TW)'],
                    panel._choice.GetItems())
                self.assertEqual(0, panel._choice.GetSelection())

                # Turning auto-detect off enables the dropdown.
                panel._cb_auto.SetValue(False)
                panel._on_auto_detect(None)
                self.assertTrue(options.get('auto_detect_lang'))
                self.assertTrue(panel._choice.IsEnabled())
                self.assertFalse(dialog.language_changed)

                # Choosing a language only forces it on OK.
                panel._choice.SetSelection(1)
                panel._on_language(None)
                setup.assert_not_called()
                self.assertEqual('', options.get('forced_language'))
                dialog.commit()
                self.assertTrue(dialog.language_changed)
                self.assertTrue(dialog.refresh_operations)
                self.assertFalse(options.get('auto_detect_lang'))
                self.assertEqual('es', options.get('forced_language'))

                # Turning auto-detect back on clears the forced language
                # and shows the system language again.
                panel._cb_auto.SetValue(True)
                panel._on_auto_detect(None)
                self.assertEqual('es', options.get('forced_language'))
                dialog.commit()
                self.assertTrue(options.get('auto_detect_lang'))
                self.assertEqual('', options.get('forced_language'))
                self.assertFalse(panel._choice.IsEnabled())
                self.assertEqual(0, panel._choice.GetSelection())

                # Turning it off again keeps the system language, so the
                # dropdown must not show the old forced language.
                panel._cb_auto.SetValue(False)
                panel._on_auto_detect(None)
                self.assertEqual(0, panel._choice.GetSelection())
                dialog.commit()
                self.assertEqual('en_US', options.get('forced_language'))
                self.assertEqual(3, setup.call_count)
        finally:
            if dialog is not None:
                dialog.Destroy()

    def test_cleaners_do_not_run_while_loading(self):
        """Cleaners cannot run while they are registered again."""
        frame = self.frame
        module = self.MainFrameModule
        self._register_fake_cleaner()
        model = frame._tree_model
        saved_loader = frame._loader_thread
        saved_buttons = [(btn, btn.IsEnabled()) for btn in (
            frame.btn_preview, frame.btn_clean, frame.btn_abort)]
        option = self.MainFrameModule._OptionNode(
            BROWSER1_ID, 'cache', 'Cache')
        items = []

        def popup_menu(menu, *_args):
            items.extend(mi.IsEnabled() for mi in menu.GetMenuItems())
            return True

        try:
            frame._loader_thread = object()
            with mock.patch.object(
                    self.MainFrameModule, 'WorkerThread') as worker:
                frame._start_worker(False, {BROWSER1_ID: ['cache']})
                worker.assert_not_called()
                # Even a shred, which brings its own cleaner, must wait
                # because registration clears the shared backend registry.
                frame._start_worker(True, {'_gui': ['files']})
                worker.assert_not_called()
            with mock.patch.object(frame, '_rows', [object()]), mock.patch.object(
                    frame.tree, 'PopupMenu', side_effect=popup_menu):
                frame._show_tree_context_menu(
                    frame._tree_model.ObjectToItem(option))
            # Options cannot be checked, even one without a warning,
            # because ``backends`` may lack the cleaner's warnings.
            cookies = module._OptionNode(BROWSER1_ID, 'cookies', 'Cookies')
            self.assertFalse(frame._allow_enable(BROWSER1_ID, 'cookies'))
            self.assertEqual(module._('Loading native cleaners\u2026'),
                             frame.infobar.get_message())
            self.assertFalse(
                model.SetValue(True, model.ObjectToItem(cookies), 0))
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cookies'))
            # Unchecking still works.
            options.set_tree(BROWSER1_ID, 'cookies', True)
            self.assertTrue(
                model.SetValue(False, model.ObjectToItem(cookies), 0))
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cookies'))
        finally:
            frame._loader_thread = saved_loader
            frame._worker_thread = None
            for btn, enabled in saved_buttons:
                btn.Enable(enabled)
        # The previous results remain searchable during a reload.
        self.assertEqual([False, False, True], items[:3])
        # After loading, the option can be checked again.
        self.assertTrue(frame._allow_enable(BROWSER1_ID, 'cookies'))

    def test_shred_chooser_asks_once(self):
        """Both choosers submit only an explicit OK, never Cancel."""
        frame = self.frame
        for chooser, handler, multiple in (
                ('DirDialog', frame._on_shred_folders, wx.DD_MULTIPLE),
                ('FileDialog', frame._on_shred_files, wx.FD_MULTIPLE)):
            with self.subTest(chooser=chooser), \
                    mock.patch.object(wx, chooser) as dialog, \
                    mock.patch.object(frame, 'shred_paths') as shred:
                dlg = dialog.return_value.__enter__.return_value
                dlg.ShowModal.side_effect = [wx.ID_CANCEL, wx.ID_OK]
                dlg.GetPaths.return_value = ['first', 'second']
                with mock.patch.object(frame, '_worker_thread', object()):
                    handler(None)
                dialog.assert_not_called()
                handler(None)
                shred.assert_not_called()
                dlg.GetPaths.assert_not_called()
                handler(None)
                self.assertEqual(2, dialog.call_count)
                self.assertTrue(dialog.call_args.kwargs['style'] & multiple)
                shred.assert_called_once_with(['first', 'second'])

    def test_shred_preview(self):
        """Review folder contents even when Results are filtered out."""
        frame = self.frame
        module = self.MainFrameModule
        folder = self.mkdir('shred-preview')
        path = self.write_file(os.path.join(folder, 'example.txt'), b'test')
        self.addCleanup(options.set, 'delete_confirmation',
                        options.get('delete_confirmation'))
        self.addCleanup(options.set, 'expert_mode', options.get('expert_mode'))
        options.set('expert_mode', True)
        options.set('delete_confirmation', True)

        def review(dlg):
            dlg.confirm.SetValue(False)
            shown.append((dlg.GetEscapeId(), dlg.GetDefaultItem().GetId(),
                          {os.path.join(dlg.paths.GetItemText(i, 1),
                                        dlg.paths.GetItemText(i))
                           for i in range(dlg.paths.GetItemCount())}))
            return answer

        for answer in (wx.ID_CANCEL, wx.ID_OK):
            shown = []
            with self.subTest(answer=answer), \
                    mock.patch.object(module._ShredDialog, 'ShowModal', review), \
                    mock.patch.object(frame, '_auto_exit', True), \
                    mock.patch.object(frame, 'Close') as close:
                frame._errors_only = True
                try:
                    frame.shred_paths([folder])
                    thread = frame._worker_thread
                    self.assertFalse(thread.worker.really_delete)
                    thread.join(timeout=5)
                    with mock.patch.object(frame, '_start_worker') as start:
                        self.app.ProcessPendingEvents()
                        self.app.ProcessPendingEvents()
                    self.assertEqual([], thread.ui_errors)
                    self.assertEqual(
                        [(wx.ID_CANCEL, wx.ID_CANCEL, {path, folder})], shown)
                    if answer == wx.ID_CANCEL:
                        start.assert_not_called()
                        self.assertTrue(options.get('delete_confirmation'))
                        self.assertIn(module._('Shredding cancelled.'),
                                      frame.overview.readable_text())
                        close.assert_called_once()
                        self.assertNotIn('_gui', module.backends)
                    else:
                        self.assertFalse(options.get('delete_confirmation'))
                        start.assert_called_once_with(
                            True, {'_gui': ['files']})
                        close.assert_not_called()
                        self.assertIn('_gui', module.backends)
                    self.assertTrue(os.path.isfile(path))
                    self.assertEqual(0, frame.results.GetItemCount())
                finally:
                    frame._errors_only = False
                    frame._refresh_results()
                    frame._finish_worker()

    def test_shred_dialog_shows_full_path(self):
        """A long path can be read without changing the scope of deletion."""
        from bleachbit.GUIwx.Results import Results
        data = Results()
        for ending in ('first', 'last'):
            path = os.path.join(self.tempdir, 'a' * 140, ending)
            data.append('_gui.files', 'Delete', 4, path)
        with self.MainFrameModule._ShredDialog(self.frame, data.rows, 2) as dlg:
            self.assertEqual(data.rows[0].path, dlg.selected_path.GetValue())
            self.assertFalse(dlg.selected_path.IsEditable())
            dlg.paths.Select(1)
            self.app.ProcessPendingEvents()
            self.assertEqual(data.rows[1].path, dlg.selected_path.GetValue())
            self.assertEqual(2, dlg.paths.GetItemCount())
            self.assertEqual(wx.ID_CANCEL, dlg.GetDefaultItem().GetId())

    def test_shred_incomplete_preview(self):
        """Never ask to delete after abort, error, or an empty preview."""
        frame = self.frame
        module = self.MainFrameModule
        with mock.patch.object(module, '_ShredDialog') as dialog, \
                mock.patch.object(frame, '_start_worker') as start, \
                mock.patch.object(frame, '_rows', [{'path': 'example'}]):
            for aborted, errors, count in ((True, 0, 1), (False, 1, 1),
                                           (False, 0, 0)):
                module.backends['_gui'] = object()
                frame._review_shred(mock.Mock(
                    is_aborted=aborted, total_errors=errors, total_deleted=count))
                self.assertNotIn('_gui', module.backends)
            dialog.assert_not_called()
            start.assert_not_called()

    def test_shred_paths_waits_for_loader(self):
        """A user-initiated shred cannot start during registration."""
        from bleachbit.Cleaner import backends
        frame = self.frame
        module = self.MainFrameModule
        saved_loader = frame._loader_thread
        saved_gui = backends.get('_gui')
        try:
            frame._loader_thread = object()
            with mock.patch.object(frame, '_start_worker') as start, \
                    mock.patch.object(frame, '_confirm_delete') as confirm, \
                    mock.patch.object(frame, 'show_infobar') as notice:
                frame.shred_paths([self.tempdir])
            start.assert_not_called()
            confirm.assert_not_called()
            notice.assert_called_once_with(
                module._('Loading native cleaners\u2026'), module.wx.ICON_INFORMATION)
            if saved_gui is None:
                self.assertNotIn('_gui', backends)
            else:
                self.assertIs(backends.get('_gui'), saved_gui)
        finally:
            frame._loader_thread = saved_loader
            if saved_gui is None:
                backends.pop('_gui', None)
            else:
                backends['_gui'] = saved_gui

    def test_wipe_scan_only_on_normal_startup(self):
        """Skip reloads, automatic exits, and command-line shreds."""
        frame = self.frame
        with mock.patch.object(frame, '_populate_tree'), \
                mock.patch.object(frame, '_start_pending_shred'), \
                mock.patch.object(frame, '_log_expert_mode_notices'), \
                mock.patch.object(frame, '_hidden_cleaners', set()), \
                mock.patch.object(frame, '_check_orphaned_wipe_files') as scan:
            for auto_exit, paths in ((True, None), (False, ['path']), (False, None)):
                scan.reset_mock()
                with mock.patch.object(frame, '_auto_exit', auto_exit), \
                        mock.patch.object(frame, '_pending_shred_paths', paths), \
                        mock.patch.object(frame, '_startup_notices_done', False):
                    frame._on_loader_done()
                    frame._on_loader_done()
                    if auto_exit or paths:
                        scan.assert_not_called()
                    else:
                        scan.assert_called_once()

    def test_wipe_scan_offers_preview(self):
        """Scan a test drive and dispatch matching paths on the UI thread."""
        frame = self.frame
        folder = self.mkdir('interrupted-wipe')
        path = self.write_file(os.path.join(folder, 'empty_' + 'a' * 105),
                               b'\0' * 4096)
        with mock.patch.object(options, 'get_list', return_value=[folder]), \
                mock.patch.object(frame, '_prompt_orphaned_wipe_files') as prompt:
            thread = frame._check_orphaned_wipe_files()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            prompt.assert_not_called()
            self.app.ProcessPendingEvents()
            prompt.assert_called_once_with([path])
        self.assertTrue(os.path.isfile(path))

    def test_wipe_prompt_requires_consent(self):
        """Accepting a preview never skips the second confirmation."""
        frame = self.frame
        module = self.MainFrameModule
        paths = [self.write_file('wipe-preview', b'test')]
        for key, value in (('expert_mode', True), ('delete_confirmation', False)):
            self.addCleanup(options.set, key, options.get(key))
            options.set(key, value)
        self.addCleanup(module.backends.pop, '_gui', None)

        def click(button):
            event = wx.CommandEvent(wx.EVT_BUTTON.typeId, button.GetId())
            event.SetEventObject(button)
            button.GetEventHandler().ProcessEvent(event)

        offer = frame.overview.preview_wipe
        with mock.patch.object(wx.MessageDialog, 'ShowModal') as show, \
                mock.patch.object(frame, '_start_worker') as start:
            for attr in ('_loader_thread', '_worker_thread'):
                with mock.patch.object(frame, attr, object()):
                    frame._prompt_orphaned_wipe_files(paths)
            with mock.patch.object(frame, '_log_handler', None):
                frame._prompt_orphaned_wipe_files(paths)
            self.assertFalse(offer.IsShown())
            frame._prompt_orphaned_wipe_files(paths)
            show.assert_not_called()
            self.assertTrue(offer.IsShown())
            self.assertIn(module._('An interrupted disk wipe left temporary files behind.'),
                          frame.overview.readable_text())
            click(frame.overview.dismiss_wipe)
            self.assertFalse(offer.IsShown())
            start.assert_not_called()
            frame._prompt_orphaned_wipe_files(paths)
            with mock.patch.object(frame, '_worker_thread', object()):
                frame._refresh_overview()
                self.assertFalse(offer.IsShown())
                frame._answer_wipe_offer(True)
                start.assert_not_called()
            frame._refresh_overview()
            self.assertTrue(offer.IsShown())
            click(offer)
            self.assertFalse(offer.IsShown())
            show.assert_not_called()
            start.assert_called_once_with(
                really_delete=False, operations={'_gui': ['files']})
            with module._ShredDialog(frame, [], 0) as dlg:
                self.assertIsNone(dlg.confirm)

    def test_startup_shred_runs_after_loader(self):
        """A command-line shred is deferred until registration finishes."""
        frame = self.frame
        module = self.MainFrameModule
        paths = [os.path.join(self.tempdir, 'shred-me')]
        saved_pending = frame._pending_shred_paths
        saved_hidden = getattr(frame, '_hidden_cleaners', set())
        frame._pending_shred_paths = paths
        try:
            with mock.patch.object(frame, '_populate_tree'), \
                    mock.patch.object(frame, 'shred_paths') as shred, \
                    mock.patch.object(module.wx, 'CallAfter') as call_after:
                frame._on_loader_done(hidden=[])
            self.assertIsNone(frame._pending_shred_paths)
            call_after.assert_any_call(shred, paths)
        finally:
            frame._pending_shred_paths = saved_pending
            frame._hidden_cleaners = saved_hidden

    def test_startup_shred_runs_after_loader_error(self):
        """A loader failure does not drop a command-line shred."""
        frame = self.frame
        module = self.MainFrameModule
        paths = [os.path.join(self.tempdir, 'shred-me')]
        saved_pending = frame._pending_shred_paths
        saved_status = frame._cleaner_load_status
        frame._pending_shred_paths = paths
        try:
            with mock.patch.object(frame, 'shred_paths') as shred, \
                    mock.patch.object(module.wx, 'CallAfter') as call_after, \
                    mock.patch.object(module.wx, 'MessageBox') as show:
                frame._on_loader_error(RuntimeError('load failed'))
            show.assert_not_called()
            self.assertEqual(frame._cleaner_load_status,
                             frame.infobar.get_message())
            self.assertIsNone(frame._pending_shred_paths)
            call_after.assert_any_call(shred, paths)
        finally:
            frame._pending_shred_paths = saved_pending
            frame._cleaner_load_status = saved_status

    def test_worker_summary_uses_worker_totals(self):
        """Filters and pending batches must not change completion totals."""
        frame = self.frame
        translate = self.MainFrameModule._
        worker = mock.Mock(is_aborted=False, operations={}, total_deleted=17,
                           total_special=3, total_errors=2, total_bytes=100)
        with mock.patch.object(frame, 'Close'), \
                mock.patch.object(frame.results, 'GetItemCount', return_value=0):
            for delete, label in ((False, translate("Items marked for deletion: %d")),
                                  (True, translate("Items deleted: %d"))):
                frame.worker_done(worker, delete)
                summary = frame.status.GetLabel()
                self.assertIn(label % 17, summary)
                self.assertIn(translate("Special operations: %d") % 3, summary)
                self.assertIn(translate("Errors: %d") % 2, summary)
                self.assertIn(
                    translate('Special operations can remove data inside '
                              'files without freeing disk space.'),
                    frame._outcome['summary'])

    def test_incomplete_preview_remains_identifiable(self):
        """Keep partial results distinct in Files and in the final decision."""
        frame = self.frame
        module = self.MainFrameModule
        scope = {'system': ['tmp']}
        with mock.patch.object(frame, '_run_scope', scope), \
                mock.patch.object(frame, '_current_really_delete', False), \
                mock.patch.object(frame, '_stale', ''), \
                mock.patch.object(frame, '_partial', False), \
                mock.patch.object(frame, '_outcome', None), \
                mock.patch.object(frame, '_collect_operations', return_value=scope), \
                mock.patch.object(frame, '_delete_confirmation_required', return_value=True), \
                mock.patch.object(module, 'delete_confirmation_dialog',
                                  return_value=False) as ask, \
                mock.patch.object(frame, '_start_worker') as start:
            for aborted, errors in ((True, 0), (False, 1)):
                worker = mock.Mock(is_aborted=aborted, operations=scope,
                                   total_deleted=7, total_special=0,
                                   total_errors=errors, total_bytes=42)
                frame.worker_done(worker, False)
                self.assertIn(module._('Partial results.'),
                              frame.file_count.GetLabelText())
                frame._on_clean(None)
                self.assertFalse(ask.call_args.args[1])
                self.assertIn(module._('The preview was incomplete. Cleaning may affect '
                                       'files that were not shown.'),
                              ask.call_args.kwargs['scope'])
                start.assert_not_called()

    def test_worker_done_removes_gui_cleaner(self):
        """The transient shred cleaner does not leak after deleting."""
        from bleachbit.Cleaner import backends
        frame = self.frame
        saved_gui = backends.get('_gui')
        saved_exit_done = options.get('exit_done')
        backends['_gui'] = object()
        options.set('exit_done', False)
        try:
            worker = mock.Mock(is_aborted=False, total_deleted=1,
                               total_special=0, total_errors=0, total_bytes=0)
            frame.worker_done(worker, True)
            self.assertNotIn('_gui', backends)
        finally:
            options.set('exit_done', saved_exit_done)
            if saved_gui is None:
                backends.pop('_gui', None)
            else:
                backends['_gui'] = saved_gui

    def test_quick_select_excludes_chat_logs(self):
        """Translated labels are not a safe way to choose what to delete."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        cleaner = Cleaner(BROWSER1_ID, 'Example')
        # Pidgin uses 'logs' for chat logs, and Skype uses 'chat_logs'.
        for oid, label in (('logs', 'Chat logs'), ('chat_logs', 'Chat logs'),
                           ('passwords', 'Saved logins'), ('cookies', 'Cookies'),
                           ('cache', 'Zwischenspeicher'), ('tmp', 'Temporary files'),
                           ('vacuum', 'Vacuum')):
            cleaner.add_option(oid, label, 'Example')
            self.addCleanup(options.set_tree, BROWSER1_ID, oid,
                            options.get_tree(BROWSER1_ID, oid))
        cleaner.warnings['tmp'] = 'Needs confirmation'
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame.tree_search.SetValue, '')
        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}, clear=True):
            frame._populate_tree()
            frame._on_quick_select(None)
            self.assertEqual({BROWSER1_ID: ['cache', 'vacuum']},
                             frame._collect_operations())
            self.assertFalse(frame._pending_warnings)

    def test_quick_select_respects_search(self):
        """Leave hidden applications and hidden options untouched."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        browsers = {BROWSER1_ID: Cleaner(BROWSER1_ID, 'Fauxfox'),
                    BROWSER2_ID: Cleaner(BROWSER2_ID, 'Pseudromium')}
        for cid, browser in browsers.items():
            for oid in ('cache', 'cookies', 'vacuum'):
                browser.add_option(oid, oid.title(), 'Example')
                self.addCleanup(options.set_tree, cid, oid,
                                options.get_tree(cid, oid))
                options.set_tree(cid, oid, False)
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame.tree_search.SetValue, '')
        with mock.patch.dict(backends, browsers, clear=True):
            frame._populate_tree()
            frame.tree_search.SetValue('Fauxfox')
            frame._on_quick_select(None)
            self.assertEqual('Fauxfox', frame.tree_search.GetValue())
            self.assertEqual(
                {BROWSER1_ID: ['cache', 'vacuum']}, frame._selection)
            frame._on_deselect_all(None)
            frame._tree_model.set_option_checked(BROWSER1_ID, 'cookies', True)
            frame.tree_search.SetValue('Cache')
            frame._on_quick_select(None)
            self.assertEqual({BROWSER1_ID: ['cache', 'cookies'],
                              BROWSER2_ID: ['cache']}, frame._selection)
            frame._on_deselect_all(None)
            self.assertEqual({}, frame._selection)

    def test_filtered_tree_notifies_only_visible_rows(self):
        """wxMSW rejects updates to items missing from the search results."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        model = frame._tree_model
        browser = Cleaner(BROWSER1_ID, 'Fauxfox')
        browser.add_option('cache', 'Cache', 'Temporary files')
        browser.add_option('cookies', 'Cookies', 'Website data')
        other = Cleaner(BROWSER2_ID, 'Pseudromium')
        other.add_option('logs', 'Logs', 'Diagnostic files')
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame.tree_search.SetValue, '')
        browsers = {BROWSER1_ID: browser, BROWSER2_ID: other}
        with mock.patch.dict(backends, browsers, clear=True):
            frame._populate_tree()
            frame.tree_search.SetValue('Cache')
            parent = model.ObjectToItem(model.cleaner_node(BROWSER1_ID))
            cache = model.ObjectToItem(model.option_node(BROWSER1_ID, 'cache'))
            cookies = model.option_node(BROWSER1_ID, 'cookies')
            hidden = model.cleaner_node(BROWSER2_ID)
            with mock.patch.object(model, 'ValueChanged') as value, \
                    mock.patch.object(model, 'ItemChanged') as item:
                model.set_option_checked(BROWSER1_ID, 'cookies', True)
                model.set_option_checked(BROWSER2_ID, 'logs', True)
                model.set_display(BROWSER1_ID, 'cookies', 'Cookies   1 KB')
                model.set_display(BROWSER2_ID, -1, 'Pseudromium   2 KB')
                self.assertEqual('Cookies   1 KB', cookies.display)
                self.assertEqual('Pseudromium   2 KB', hidden.display)
                self.assertEqual(
                    {BROWSER1_ID: ['cookies'], BROWSER2_ID: ['logs']},
                    frame._selection)
                frame._uncheck_option(BROWSER2_ID, 'logs')
                frame._on_quick_select(None)
                frame._on_deselect_all(None)
                self.assertEqual({}, frame._selection)
                self.assertEqual(
                    [mock.call(cache, 0)] * 2, value.call_args_list)
                self.assertEqual(
                    [mock.call(parent)] * 2, item.call_args_list)
            frame.tree_search.SetValue('')
            self.assertEqual(cookies.label, cookies.display)
            self.assertEqual(hidden.name, hidden.display)

    def test_filtered_group_menu_preserves_hidden_checks(self):
        """The menu cannot silently include other options, even on uncheck."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        browser = Cleaner(BROWSER1_ID, 'Fauxfox')
        browser.add_option('cache', 'Cache', 'Temporary files')
        browser.add_option('cookies', 'Cookies', 'Website data')
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame.tree_search.SetValue, '')
        with mock.patch.dict(backends, {BROWSER1_ID: browser}, clear=True):
            frame._populate_tree()
            frame.tree_search.SetValue('Cache')
            frame._set_cleaner_children(BROWSER1_ID, True)
            self.assertEqual({BROWSER1_ID: ['cache']}, frame._selection)
            frame._tree_model.set_option_checked(BROWSER1_ID, 'cookies', True)
            frame._set_cleaner_children(BROWSER1_ID, False)
            self.assertEqual({BROWSER1_ID: ['cookies']}, frame._selection)
            frame.tree_search.SetValue('')
            frame._set_cleaner_children(BROWSER1_ID, False)
            self.assertEqual({}, frame._selection)

    def test_search_without_quick_options(self):
        """An empty or cookie-only search must not silently uncheck cookies."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        browser = Cleaner(BROWSER1_ID, 'Fauxfox')
        browser.add_option('cache', 'Cache', 'Temporary files')
        browser.add_option('cookies', 'Cookies', 'Website data')
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame.tree_search.SetValue, '')
        with mock.patch.dict(backends, {BROWSER1_ID: browser}, clear=True):
            frame._populate_tree()
            frame._on_deselect_all(None)
            self.assertFalse(frame.btn_preview.IsEnabled())
            frame.tree_search.SetValue('Cookies')
            self.assertTrue(frame.chk_expand.IsChecked())
            self.assertFalse(frame.btn_quick.IsEnabled())
            frame._tree_model.set_option_checked(BROWSER1_ID, 'cookies', True)
            self.assertTrue(frame.btn_preview.IsEnabled())
            frame._on_quick_select(None)
            self.assertEqual({BROWSER1_ID: ['cookies']}, frame._selection)
            frame.tree_search.SetValue('unknown')
            self.assertTrue(frame.no_matches.IsShown())
            self.assertFalse(frame.chk_expand.IsEnabled())
            self.assertFalse(frame.btn_quick.IsEnabled())
            frame.tree_search.SetValue('')
            self.assertFalse(frame.no_matches.IsShown())
            self.assertFalse(frame.chk_expand.IsChecked())
            self.assertTrue(frame.btn_quick.IsEnabled())
            self.assertEqual({BROWSER1_ID: ['cookies']}, frame._selection)

    def test_quick_select_preserves_selection_during_cleaner_reload(self):
        """Quick select keeps the existing checks while enabling is blocked."""
        frame = self.frame
        module = self.MainFrameModule
        model = module._CleanerTreeModel()
        model.set_data([(
            BROWSER1_ID, 'Fauxfox', [
                ('cache', 'Cache'), ('cookies', 'Cookies')]
        )])
        options.set_tree(BROWSER1_ID, 'cookies', True)
        self.addCleanup(options.set_tree, BROWSER1_ID, 'cookies', False)

        with mock.patch.object(frame, '_tree_model', model), \
                mock.patch.object(frame, '_loader_thread', object()), \
                mock.patch.object(frame, 'show_infobar') as notice, \
                mock.patch.object(frame, 'SetStatusText') as status:
            frame._on_quick_select(None)
            self.assertEqual(
                {BROWSER1_ID: ['cookies']}, frame._collect_operations())
            notice.assert_called_once_with(
                module._('Loading native cleaners\u2026'))
            status.assert_not_called()

    def test_preferences_dependent_options(self):
        """Sub-options follow the option they depend on, as in GTK."""
        prefs = self.PreferencesModule
        self._show_updates_page()
        keys = ('expert_mode', 'delete_confirmation', 'check_online_updates',
                'check_beta')
        saved = {key: options.get(key) for key in keys}
        dialog = None
        try:
            options.set('expert_mode', False)
            options.set('check_online_updates', False)
            dialog = prefs.PreferencesDialog(self.frame)
            boxes = dialog._checkboxes
            self.assertFalse(boxes['delete_confirmation'].IsEnabled())
            self.assertFalse(dialog._btn_reset_warnings.IsEnabled())
            self.assertFalse(boxes['check_beta'].IsEnabled())

            # Turning on expert mode asks first; Cancel keeps it off.
            boxes['expert_mode'].SetValue(True)
            with mock.patch.object(prefs, 'warning_confirm_dialog',
                                   return_value=(False, False)) as confirm:
                dialog._on_checkbox('expert_mode')
            confirm.assert_called_once()
            self.assertFalse(confirm.call_args.kwargs['show_checkbox'])
            self.assertFalse(boxes['expert_mode'].GetValue())
            self.assertFalse(boxes['delete_confirmation'].IsEnabled())

            boxes['expert_mode'].SetValue(True)
            with mock.patch.object(prefs, 'warning_confirm_dialog',
                                   return_value=(True, False)):
                dialog._on_checkbox('expert_mode')
            self.assertTrue(boxes['expert_mode'].GetValue())
            self.assertTrue(dialog.is_expert_mode())
            self.assertTrue(boxes['delete_confirmation'].IsEnabled())
            self.assertTrue(dialog._btn_reset_warnings.IsEnabled())
            # Not saved until OK.
            self.assertFalse(options.get('expert_mode'))

            boxes['check_online_updates'].SetValue(True)
            dialog._on_checkbox('check_online_updates')
            self.assertTrue(boxes['check_beta'].IsEnabled())

            options.remember_warning_preference('cleaner:a:b')
            dialog._on_reset_warnings(None)
            self.assertTrue(options.get_warning_preference('cleaner:a:b'))
            self.assertFalse(dialog.warning_remembered('cleaner:a:b'))
            dialog.commit()
            self.assertFalse(options.get_warning_preference('cleaner:a:b'))
        finally:
            if dialog is not None:
                dialog.Destroy()
            for key, value in saved.items():
                options.set(key, value)

    def test_manage_checked_options_from_overview(self):
        """A checkbox click on macOS can leave the tree focus elsewhere."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        module = self.MainFrameModule
        system = Cleaner('system', 'System')
        system.add_option('custom', 'Custom', 'Configured paths')
        self.addCleanup(frame._populate_tree)
        self.addCleanup(options.set_tree, 'system', 'custom',
                        options.get_tree('system', 'custom'))
        browser = self._register_fake_cleaner()
        cleaners = {'system': system, BROWSER1_ID: browser}
        paths = []
        settings = frame.overview.settings
        with mock.patch.dict(backends, cleaners, clear=True), \
                mock.patch.object(options, 'get_custom_paths', return_value=paths), \
                mock.patch.object(frame, '_delete_confirmation_required', return_value=True), \
                mock.patch.object(module, 'delete_confirmation_dialog', return_value=False) as ask, \
                mock.patch.object(module, 'PreferencesDialog') as prefs, \
                mock.patch.object(frame, '_start_worker') as start:
            prefs.return_value.ShowModal.return_value = wx.ID_CANCEL
            prefs.return_value.refresh_operations = False
            prefs.return_value.preview_changed = False
            frame._populate_tree()
            model = frame._tree_model
            model.set_option_checked('system', 'custom', True)
            self.assertTrue(settings['custom'].IsShown())
            self.assertFalse(settings['cookies'].IsShown())
            self.assertFalse(frame.btn_clean.IsEnabled())
            self.assertIn(frame._custom_summary([]),
                          frame.overview.readable_text())
            frame._on_clean(None)
            ask.assert_not_called()
            paths.extend([('file', os.path.join(self.tempdir, 'file.txt')),
                          ('folder', os.path.join(self.tempdir, 'folder'))])
            frame._selection_changed()
            self.assertTrue(frame.btn_clean.IsEnabled())
            frame._on_clean(None)
            ask.assert_called_once()
            self.assertIn(module._('Cleaning includes folder contents.'),
                          ask.call_args.kwargs['scope'])
            for _kind, path in paths:
                self.assertIn(path, ask.call_args.kwargs['selection'])
            start.assert_not_called()
            model.set_option_checked(BROWSER1_ID, 'cookies', True)
            for key in ('custom', 'cookies'):
                button = settings[key]
                self.assertTrue(button.IsShown())
                event = wx.CommandEvent(wx.EVT_BUTTON.typeId, button.GetId())
                event.SetEventObject(button)
                button.GetEventHandler().ProcessEvent(event)
                prefs.assert_called_with(frame, key, cleaner_load_status=None)
            frame._on_deselect_all(None)
            self.assertFalse(
                any(button.IsShown() for button in settings.values()))

    def test_preference_paths_identify_the_selected_target(self):
        """Read the entire path before removing a keep or custom entry."""
        prefs = self.PreferencesModule
        base = os.path.join(self.tempdir, 'long-folder-' * 10)
        paths = [('file', os.path.join(base, name)) for name in ('a', 'b')]
        with mock.patch.object(options, 'get_whitelist_paths', return_value=paths), \
                mock.patch.object(options, 'get_custom_paths', return_value=paths), \
                prefs.PreferencesDialog(self.frame) as dialog:
            for page in ('keep-list', 'custom'):
                panel = dialog.get_page(page)
                self.assertFalse(panel._remove.IsEnabled())
                self.assertEqual('b', panel._list.GetItemText(1, 1))
                self.assertEqual(base, panel._list.GetItemText(1, 2))
                panel._list.Select(1)
                self.app.ProcessPendingEvents()
                self.assertTrue(panel._remove.IsEnabled())
                self.assertEqual(paths[1][1], panel._full_path.GetValue())
                self.assertFalse(panel._full_path.IsEditable())
                panel._on_remove(None)
                self.assertEqual(paths[:1], panel._pathnames)
                self.assertEqual('', panel._full_path.GetValue())
                self.assertFalse(panel._remove.IsEnabled())

    def test_custom_list_protected_path(self):
        """Protected paths need expert mode and a confirmation."""
        prefs = self.PreferencesModule
        saved_custom = options.get_custom_paths()
        saved_expert = options.get('expert_mode')
        dialog = None
        match = {'case_sensitive': True}
        path = self.mkdtemp(prefix='bleachbit-wx-protected')
        try:
            options.set_custom_paths([])
            options.set('expert_mode', False)
            options.clear_warning_preferences()
            dialog = prefs.PreferencesDialog(self.frame)
            panel = dialog.get_page('custom')
            with mock.patch.object(prefs.ProtectedPath, 'check_protected_path',
                                   return_value=match), \
                    mock.patch.object(prefs.ProtectedPath, 'calculate_impact',
                                      return_value={}), \
                    mock.patch.object(prefs.ProtectedPath, 'get_warning_message',
                                      return_value='careful'):
                panel._add(path, 'folder')
                self.assertEqual([], options.get_custom_paths())
                self.assertEqual(
                    prefs._('This path is protected. To bypass protection, '
                            'enable expert mode.'),
                    dialog._infobar.get_message())

                dialog._checkboxes['expert_mode'].SetValue(True)
                with mock.patch.object(prefs, 'warning_confirm_dialog',
                                       return_value=(False, False)):
                    panel._add(path, 'folder')
                self.assertEqual([], options.get_custom_paths())

                with mock.patch.object(prefs, 'warning_confirm_dialog',
                                       return_value=(True, True)) as confirm:
                    panel._add(path, 'folder')
                self.assertEqual('careful', confirm.call_args.args[2])
                key = 'protected_path:' + prefs.normalize_path(
                    path, case_sensitive=True)
                self.assertEqual([], options.get_custom_paths())
                self.assertFalse(options.get_warning_preference(key))
                self.assertTrue(dialog.warning_remembered(key))
                dialog.commit()
                self.assertEqual([('folder', path)],
                                 options.get_custom_paths())
                self.assertTrue(options.get_warning_preference(key))
        finally:
            if dialog is not None:
                dialog.Destroy()
            options.clear_warning_preferences()
            options.set('expert_mode', saved_expert)
            options.set_custom_paths(saved_custom)

    def test_drives_page_saves_shred_drives(self):
        """Drives are only changed when the dialog is accepted."""
        prefs = self.PreferencesModule
        saved = options.get_list('shred_drives')
        dialog = None
        try:
            options.set_list('shred_drives', ['/tmp/b'])
            dialog = prefs.PreferencesDialog(self.frame, 'drives')
            self.assertEqual(
                dialog._page_ids.index('drives'),
                dialog._notebook.GetSelection())
            panel = dialog.get_page('drives')
            self.assertEqual(['/tmp/b'], panel._list.GetItems())
            self.assertFalse(panel._remove.IsEnabled())
            panel.add_drive('/tmp/a')
            panel.add_drive('/tmp/a')
            self.assertTrue(panel._remove.IsEnabled())
            self.assertEqual(['/tmp/b'], options.get_list('shred_drives'))
            self.assertEqual(['/tmp/b', '/tmp/a'],
                             panel._list.GetItems())
            panel._list.SetSelection(0)
            panel._on_remove(None)
            dialog.commit()
            self.assertEqual(['/tmp/a'], options.get_list('shred_drives'))
            self.assertEqual(['/tmp/a'], panel._list.GetItems())
        finally:
            if dialog is not None:
                dialog.Destroy()
            options.set_list('shred_drives', saved or [])

    def test_cookies_page_waits_for_cleaner_registration(self):
        """A Cookies page opened during registration waits for the registry."""
        from bleachbit.Cleaner import backends
        frame = self.frame
        prefs = self.PreferencesModule
        loading = prefs._('Loading native cleaners\u2026')
        failed = prefs._('Failed to load cleaners.  See log for details.')

        def show_modal(dialog):
            panel = dialog.get_page('cookies')
            thread.assert_not_called()
            self.assertFalse(panel._list.IsEnabled())
            self.assertEqual(loading, panel._loading_label.GetLabel())
            if succeeds:
                frame._on_loader_done(frame._hidden_cleaners)
                thread.assert_called_once()
                thread.return_value.start.assert_called_once()
                self.assertEqual(
                    (tuple(backends.values()),), thread.call_args.kwargs['args'])
                dialog.select_page('cookies')
                thread.assert_called_once()
            else:
                frame._on_loader_error(RuntimeError('test load error'))
                thread.assert_not_called()
                self.assertFalse(panel._list.IsEnabled())
                self.assertEqual(failed, panel._loading_label.GetLabel())
            return wx.ID_CANCEL

        for succeeds in (False, True):
            with self.subTest(succeeds=succeeds), \
                    mock.patch.object(frame, '_cleaner_load_status', loading), \
                    mock.patch.object(frame, '_loader_thread', object()), \
                    mock.patch.object(prefs, 'threading') as threading_mock, \
                    mock.patch.object(prefs, 'load_keep_list', return_value=set()), \
                    mock.patch.object(prefs.wx, 'MessageBox'), \
                    mock.patch.object(prefs.PreferencesDialog, 'ShowModal',
                                      show_modal):
                thread = threading_mock.Thread
                frame._show_preferences('cookies')
            self.assertIsNone(frame._preferences_dialog)

    def test_unreadable_cookie_list_explains_disabled_controls(self):
        """A read error must not look like an empty, editable list."""
        prefs = self.PreferencesModule
        with mock.patch.object(prefs, 'load_keep_list', side_effect=ValueError), \
                prefs.PreferencesDialog(self.frame, 'cookies') as dialog:
            panel = dialog.get_page('cookies')
            self.assertTrue(panel._loading_label.IsShown())
            self.assertIn(prefs._('Could not read the cookie keep list. '
                                  'See the log for details.'),
                          panel._loading_label.GetLabel())
            self.assertFalse(panel._list.IsEnabled())
            self.assertFalse(panel._select_all_btn.IsEnabled())
            self.assertFalse(panel.has_changes())

    def test_cookies_page_keeps_selected_hosts(self):
        """The Cookies page saves the checked hosts to the keep list."""
        import json
        import tempfile
        prefs = self.PreferencesModule

        class Event:
            def __init__(self, index):
                self._index = index

            def GetIndex(self):
                return self._index

        dialog = None
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                dialog = prefs.PreferencesDialog(self.frame)
                panel = dialog.get_page('cookies')
                self.assertFalse(panel._loaded)
                panel.keep_list_path = os.path.join(tmpdir, 'keep.json')
                panel.saved_domains = {'b.example'}
                panel._finish_populate(['a.example', 'C.example', '',
                                        '.B.example', '.c.example'])
                self.assertEqual(
                    ['a.example', 'b.example', 'c.example'],
                    [panel._list.GetItemText(i)
                     for i in range(panel._list.GetItemCount())])
                self.assertTrue(panel._list.IsItemChecked(1))
                count = prefs._('Selected hosts: %(selected)d of %(total)d')
                self.assertEqual(
                    count % {'selected': 1, 'total': 3},
                    panel._stat_label.GetLabel())

                panel._on_item_toggled(Event(0), True)
                self.assertFalse(os.path.exists(panel.keep_list_path))
                dialog.commit()
                with open(panel.keep_list_path, encoding='utf-8') as f:
                    self.assertEqual(['a.example', 'b.example'], json.load(f))

                panel._search.SetValue('c.')
                self.assertEqual(1, panel._list.GetItemCount())
                self.assertEqual(
                    count % {'selected': 2, 'total': 3} +
                    ' ' + prefs._('(%d visible)') % 1,
                    panel._stat_label.GetLabel())
                self.assertFalse(panel._deselect_all_btn.IsEnabled())
                panel._set_visible_selection(True)
                panel._search.SetValue('')
                dialog.commit()
                with open(panel.keep_list_path, encoding='utf-8') as f:
                    self.assertEqual(
                        ['a.example', 'b.example', 'c.example'], json.load(f))

                # A checkbox, so screen readers report it as on or off.
                self.assertIsInstance(panel._selected_toggle, wx.CheckBox)
                panel._selected_toggle.SetValue(True)
                panel._on_selected_toggle(None)
                self.assertEqual(3, panel._list.GetItemCount())
                panel._set_visible_selection(False)
                self.assertEqual(0, panel._list.GetItemCount())
                self.assertFalse(panel._select_all_btn.IsEnabled())
                self.assertFalse(panel._deselect_all_btn.IsEnabled())
                dialog.commit()
                with open(panel.keep_list_path, encoding='utf-8') as f:
                    self.assertEqual([], json.load(f))
            finally:
                if dialog is not None:
                    dialog.Destroy()

    @unittest.skipUnless(
        HAVE_WX and wx.Platform in ('__WXGTK__', '__WXMAC__'), 'requires wxGTK or wxMac')
    def test_cookies_page_space_toggles_focused_host(self):
        """Space updates the focused checkbox and OK saves the keep list."""
        import json
        from pathlib import Path

        dialog = self.PreferencesModule.PreferencesDialog(self.frame)
        self.addCleanup(dialog.Destroy)
        panel = dialog.get_page('cookies')
        keep_list_path = Path(self.tempdir) / 'keep.json'
        panel.keep_list_path = str(keep_list_path)
        panel._finish_populate(['a.example', 'b.example'])
        panel._list.Select(1)
        panel._list.Focus(1)

        for checked, saved in ((True, ['b.example']), (False, [])):
            evt = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
            evt.SetKeyCode(wx.WXK_SPACE)
            evt.SetEventObject(panel._list)
            self.assertTrue(panel._list.GetEventHandler().ProcessEvent(evt))
            self.assertEqual(checked, panel._list.IsItemChecked(1))
            self.assertFalse(panel._list.IsItemChecked(0))
            dialog.commit()
            self.assertEqual(saved, json.loads(
                keep_list_path.read_text(encoding='utf-8')))

    def test_cookies_page_handles_failed_save(self):
        """Keep edits for retry, the old file intact and other settings unsaved."""
        import errno
        import json
        import tempfile
        prefs = self.PreferencesModule

        class Event:
            def __init__(self, index):
                self._index = index

            def GetIndex(self):  # noqa: N802 - wx API
                return self._index

        def fill_disk(_obj, f, **_kwargs):
            f.write('["a.exa')
            raise OSError(errno.ENOSPC, 'No space left on device')

        with tempfile.TemporaryDirectory() as tmpdir:
            keep_list_path = os.path.join(tmpdir, 'keep.json')
            with open(keep_list_path, 'w', encoding='utf-8') as f:
                json.dump(['b.example'], f)
            dialog = prefs.PreferencesDialog(self.frame)
            try:
                panel = dialog.get_page('cookies')
                panel.keep_list_path = keep_list_path
                panel.saved_domains = {'b.example'}
                panel._finish_populate(['a.example'])
                previous = options.get('shred')
                dialog._checkboxes['shred'].SetValue(not previous)
                with mock.patch.object(prefs.json, 'dump',
                                       side_effect=fill_disk):
                    panel._on_item_toggled(Event(0), True)
                    self.assertIsNone(dialog.commit())
                    self.assertEqual(previous, options.get('shred'))
                    self.assertFalse(dialog.preview_changed)
                    self.assertEqual(
                        prefs._('Disk was full when writing configuration '
                                'to file: %s') % keep_list_path,
                        dialog._infobar.get_message())
                self.assertEqual(
                    [[True, 'a.example'], [True, 'b.example']],
                    panel._hosts)
                self.assertTrue(panel.has_changes())
                self.assertEqual({'b.example'}, panel.saved_domains)
                # The old list is intact, and no temporary file is left.
                with open(keep_list_path, encoding='utf-8') as f:
                    self.assertEqual(['b.example'], json.load(f))
                self.assertEqual(['keep.json'], os.listdir(tmpdir))

                if os.name == 'posix':
                    # A link is refused, not written through.
                    target = os.path.join(tmpdir, 'target.json')
                    os.replace(keep_list_path, target)
                    os.symlink(target, keep_list_path)
                    error = panel.save_changes()
                    self.assertEqual(errno.EACCES, error.errno)
                    with open(target, encoding='utf-8') as f:
                        self.assertEqual(['b.example'], json.load(f))
            finally:
                dialog.Destroy()

    def test_kde_shred_menu_failure_is_reported(self):
        """If the KDE menu cannot be changed, the option is reverted."""
        import errno
        prefs = self.PreferencesModule
        path = '/home/u/.local/share/kio/servicemenus/shred.desktop'
        dialog = prefs.PreferencesDialog(self.frame)
        saved = {key: options.get(key) for key in
                 set(dialog._checkboxes) | {'kde_shred_menu_option'}}
        try:
            # Turning the menu off fails, so it stays installed.
            options.set('kde_shred_menu_option', False)
            with mock.patch(
                    'bleachbit.DesktopMenuOptions.install_kde_service_menu_file',
                    side_effect=PermissionError(
                        errno.EACCES, 'Permission denied', path)):
                dialog._update_kde_shred_menu()
            self.assertTrue(options.get('kde_shred_menu_option'))
            self.assertEqual(
                prefs._('Permission denied when writing configuration '
                        'to file: %s') % path,
                self.frame.infobar.get_message())

            checkbox = dialog._checkboxes.get('kde_shred_menu_option')
            if checkbox is not None:
                # commit() goes on with the other side effects.
                checkbox.SetValue(False)
                dialog._checkboxes['auto_hide'].SetValue(
                    not options.get('auto_hide'))
                with mock.patch(
                        'bleachbit.DesktopMenuOptions.install_kde_service_menu_file',
                        side_effect=OSError(errno.EROFS, 'Read-only', path)):
                    changed = dialog.commit()
                self.assertIn('kde_shred_menu_option', changed)
                self.assertTrue(options.get('kde_shred_menu_option'))
                self.assertTrue(dialog.refresh_operations)
        finally:
            dialog.Destroy()
            for key, value in saved.items():
                options.set(key, value)
            from bleachbit.Log import set_root_log_level
            set_root_log_level(options.get('debug'))

    def test_kde_shred_menu_write_failure_is_reported(self):
        """A failed write by the real installer reverts the option."""
        # Simulate an unprivileged POSIX user even on Windows CI.
        import errno
        prefs = self.PreferencesModule
        home = self.mkdtemp(prefix='bb-kde-home')
        service_file = os.path.join(
            home, '.local', 'share', 'kio', 'servicemenus',
            'shred_with_bleachbit.desktop')
        dialog = prefs.PreferencesDialog(self.frame)
        saved = options.get('kde_shred_menu_option')
        try:
            options.set('kde_shred_menu_option', True)
            with mock.patch.dict(os.environ, {'HOME': home}, clear=False), \
                    mock.patch('bleachbit.DesktopMenuOptions.IS_POSIX', True), \
                    mock.patch('bleachbit.DesktopMenuOptions.is_privileged',
                               return_value=False), \
                    mock.patch('bleachbit.DesktopMenuOptions.os.fchmod',
                               create=True,
                               side_effect=OSError(errno.ENOSPC, 'No space',
                                                   service_file)):
                os.environ.pop('XDG_DATA_HOME', None)
                dialog._update_kde_shred_menu()
            self.assertFalse(options.get('kde_shred_menu_option'))
            self.assertFalse(os.path.exists(service_file))
            self.assertEqual(
                prefs._('Disk was full when writing configuration '
                        'to file: %s') % service_file,
                self.frame.infobar.get_message())
        finally:
            dialog.Destroy()
            options.set('kde_shred_menu_option', saved)

    def test_cookie_notice_link_markup(self):
        """The GTK link markup is split for a native link control."""
        split = self.PreferencesModule._split_link_markup
        self.assertEqual(
            ('Only cookies. ', 'Learn more', ''),
            split("Only cookies. <a href='{url}'>Learn more</a>"))
        self.assertEqual(
            ('A & B', None, ''), split('A &amp; B'))

    def test_notice_bar_is_announced(self):
        """Notices and tooltips are exposed to screen readers."""
        acc_module = self.AccessibilityModule
        frame = wx.Frame(None)
        try:
            notice_bar = acc_module.NoticeBar(frame)
            checkbox = wx.CheckBox(frame, label='Exit after cleaning')
            acc_module.set_tooltip(checkbox, 'More details')
            listbox = wx.ListBox(frame)
            acc_module.set_accessible_name(listbox, 'Drives')
            with mock.patch.object(wx.Accessible, 'NotifyEvent',
                                   create=True) as notify:
                notice_bar.show_notice('Restart BleachBit for full effect.')
            self.assertEqual('Restart BleachBit for full effect.',
                             notice_bar.get_message())
            self.assertEqual('More details', checkbox.GetToolTipText())
            self.assertEqual('Drives', listbox.GetName())
            if not acc_module._HAVE_MSAA:
                return
            # Announced once, as an alert carrying the message.  The bar
            # itself is the alert, so the message is read as the context
            # of its close button.
            if wx.VERSION >= (4, 4):
                # ShowMessage already raised the alert in C++.
                notify.assert_not_called()
            else:
                notify.assert_called_once_with(
                    wx.ACC_EVENT_SYSTEM_ALERT, notice_bar,
                    wx.OBJID_CLIENT, wx.ACC_SELF)
            acc = notice_bar._bb_accessible
            self.assertEqual((wx.ACC_OK, wx.ROLE_SYSTEM_ALERT),
                             acc.GetRole(wx.ACC_SELF))
            self.assertEqual(
                (wx.ACC_OK, 'Restart BleachBit for full effect.'),
                acc.GetName(wx.ACC_SELF))
            # The close button is named after its tooltip; wxPython 4.2
            # leaves it unnamed.
            close = notice_bar._close_button
            self.assertIsInstance(close, wx.Button)
            self.assertEqual(
                (wx.ACC_OK, close.GetToolTipText()),
                close._bb_accessible.GetName(wx.ACC_SELF))
            self.assertEqual(
                (wx.ACC_OK, 'More details'),
                checkbox._bb_accessible.GetDescription(wx.ACC_SELF))
            self.assertEqual(
                (wx.ACC_OK, 'Drives'),
                listbox._bb_accessible.GetName(wx.ACC_SELF))
        finally:
            frame.Destroy()

    def test_notice_bar_repeated_alerts(self):
        """Rapid repeats extend the timeout without another MSAA alert."""
        acc_module = self.AccessibilityModule
        if not acc_module._HAVE_MSAA:
            self.skipTest('MSAA is only available on Windows')
        frame = wx.Frame(None)
        self.addCleanup(frame.Destroy)
        notice_bar = acc_module.NoticeBar(frame)
        with mock.patch.object(acc_module.time, 'monotonic') as clock, \
                mock.patch.object(wx.Accessible, 'NotifyEvent') as notify, \
                mock.patch.object(notice_bar, 'ShowMessage',
                                  wraps=notice_bar.ShowMessage) as show:
            # wxWidgets 3.4 emits one alert per ShowMessage call.
            alert = show if wx.VERSION >= (4, 4) else notify
            clock.return_value = 10.0
            notice_bar.show_notice('Restart')
            clock.return_value = 10.5
            with mock.patch.object(notice_bar._timer, 'Restart') as restart:
                notice_bar.show_notice('Restart')
                restart.assert_called_once_with(acc_module.NOTICE_TIMEOUT_MS)
            self.assertEqual(1, alert.call_count)
            notice_bar.show_notice('Changed')
            self.assertEqual(2, alert.call_count)
            clock.return_value = 11.5
            notice_bar.show_notice('Changed')
            self.assertEqual(3, alert.call_count)
            notice_bar.Dismiss()
            notice_bar.show_notice('Changed')
            self.assertEqual(4, alert.call_count)

    def test_notice_bar_focus(self):
        """Tab reaches the close button, and closing moves the focus on."""
        acc_module = self.AccessibilityModule
        frame = wx.Frame(None)
        try:
            notice_bar = acc_module.NoticeBar(frame)
            close = notice_bar._close_button
            if close is None:
                # wxGTK uses the native GTK info bar, which has no wx
                # close button and handles its own focus.
                self.skipTest('the info bar has no wx close button')
            notice_bar.show_notice('Restart BleachBit for full effect.')

            # wxPython 4.2 lets Tab focus the bar itself ("panel").
            event = mock.Mock()
            with mock.patch.object(close, 'IsShownOnScreen',
                                   return_value=True), \
                    mock.patch.object(close, 'SetFocus') as set_focus:
                notice_bar._on_set_focus(event)
            set_focus.assert_called_once_with()
            event.Skip.assert_called_once_with()

            # Hiding the focused close button would lose the focus.
            click = wx.CommandEvent(wx.wxEVT_BUTTON, close.GetId())
            click.SetEventObject(close)
            with mock.patch.object(wx.Window, 'FindFocus',
                                   return_value=close), \
                    mock.patch.object(notice_bar, 'Navigate') as navigate:
                close.GetEventHandler().ProcessEvent(click)
                navigate.assert_called_once_with(
                    wx.NavigationKeyEvent.IsForward)
                navigate.reset_mock()
                notice_bar.show_notice('Shown again')
                notice_bar.Dismiss()
                navigate.assert_called_once_with(
                    wx.NavigationKeyEvent.IsForward)
            self.assertFalse(notice_bar.IsShown())

            # The focus elsewhere is left alone.
            notice_bar.show_notice('Shown again')
            with mock.patch.object(wx.Window, 'FindFocus',
                                   return_value=frame), \
                    mock.patch.object(notice_bar, 'Navigate') as navigate:
                notice_bar.Dismiss()
            navigate.assert_not_called()
        finally:
            frame.Destroy()

    def test_described_checkbox_is_still_a_checkbox(self):
        """A checkbox with a description reads as a checkbox, not a button.

        In dark mode wx draws checkboxes itself, so the system reports
        them as push buttons unless the accessible object says otherwise.
        """
        acc_module = self.AccessibilityModule
        if not acc_module._HAVE_MSAA:
            self.skipTest('MSAA is only available on Windows')
        frame = wx.Frame(None)
        try:
            checkbox = wx.CheckBox(frame, label='Expert mode')
            acc_module.set_tooltip(checkbox, 'More details')
            acc = checkbox._bb_accessible
            self.assertEqual((wx.ACC_OK, wx.ROLE_SYSTEM_CHECKBUTTON),
                             acc.GetRole(wx.ACC_SELF))
            status, state = acc.GetState(wx.ACC_SELF)
            self.assertEqual(wx.ACC_OK, status)
            self.assertTrue(state & wx.ACC_STATE_SYSTEM_FOCUSABLE)
            self.assertFalse(state & wx.ACC_STATE_SYSTEM_CHECKED)
            checkbox.SetValue(True)
            checkbox.Disable()
            _status, state = acc.GetState(wx.ACC_SELF)
            self.assertTrue(state & wx.ACC_STATE_SYSTEM_CHECKED)
            self.assertTrue(state & wx.ACC_STATE_SYSTEM_UNAVAILABLE)
            # Other controls keep the system role.
            button = wx.Button(frame, label='Reset')
            acc_module.set_tooltip(button, 'More details')
            self.assertEqual(
                wx.ACC_NOT_IMPLEMENTED,
                button._bb_accessible.GetRole(wx.ACC_SELF)[0])
        finally:
            frame.Destroy()

    def _register_fake_cleaner(self):
        """Register a cleaner whose 'cache' option has a warning."""
        from bleachbit.Cleaner import backends

        class FakeCleaner:
            auto_hide_result = True

            def get_name(self):
                return 'Fauxfox'

            def get_options(self):
                return [('cache', 'Cache'), ('cookies', 'Cookies')]

            def get_warning(self, option_id):
                return 'Risky' if option_id == 'cache' else None

            def has_action_key(self, option_id, action_key):
                return option_id == 'cookies' and action_key == 'cookie'

            def auto_hide(self):
                return self.auto_hide_result

        saved = backends.get(BROWSER1_ID)
        backends[BROWSER1_ID] = FakeCleaner()

        def restore():
            if saved is None:
                backends.pop(BROWSER1_ID, None)
            else:
                backends[BROWSER1_ID] = saved
        self.addCleanup(restore)
        return backends[BROWSER1_ID]

    def test_expert_mode_guards_warning_options(self):
        """Warning options need expert mode, as in the GTK GUI."""
        frame = self.frame
        module = self.MainFrameModule
        self._register_fake_cleaner()
        saved_expert = options.get('expert_mode')
        try:
            options.set('expert_mode', False)
            options.clear_warning_preferences()
            # Checking a protected option is refused.
            self.assertFalse(frame._allow_enable(BROWSER1_ID, 'cache'))
            self.assertEqual(
                module._('%s was left unchecked because it requires '
                         'expert mode.') % 'Fauxfox - Cache',
                frame.infobar.get_message())
            with mock.patch.object(frame.infobar, 'Dismiss') as dismiss:
                frame.tree_search.SetValue('Cache')
                dismiss.assert_called_once()
                frame.tree_search.SetValue('')
            self.assertTrue(frame._allow_enable(BROWSER1_ID, 'cookies'))
            # Cleaning drops it and logs why; preview keeps it.
            ops = {BROWSER1_ID: ['cache', 'cookies']}
            self.assertEqual(
                {BROWSER1_ID: ['cookies']},
                frame._filter_operations_for_expert_mode(ops))
            self.assertIn('Fauxfox - Cache', frame._log_entries[-1][0])
            self.assertEqual('error', frame._log_entries[-1][1])
            with mock.patch.object(module, 'WorkerThread') as worker:
                frame._start_worker(True, {BROWSER1_ID: ['cache']})
                worker.assert_not_called()
            self.assertEqual(module.REQUIRES_EXPERT_MODE,
                             frame.infobar.get_message())
            # "Clean only" from the tree menu is blocked too.
            with mock.patch.object(frame, '_start_worker') as start:
                frame._run_single_option(BROWSER1_ID, 'cache', True)
                start.assert_not_called()

            # In expert mode, the warning is confirmed after the click.
            options.set('expert_mode', True)
            self.assertEqual(
                ops, frame._filter_operations_for_expert_mode(ops))
            with mock.patch.object(module.wx, 'CallAfter') as call_after:
                self.assertFalse(frame._allow_enable(BROWSER1_ID, 'cache'))
            call_after.assert_called_once()
            frame._confirm_pending_warnings()
            self.assertIn('Fauxfox - Cache', frame.overview.readable_text())
            self.assertIn('Risky', frame.overview.readable_text())
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cache'))
            frame.overview.remember.SetValue(True)
            frame._answer_warning(True)
            self.assertTrue(options.get_tree(BROWSER1_ID, 'cache'))
            # The remembered choice skips the inline review next time.
            self.assertTrue(frame._allow_enable(BROWSER1_ID, 'cache'))
        finally:
            frame._pending_warnings = []
            frame._confirming_warnings = False
            options.clear_warning_preferences()
            options.set('expert_mode', saved_expert)

    def test_inline_warning_consent_and_cancellation(self):
        """Bulk review never enables an option through focus or dismissal."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        module = self.MainFrameModule
        cleaner = Cleaner(BROWSER1_ID, 'Fauxfox', 'A browser')
        cleaner.add_option('cache', 'Cache', 'Temporary files')
        cleaner.add_option('cookies', 'Cookies', 'Website data')
        cleaner.warnings = {'cache': 'First warning',
                            'cookies': 'Second warning'}
        self.addCleanup(frame._populate_tree)
        self.addCleanup(options.set, 'expert_mode', options.get('expert_mode'))
        self.addCleanup(options.clear_warning_preferences)
        options.clear_warning_preferences()
        options.set('expert_mode', True)
        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}, clear=True), \
                mock.patch.object(wx.RichMessageDialog, 'ShowModal') as modal:
            frame._populate_tree()
            model = frame._tree_model
            parent = model.ObjectToItem(model.cleaner_node(BROWSER1_ID))
            model.SetValue(True, parent, 0)
            self.app.ProcessPendingEvents()
            self.assertEqual({}, frame._collect_operations())
            self.assertTrue(frame.overview.skip_all.IsShown())
            self.assertIn('First warning', frame.overview.readable_text())
            frame._allow_enable(BROWSER1_ID, 'cache')
            self.app.ProcessPendingEvents()
            self.assertEqual(2, len(frame._pending_warnings))
            frame._focus_overview(None)
            self.assertEqual(module.OVERVIEW, frame.notebook.GetSelection())
            frame.overview.remember.SetValue(True)
            frame._answer_warning(False)
            self.assertIn('Second warning', frame.overview.readable_text())
            self.assertFalse(frame.overview.remember.GetValue())
            self.assertFalse(options.get_warning_preference(
                frame._warning_key(BROWSER1_ID, 'cache')))
            frame._answer_warning(True)
            self.assertEqual(
                {BROWSER1_ID: ['cookies']}, frame._collect_operations())
            self.assertFalse(frame.overview.accept.IsShown())
            self.assertFalse(frame.infobar.IsShown())
            model.SetValue(False, parent, 0)

            # The warning must still be the one that was shown.
            frame._allow_enable(BROWSER1_ID, 'cache')
            self.app.ProcessPendingEvents()
            cleaner.warnings['cache'] = 'A new warning'
            frame._answer_warning(True)
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cache'))

            for cancel in (lambda: model.SetValue(False, parent, 0),
                           lambda: frame._answer_warning(None),
                           lambda: frame._on_deselect_all(None)):
                model.SetValue(True, parent, 0)
                self.app.ProcessPendingEvents()
                cancel()
                frame._answer_warning(True)
                self.assertFalse(frame._pending_warnings)
                self.assertEqual({}, frame._collect_operations())

            frame._allow_enable(BROWSER1_ID, 'cache')
            self.app.ProcessPendingEvents()
            options.set('expert_mode', False)
            frame._answer_warning(True)
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cache'))
            modal.assert_not_called()

    def test_hidden_consequences_reach_delete_confirmation(self):
        """Tree search and file search cannot hide the scope of Clean."""
        from bleachbit.Cleaner import Cleaner, backends
        frame = self.frame
        module = self.MainFrameModule
        cleaner = Cleaner(BROWSER1_ID, 'Fauxfox', 'A browser')
        cleaner.add_option('cache', 'Cache', 'Temporary files')
        cleaner.add_option('cookies', 'Cookies', 'Website data')
        self.addCleanup(frame._populate_tree)
        self.addCleanup(frame.tree_search.SetValue, '')
        self.addCleanup(options.set, 'expert_mode', options.get('expert_mode'))
        options.set('expert_mode', False)
        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}, clear=True), \
                mock.patch.object(frame, '_outcome', None), \
                mock.patch.object(module, 'delete_confirmation_dialog',
                                  return_value=False) as ask, \
                mock.patch.object(frame, '_start_worker') as start:
            frame._populate_tree()
            frame._set_cleaner_children(BROWSER1_ID, True)
            frame.tree_search.SetValue('Cache')
            risk = module._('Removing cookies may sign you out of websites.')
            self.assertIn(risk, frame.overview.readable_text())
            self.assertIn('Fauxfox - Cache, Cookies',
                          frame.overview.readable_text())
            frame._on_clean(None)
            self.assertIn(module._('Hidden by search: %d') % 1,
                          ask.call_args.kwargs['scope'])
            self.assertIn('Fauxfox - Cache, Cookies',
                          ask.call_args.kwargs['selection'])
            self.assertIn('Fauxfox - Cookies',
                          ask.call_args.kwargs['consequences'])
            self.assertIn(risk, ask.call_args.kwargs['consequences'])
            start.assert_not_called()

    def test_confirm_clean_from_filtered_files(self):
        """Row selection and search never narrow the main Clean action."""
        frame = self.frame
        module = self.MainFrameModule
        scope = {'system': ['cache']}
        self.addCleanup(frame.notebook.SetSelection, module.OVERVIEW)
        self.addCleanup(frame.filter_entry.SetValue, '')
        frame.notebook.SetSelection(module.FILES)
        frame.filter_entry.SetValue('example.png')
        with mock.patch.object(frame, '_run_scope', scope), \
                mock.patch.object(frame, '_outcome', {'files': True}), \
                mock.patch.object(frame, '_current_really_delete', False), \
                mock.patch.object(frame, '_partial', False), \
                mock.patch.object(frame, '_stale', ''), \
                mock.patch.object(frame, '_collect_operations', return_value=scope), \
                mock.patch.object(frame, '_delete_confirmation_required', return_value=True), \
                mock.patch.object(module, 'delete_confirmation_dialog',
                                  return_value=False) as ask, \
                mock.patch.object(frame, '_start_worker') as start:
            frame._on_clean(None)
            self.assertTrue(ask.call_args.args[1])
            self.assertIn(module._('File searches and selected rows do not limit Clean.'),
                          ask.call_args.kwargs['scope'])
            frame._stale = 'Keep list changed'
            frame._on_clean(None)
            self.assertFalse(ask.call_args.args[1])
            self.assertIn(module._('The last preview does not match this request. '
                                   'Preview again to check what will change.'),
                          ask.call_args.kwargs['scope'])
            start.assert_not_called()

    def test_clean_only_unacknowledged_warning(self):
        """Clean only cannot silently bypass an unchecked protected option."""
        frame = self.frame
        module = self.MainFrameModule
        self._register_fake_cleaner()
        for key, value in (('expert_mode', True), ('delete_confirmation', False)):
            self.addCleanup(options.set, key, options.get(key))
            options.set(key, value)
        options.clear_warning_preferences()
        with mock.patch.object(module, 'delete_confirmation_dialog',
                               return_value=False) as ask, \
                mock.patch.object(frame, '_start_worker') as start:
            frame._run_single_option(BROWSER1_ID, 'cache', True)
            self.assertIn('Risky', ask.call_args.kwargs['consequences'])
            self.assertFalse(options.get_tree(BROWSER1_ID, 'cache'))
            start.assert_not_called()
            frame._run_single_option(BROWSER1_ID, 'cookies', True)
            ask.assert_called_once()
            start.assert_called_once_with(
                really_delete=True, operations={BROWSER1_ID: ['cookies']})

    def test_bulk_selection_guards_warning_options(self):
        """Checking many options at once still guards warning options."""
        frame = self.frame
        module = self.MainFrameModule
        self._register_fake_cleaner()
        model = module._CleanerTreeModel()
        model.confirm_enable = frame._allow_enable
        model.on_change = frame._selection_changed
        model.set_data([(BROWSER1_ID, 'Fauxfox', [
            ('cache', 'Cache'), ('cookies', 'Cookies')])])
        saved_expert = options.get('expert_mode')
        saved_tree = {oid: options.get_tree(BROWSER1_ID, oid)
                      for oid in ('cache', 'cookies')}

        def checked():
            return [options.get_tree(BROWSER1_ID, oid)
                    for oid in ('cache', 'cookies')]

        try:
            options.clear_warning_preferences()
            with mock.patch.object(frame, '_tree_model', model):
                # Without expert mode, "check all" skips the warning option.
                options.set('expert_mode', False)
                frame._set_all_checked(False)
                frame._set_cleaner_children(BROWSER1_ID, True)
                self.assertEqual([False, True], checked())

                # In expert mode it waits for the user to confirm it.
                options.set('expert_mode', True)
                frame._set_all_checked(False)
                with mock.patch.object(module.wx, 'CallAfter') as call_after:
                    frame._set_all_checked(True)
                call_after.assert_called_once()
                self.assertEqual([False, True], checked())
                frame._pending_warnings = []
                frame._confirming_warnings = False

                # Quick select never picks an option with a warning.
                with mock.patch.object(module, '_QUICK_OPTION_IDS',
                                       {'cache', 'cookies'}), \
                        mock.patch.object(module.wx, 'CallAfter') as call_after:
                    frame._on_quick_select(None)
                call_after.assert_not_called()
                self.assertEqual([False, True], checked())
        finally:
            frame._pending_warnings = []
            frame._confirming_warnings = False
            options.clear_warning_preferences()
            options.set('expert_mode', saved_expert)
            for oid, value in saved_tree.items():
                options.set_tree(BROWSER1_ID, oid, value)

    def test_saved_expert_checks_are_preview_only(self):
        """Show the actual cleanup scope after turning expert mode off."""
        from bleachbit.Cleaner import backends
        frame = self.frame
        module = self.MainFrameModule
        self.addCleanup(frame._populate_tree)
        self.addCleanup(options.set, 'expert_mode', options.get('expert_mode'))
        cleaner = self._register_fake_cleaner()
        options.set('expert_mode', False)
        options.set_tree(BROWSER1_ID, 'cache', True)
        self.addCleanup(options.set_tree, BROWSER1_ID, 'cache', False)
        self.addCleanup(options.set_tree, BROWSER1_ID, 'cookies', False)
        actions = []

        def popup_menu(menu, *_args):
            actions.extend(item.IsEnabled()
                           for item in list(menu.GetMenuItems())[:3])
            return True

        with mock.patch.dict(backends, {BROWSER1_ID: cleaner}, clear=True), \
                mock.patch.object(frame, '_outcome', None), \
                mock.patch.object(frame, '_rows', []), \
                mock.patch.object(frame.tree, 'PopupMenu', side_effect=popup_menu), \
                mock.patch.object(module, 'delete_confirmation_dialog',
                                  return_value=False) as ask, \
                mock.patch.object(frame, '_start_worker') as start:
            frame._populate_tree()
            self.assertTrue(frame.btn_preview.IsEnabled())
            self.assertFalse(frame.btn_clean.IsEnabled())
            self.assertIn(module._('Preview only. Clean skips this option '
                                   'while expert mode is off.'),
                          frame.overview.readable_text())
            node = frame._tree_model.option_node(BROWSER1_ID, 'cache')
            frame._show_tree_context_menu(frame._tree_model.ObjectToItem(node))
            self.assertEqual([True, False, False], actions)
            frame._on_clean(None)
            ask.assert_not_called()
            frame._tree_model.set_option_checked(BROWSER1_ID, 'cookies', True)
            self.assertTrue(frame.btn_clean.IsEnabled())
            frame._on_clean(None)
            ask.assert_called_once()
            scope = ask.call_args.kwargs['scope']
            self.assertIn('Fauxfox - Cookies', scope)
            self.assertNotIn('Cache', scope)
            self.assertIn(module._('Clean will skip protected options because '
                                   'expert mode is off.'), scope)
            self.assertIn(module._('Skipped options') + '\nFauxfox - Cache',
                          ask.call_args.kwargs['consequences'])
            start.assert_not_called()

    def test_worker_receives_only_allowed_options(self):
        """A mixed selection must not pass protected options to the worker."""
        self._register_fake_cleaner()
        frame = self.frame
        self.addCleanup(options.set, 'expert_mode', options.get('expert_mode'))
        options.set('expert_mode', False)
        with mock.patch.object(self.MainFrameModule, 'WorkerThread') as worker:
            frame._start_worker(True, {BROWSER1_ID: ['cache', 'cookies']})
            try:
                worker.assert_called_once_with(
                    frame, True, {BROWSER1_ID: ['cookies']})
                worker.return_value.start.assert_called_once()
            finally:
                frame._finish_worker()

    def test_delete_confirmation_needs_expert_mode(self):
        """Only expert mode can skip the delete confirmation."""
        from bleachbit.Cleaner import backends
        frame = self.frame
        module = self.MainFrameModule
        saved = {key: options.get(key)
                 for key in ('expert_mode', 'delete_confirmation')}
        saved_gui = backends.get('_gui')
        try:
            for expert, confirm, asks in ((False, False, True),
                                          (False, True, True),
                                          (True, True, True),
                                          (True, False, False)):
                options.set('expert_mode', expert)
                options.set('delete_confirmation', confirm)
                with mock.patch.object(module, 'delete_confirmation_dialog',
                                       return_value=False) as dialog:
                    result = frame._confirm_delete(True)
                self.assertEqual(asks, dialog.called)
                self.assertEqual(not asks, result)

                # Shredding starts with a preview when confirmation is on.
                with mock.patch.object(frame, '_start_worker') as start:
                    frame.shred_paths([self.tempdir])
                start.assert_called_once_with(
                    really_delete=not asks, operations={'_gui': ['files']})
        finally:
            for key, value in saved.items():
                options.set(key, value)
            if saved_gui is None:
                backends.pop('_gui', None)
            else:
                backends['_gui'] = saved_gui

    def test_preview_invalidation_from_preferences(self):
        """Only saved cleaning changes invalidate a completed preview."""
        frame = self.frame
        dialog = self.PreferencesModule.PreferencesDialog
        path = self.write_file(os.path.join(self.tempdir, 'keep.tmp'), b'test')
        self.addCleanup(options.set_whitelist_paths,
                        options.get_whitelist_paths())
        self.addCleanup(options.set, 'shred', options.get('shred'))

        def edit_keep_list(dlg):
            dlg.get_page('keep-list')._add(path, 'file')
            return wx.ID_CANCEL

        def toggle_overwrite(dlg):
            box = dlg._checkboxes['shred']
            box.SetValue(not box.GetValue())
            return wx.ID_OK

        with mock.patch.object(frame, '_invalidate_preview') as invalidate:
            with mock.patch.object(dialog, 'ShowModal', return_value=wx.ID_OK):
                frame._show_preferences()
            invalidate.assert_not_called()
            with mock.patch.object(dialog, 'ShowModal', edit_keep_list):
                frame._show_preferences('keep-list')
            self.assertNotIn(('file', path), options.get_whitelist_paths())
            invalidate.assert_not_called()
            with mock.patch.object(dialog, 'ShowModal', toggle_overwrite):
                frame._show_preferences()
            invalidate.assert_called_once()

    def test_preferences_retry_after_cookie_save_error(self):
        """An unsuccessful OK leaves preferences editable for a second try."""
        import errno
        import json
        prefs = self.PreferencesModule
        keep_list = os.path.join(self.tempdir, 'retry.json')
        original = options.get('shred')
        self.addCleanup(options.set, 'shred', original)
        attempts = []

        def edit(dlg):
            panel = dlg.get_page('cookies')
            if not attempts:
                panel.keep_list_path = keep_list
                panel._finish_populate(['keep.example'])
                panel._set_visible_selection(True)
                dlg._checkboxes['shred'].SetValue(not original)
            else:
                self.assertEqual(1, len(attempts))
                self.assertEqual(original, options.get('shred'))
                self.assertTrue(panel.has_changes())
                self.assertEqual(dlg._page_ids.index('cookies'),
                                 dlg._notebook.GetSelection())
            attempts.append(dlg)
            return wx.ID_OK

        def write(path, writer):
            if len(attempts) == 1:
                raise OSError(errno.ENOSPC, 'No space left')
            replace(path, writer)

        replace = prefs._replace_file
        with mock.patch.object(prefs, '_replace_file', write), \
                mock.patch.object(prefs.PreferencesDialog, 'ShowModal', edit), \
                mock.patch.object(self.frame, '_invalidate_preview') as invalidate:
            self.frame._show_preferences()
            invalidate.assert_called_once()
        self.assertEqual(2, len(attempts))
        self.assertIs(attempts[0], attempts[1])
        self.assertEqual(not original, options.get('shred'))
        with open(keep_list, encoding='utf-8') as saved:
            self.assertEqual(['keep.example'], json.load(saved))

    def test_preferences_wait_for_worker_completion(self):
        """Preferences stay closed until the worker callback runs."""
        frame = self.frame
        module = self.MainFrameModule
        with mock.patch.object(module, 'PreferencesDialog') as preferences, \
                mock.patch.object(frame, 'show_infobar') as notice:
            for alive in (True, False):
                with self.subTest(thread_alive=alive), mock.patch.object(
                        frame, '_worker_thread', mock.Mock(
                            is_alive=mock.Mock(return_value=alive))):
                    frame._on_preferences(None)
                    frame._show_preferences('cookies')
            preferences.assert_not_called()
            self.assertEqual(4, notice.call_count)

            preferences.return_value.ShowModal.return_value = wx.ID_CANCEL
            preferences.return_value.refresh_operations = False
            frame._show_preferences('drives')
            preferences.assert_called_once_with(
                frame, 'drives', cleaner_load_status=None)
            preferences.return_value.Destroy.assert_called_once()

    def test_exit_after_cleaning(self):
        """'Exit after cleaning' closes the window after a clean."""
        frame = self.frame
        saved = options.get('exit_done')

        class Worker:
            is_aborted = False
            operations = {}
            total_bytes = total_deleted = total_special = total_errors = 0

        try:
            options.set('exit_done', True)
            with mock.patch.object(frame, 'Close') as close:
                frame.worker_done(Worker(), False)
                close.assert_not_called()
                for reason in ('is_aborted', 'total_errors'):
                    interrupted = Worker()
                    setattr(interrupted, reason, 1)
                    frame.worker_done(interrupted, True)
                    close.assert_not_called()
                frame.worker_done(Worker(), True)
                close.assert_called_once()
        finally:
            options.set('exit_done', saved)
            frame.btn_preview.Enable()
            frame.btn_clean.Enable()

    def test_window_geometry_is_remembered(self):
        """The window geometry is saved on close and restored."""
        frame = self.frame
        keys = ('remember_geometry', 'window_x', 'window_y', 'window_width',
                'window_height', 'window_maximized')
        saved = {key: options.config.get('bleachbit', key, fallback=None)
                 for key in keys}
        try:
            with mock.patch.object(frame, 'IsMaximized', return_value=False), \
                    mock.patch.object(frame, 'GetRect',
                                      return_value=wx.Rect(10, 20, 800, 600)):
                frame._save_geometry()
            self.assertEqual((10, 20, 800, 600), tuple(
                options.get(key) for key in keys[1:5]))
            self.assertFalse(options.get('window_maximized'))

            # Closing a maximized window keeps the size from before it
            # was maximized, for when it is restored.
            with mock.patch.object(frame, 'IsMaximized', return_value=True), \
                    mock.patch.object(frame, 'GetRect',
                                      return_value=wx.Rect(0, 0, 1920, 1080)):
                frame._track_normal_rect(mock.Mock())
                frame._save_geometry()
            self.assertEqual((10, 20, 800, 600), tuple(
                options.get(key) for key in keys[1:5]))
            self.assertTrue(options.get('window_maximized'))

            options.set('remember_geometry', True)
            options.set('window_maximized', True)
            with mock.patch.object(frame, 'SetRect') as set_rect, \
                    mock.patch.object(frame, 'Maximize') as maximize, \
                    mock.patch.object(self.MainFrameModule.wx.Display,
                                      'GetFromPoint', return_value=0):
                frame._restore_geometry()
            set_rect.assert_called_once_with(wx.Rect(10, 20, 800, 600))
            maximize.assert_called_once()

            # Reopening the maximized window and closing it again
            # without restoring it still keeps the size from before it
            # was maximized.  wxMSW reports the maximized size of a
            # hidden frame as soon as Maximize() is called.
            options.set('window_x', 30)
            options.set('window_y', 40)
            options.set('window_width', 920)
            options.set('window_height', 680)
            state = {'rect': wx.Rect(5, 5, 640, 480), 'maximized': False}

            def maximize_frame():
                state['maximized'] = True

            def get_rect():
                if state['maximized']:
                    return wx.Rect(0, 0, 1920, 1080)
                return state['rect']

            with mock.patch.object(
                    frame, 'SetRect',
                    side_effect=lambda rect: state.update(rect=rect)), \
                    mock.patch.object(frame, 'GetRect', side_effect=get_rect), \
                    mock.patch.object(frame, 'Maximize',
                                      side_effect=maximize_frame), \
                    mock.patch.object(frame, 'IsMaximized',
                                      side_effect=lambda: state['maximized']), \
                    mock.patch.object(self.MainFrameModule.wx.Display,
                                      'GetFromPoint', return_value=0):
                frame._restore_geometry()
                self.assertTrue(state['maximized'])
                # The window is shown maximized, then closed.
                frame._track_normal_rect(mock.Mock())
                frame._save_geometry()
            self.assertEqual((30, 40, 920, 680), tuple(
                options.get(key) for key in keys[1:5]))
            self.assertTrue(options.get('window_maximized'))

            def maximize_later(state):
                """Make the frame maximize after it is shown, like wxGTK.

                Until then IsMaximized() is false, so the size events
                look like those of a window in its normal state.
                """
                stack = contextlib.ExitStack()
                stack.enter_context(mock.patch.object(
                    frame, 'SetRect',
                    side_effect=lambda rect: state.update(rect=rect)))
                stack.enter_context(mock.patch.object(
                    frame, 'GetRect', side_effect=lambda: state['rect']))
                stack.enter_context(mock.patch.object(frame, 'Maximize'))
                stack.enter_context(mock.patch.object(
                    frame, 'IsMaximized',
                    side_effect=lambda: state['maximized']))
                stack.enter_context(mock.patch.object(
                    self.MainFrameModule.wx.Display, 'GetFromPoint',
                    return_value=0))
                return stack

            # Opening and closing the maximized window again and again
            # does not change the restore size.  On wxGTK, the first
            # size event after it is shown has the restore size plus the
            # window frame, and the maximized size can arrive before the
            # window state does.
            for _launch in range(3):
                state = {'rect': wx.Rect(5, 5, 640, 480), 'maximized': False}
                with maximize_later(state):
                    frame._restore_geometry()
                    self.assertFalse(state['maximized'])
                    state['rect'] = wx.Rect(30, 40, 972, 769)
                    frame._track_normal_rect(mock.Mock())
                    state['rect'] = wx.Rect(0, 0, 1920, 1080)
                    frame._track_normal_rect(mock.Mock())
                    state['maximized'] = True
                    frame._on_maximize(mock.Mock())
                    frame._save_geometry()
                self.assertEqual((30, 40, 920, 680), tuple(
                    options.get(key) for key in keys[1:5]))
                self.assertTrue(options.get('window_maximized'))

            # Closing the window before it is maximized saves the state
            # it was opened with.
            state = {'rect': wx.Rect(5, 5, 640, 480), 'maximized': False}
            with maximize_later(state):
                frame._restore_geometry()
                state['rect'] = wx.Rect(30, 40, 972, 769)
                frame._track_normal_rect(mock.Mock())
                frame._save_geometry()
            self.assertEqual((30, 40, 920, 680), tuple(
                options.get(key) for key in keys[1:5]))
            self.assertTrue(options.get('window_maximized'))

            # Once the window is maximized, restoring and resizing it
            # changes the restore size again.
            state = {'rect': wx.Rect(5, 5, 640, 480), 'maximized': False}
            with maximize_later(state):
                frame._restore_geometry()
                state.update(rect=wx.Rect(0, 0, 1920, 1080), maximized=True)
                frame._on_maximize(mock.Mock())
                frame._track_normal_rect(mock.Mock())
                state.update(rect=wx.Rect(50, 60, 700, 500), maximized=False)
                frame._track_normal_rect(mock.Mock())
                state.update(rect=wx.Rect(0, 0, 1920, 1080), maximized=True)
                frame._track_normal_rect(mock.Mock())
                frame._save_geometry()
            self.assertEqual((50, 60, 700, 500), tuple(
                options.get(key) for key in keys[1:5]))
            self.assertTrue(options.get('window_maximized'))

            options.set('remember_geometry', False)
            with mock.patch.object(frame, 'SetRect') as set_rect:
                frame._restore_geometry()
            set_rect.assert_not_called()
        finally:
            frame._maximize_pending = False
            for key, value in saved.items():
                if value is None:
                    options.config.remove_option('bleachbit', key)
                else:
                    options.config.set('bleachbit', key, value)

    def test_auto_hide_option(self):
        """'Hide irrelevant cleaners' controls which cleaners are hidden."""
        from bleachbit.GUIwx import LoaderThread
        self._register_fake_cleaner()
        saved = options.get('auto_hide')
        try:
            options.set('auto_hide', True)
            self.assertIn(BROWSER1_ID, LoaderThread._compute_auto_hidden())
            # A cleaner with a checked option is not hidden.
            options.set_tree(BROWSER1_ID, 'cookies', True)
            self.assertNotIn(BROWSER1_ID, LoaderThread._compute_auto_hidden())
            options.set_tree(BROWSER1_ID, 'cookies', False)
            options.set('auto_hide', False)
            self.assertNotIn(BROWSER1_ID, LoaderThread._compute_auto_hidden())
        finally:
            options.set('auto_hide', saved)

    def test_checked_cleaner_is_not_hidden_after_loading(self):
        """An option checked after the loader's check is still shown."""
        frame = self.frame
        saved_hidden = getattr(frame, '_hidden_cleaners', set())
        # Cleanups run last first, so the tree is rebuilt after the
        # fake cleaner is removed.
        self.addCleanup(frame._populate_tree)
        self._register_fake_cleaner()
        try:
            # The loader hid the cleaner, then its option was checked.
            frame._hidden_cleaners = {BROWSER1_ID}
            options.set_tree(BROWSER1_ID, 'cookies', True)
            frame._populate_tree()
            self.assertIsNotNone(frame._tree_model.cleaner_node(BROWSER1_ID))
            self.assertNotIn(BROWSER1_ID, frame._hidden_cleaners)
            self.assertEqual(['cookies'],
                             frame._collect_operations().get(BROWSER1_ID))
            # A cleaner with nothing checked stays hidden.
            options.set_tree(BROWSER1_ID, 'cookies', False)
            frame._hidden_cleaners = {BROWSER1_ID}
            frame._populate_tree()
            self.assertIsNone(frame._tree_model.cleaner_node(BROWSER1_ID))
        finally:
            options.set_tree(BROWSER1_ID, 'cookies', False)
            frame._hidden_cleaners = saved_hidden

    def test_tree_menu_opens_preferences_pages(self):
        """The tree menu opens the Cookies page for cookie options."""
        frame = self.frame
        self._register_fake_cleaner()
        option = self.MainFrameModule._OptionNode(
            BROWSER1_ID, 'cookies', 'Cookies')
        labels = []

        def popup_menu(menu, *_args):
            labels.extend(mi.GetItemLabelText()
                          for mi in menu.GetMenuItems())
            return True

        with mock.patch.object(frame.tree, 'PopupMenu',
                               side_effect=popup_menu):
            frame._show_tree_context_menu(
                frame._tree_model.ObjectToItem(option))
        self.assertIn(
            self.MainFrameModule._('Manage cookies to keep…'), labels)

    def test_languages_page_keep_list(self):
        """Systems with the locale cleaner list language files to keep."""
        prefs = self.PreferencesModule
        langs = {'en_US': 'English', 'es': 'Español'}
        saved = {lang: options.get_language(lang) for lang in langs}
        dialog = None
        try:
            options.set_language('es', False)
            with mock.patch.multiple(prefs, IS_POSIX=True, IS_MAC=False), \
                    mock.patch.object(
                        prefs, 'get_supported_language_code_name_dict',
                        return_value=langs):
                dialog = prefs.PreferencesDialog(self.frame, 'languages')
            panel = dialog.get_page('languages')
            keep = panel._keep_list
            self.assertIsNotNone(keep)
            self.assertEqual(2, keep.GetItemCount())
            self.assertEqual('es', keep.GetTextValue(1, 1))
            self.assertFalse(keep.GetToggleValue(1, 0))
            # Toggling Keep saves the language on OK.
            keep.SetToggleValue(True, 1, 0)
            self.assertFalse(options.get_language('es'))
            dialog.commit()
            self.assertTrue(options.get_language('es'))
        finally:
            if dialog is not None:
                dialog.Destroy()
            for lang, value in saved.items():
                options.set_language(lang, value)

    def test_open_url_names_whole_host(self):
        """The browser confirmation names the host the URL goes to."""
        from bleachbit.GUIwx import Dialogs
        messages = []

        class FakeDialog:
            def __init__(self, _parent, message, *_args):
                messages.append(message)

            def ShowModal(self):  # noqa: N802 - wx API
                return wx.ID_CANCEL

            def Destroy(self):  # noqa: N802 - wx API
                pass

        with mock.patch.object(Dialogs.wx, 'MessageDialog', FakeDialog), \
                mock.patch.object(Dialogs.wx, 'LaunchDefaultBrowser') as launch, \
                mock.patch.object(Dialogs, 'IS_POSIX', False):
            for url, host in (
                    ('https://www2.example.org/help', 'www2.example.org'),
                    ('https://my-site.example.com:8443/', 'my-site.example.com'),
                    ('https://www.bleachbit.org@evil.example/', 'evil.example'),
                    ('HTTP://WWW.Example.org', 'www.example.org')):
                Dialogs.open_url(url)
                self.assertEqual(Dialogs._('Open web browser to %s?') % host,
                                 messages[-1])
            # Cancel does not open the browser.
            launch.assert_not_called()

    def test_long_delete_details(self):
        """Keep exact paths in a bounded, scrollable confirmation."""
        from bleachbit.GUIwx import Dialogs
        self.addCleanup(options.set, 'expert_mode', options.get('expert_mode'))
        self.addCleanup(options.set, 'delete_confirmation',
                        options.get('delete_confirmation'))
        options.set('expert_mode', True)
        options.set('delete_confirmation', True)
        path = '/Users/test/' + 'long-folder/' * 12 + 'Finance & Operations'

        def cancel(dlg):
            self.assertEqual(expected, dlg.details.GetValue())
            self.assertLess(dlg.GetSize().width, dlg.FromDIP(700))
            self.assertLess(dlg.GetSize().height, dlg.FromDIP(480))
            self.assertEqual(wx.ID_CANCEL, dlg.GetDefaultItem().GetId())
            self.assertEqual(wx.ID_CANCEL, dlg.GetEscapeId())
            self.assertTrue(dlg.confirm.GetValue())
            dlg.confirm.SetValue(False)
            return wx.ID_CANCEL

        with mock.patch.object(Dialogs, 'IS_MAC', True), \
                mock.patch.object(Dialogs._DeleteDetailsDialog,
                                  'ShowModal', cancel), \
                mock.patch.object(wx.RichMessageDialog, 'ShowModal',
                                  side_effect=AssertionError):
            for expected in (path, '\n'.join([path] * 80)):
                self.assertFalse(Dialogs.delete_confirmation_dialog(
                    self.frame, True, scope='System - Custom',
                    selection=expected))
                self.assertTrue(options.get('delete_confirmation'))

    def test_confirmation_dialogs(self):
        """Confirmations default to Cancel, which Escape also chooses."""
        from bleachbit.GUIwx import Dialogs
        saved = {key: options.get(key)
                 for key in ('expert_mode', 'delete_confirmation')}
        created = []

        class FakeDialog:
            result = wx.ID_OK
            checked = False

            def __init__(self, _parent, message, caption, style):
                self.message = message
                self.caption = caption
                self.style = style
                self.labels = None
                self.checkbox = None
                created.append(self)

            def SetExtendedMessage(self, message):
                self.extended = message

            def ShowDetailedText(self, message):
                self.details = message

            def SetOKCancelLabels(self, ok, cancel):
                self.labels = (ok, cancel)
                return True

            def ShowCheckBox(self, label, checked=False):
                self.checkbox = (label, checked)

            def IsCheckBoxChecked(self):
                return FakeDialog.checked

            def ShowModal(self):
                return FakeDialog.result

            def Destroy(self):
                pass

        try:
            with mock.patch.object(Dialogs, 'IS_MAC', False), \
                    mock.patch.object(Dialogs.wx, 'RichMessageDialog',
                                      FakeDialog):
                options.set('expert_mode', False)
                self.assertTrue(Dialogs.delete_confirmation_dialog(None, True))
                dlg = created[-1]
                self.assertTrue(dlg.style & wx.CANCEL)
                self.assertTrue(dlg.style & wx.CANCEL_DEFAULT)
                self.assertNotIn('_', dlg.labels[0])
                self.assertIsNone(dlg.checkbox)
                Dialogs.delete_confirmation_dialog(
                    None, True, scope='2 selected', consequences='May sign you out.')
                self.assertIn('2 selected', created[-1].extended)
                self.assertIn('May sign you out.', created[-1].extended)
                many = 'Risky action\n' * 80
                Dialogs.delete_confirmation_dialog(
                    None, False, scope='80 selected', consequences=many)
                self.assertEqual(many, created[-1].details)
                self.assertIn('80 selected', created[-1].extended)
                Dialogs.delete_confirmation_dialog(
                    None, True, scope='5 selected', selection='Firefox - Cache',
                    consequences='May sign you out.')
                self.assertIn('Firefox - Cache', created[-1].extended)
                self.assertIn('May sign you out.', created[-1].extended)
                names = 'Browser - Cache\n' * 80
                Dialogs.delete_confirmation_dialog(
                    None, True, scope='80 selected', selection=names,
                    consequences='May sign you out.')
                self.assertEqual(names, created[-1].details)
                self.assertIn('May sign you out.', created[-1].extended)

                # In expert mode the dialog can turn the confirmation off.
                options.set('expert_mode', True)
                options.set('delete_confirmation', True)
                FakeDialog.result = wx.ID_CANCEL
                self.assertFalse(
                    Dialogs.delete_confirmation_dialog(None, False))
                self.assertEqual(True, created[-1].checkbox[1])
                self.assertTrue(options.get('delete_confirmation'))
                FakeDialog.result = wx.ID_OK
                self.assertTrue(
                    Dialogs.delete_confirmation_dialog(None, False))
                self.assertFalse(options.get('delete_confirmation'))

                FakeDialog.checked = True
                self.assertEqual(
                    (True, True),
                    Dialogs.warning_confirm_dialog(None, 'X', 'Risky'))
                self.assertIsNotNone(created[-1].checkbox)
                self.assertEqual(
                    (True, False),
                    Dialogs.warning_confirm_dialog(None, 'X', 'Risky',
                                                   show_checkbox=False))
                self.assertIsNone(created[-1].checkbox)
                FakeDialog.result = wx.ID_CANCEL
                self.assertEqual(
                    (False, False),
                    Dialogs.warning_confirm_dialog(None, 'X', 'Risky'))
        finally:
            for key, value in saved.items():
                options.set(key, value)
