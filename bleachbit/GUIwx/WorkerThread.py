# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""
Threaded adapter for :class:`bleachbit.Worker.Worker`.

``Worker.run()`` is a generator.  The GTK front-end pumps it on the
GLib idle loop; the CLI pumps it in a tight loop.  The wx front-end
runs it on a background thread and marshals UI callbacks onto the
wx main thread via :func:`wx.CallAfter`.

The interface that :class:`bleachbit.Worker.Worker` expects on its
``ui`` argument is:

* ``append_text(msg, tag=None)``
* ``update_progress_bar(value)`` where ``value`` is a ``float`` fraction
  or a ``str`` status message
* ``update_total_size(size)``
* ``update_item_size(op, opid, size)``
* ``worker_done(worker, really_delete)``

:class:`WxUIProxy` implements these methods and forwards them to an
arbitrary target object on the main thread.
"""

# pylint: disable=duplicate-code

from collections import deque
import logging
import threading

import wx

from bleachbit import Worker
from bleachbit.GUIwx.Results import Results

logger = logging.getLogger(__name__)


class WxUIProxy:
    """Thread-safe, batching proxy for Worker UI callbacks.

    File details stay on the worker until completion. Progress, errors,
    and summaries are appended to an in-memory queue, and at most
    one flush is scheduled via ``wx.CallAfter`` at a time.  The flush
    drains the queue in capped chunks so the main thread can repaint
    between chunks; if there are still queued events after a chunk, a
    follow-up flush is scheduled.

    If the ``target`` exposes ``begin_batch()`` / ``end_batch()``, they
    are called around each chunk; :class:`MainFrame` uses them to
    :meth:`wx.Window.Freeze` / :meth:`wx.Window.Thaw` the heavy widgets
    so rapid ``AppendText`` calls do not trigger a
    re-layout per item.
    """

    _FORWARDED = (
        'append_text',
        'append_messages',
        'update_progress_bar',
        'update_total_size',
        'update_item_size',
        'worker_done',
        'worker_failed',
    )

    # Yield to the main loop even during a burst of errors.
    _CHUNK_SIZE = 1000

    def __init__(self, target):
        self._target = target
        self._queue = deque()
        self._lock = threading.Lock()
        self._scheduled = False
        self._errors = []

    @property
    def errors(self):
        """Return a copy of the list of errors recorded during flushes."""
        with self._lock:
            return list(self._errors)

    def detach(self):
        """Discard pending callbacks before the main window is destroyed."""
        with self._lock:
            self._target = None
            self._queue.clear()

    def __getattr__(self, name):
        if name not in self._FORWARDED:
            raise AttributeError(name)

        def _enqueue(*args, **kwargs):
            with self._lock:
                if self._target is None:
                    return
                if name == 'append_messages' and self._queue:
                    # Extend only the last undelivered batch, preserving
                    # order relative to progress and final totals.
                    previous, values, _ = self._queue[-1]
                    if previous == name:
                        values[0].extend(args[0])
                        return
                self._queue.append((name, args, kwargs))
                if self._scheduled:
                    return
                self._scheduled = True
            # Schedule outside the lock to avoid any chance of deadlock
            # with a main-thread path that tries to acquire _lock.
            wx.CallAfter(self._flush)
        return _enqueue

    def _flush(self):
        """Drain up to ``_CHUNK_SIZE`` queued events on the main thread."""
        with self._lock:
            count = min(len(self._queue), self._CHUNK_SIZE)
            chunk = [self._queue.popleft() for _ in range(count)]
            more = bool(self._queue)
            # Keep _scheduled True across the re-schedule so no other
            # thread posts a duplicate CallAfter in between.
            self._scheduled = more

        target = self._target
        begin = getattr(target, 'begin_batch', None)
        end = getattr(target, 'end_batch', None)
        if begin is not None:
            try:
                begin()
            except Exception:  # pylint: disable=broad-except
                logger.exception('begin_batch failed')
        try:
            for name, args, kwargs in chunk:
                try:
                    getattr(target, name)(*args, **kwargs)
                except Exception:  # pylint: disable=broad-except
                    logger.exception('UI callback %s failed', name)
                    with self._lock:
                        self._errors.append((name, args, kwargs))
        finally:
            if end is not None:
                try:
                    end()
                except Exception:  # pylint: disable=broad-except
                    logger.exception('end_batch failed')

        if more:
            # Re-schedule via the timer queue (``CallLater``) rather
            # than pushing another pending-event (``CallAfter``).  Back-
            # to-back ``CallAfter`` re-schedules run without returning
            # to the main loop's idle phase, which starves paint and
            # timer events and makes the window appear frozen during a
            # large burst.  Use a positive delay because wxOSX rejects
            # zero-length timers and would leave the queue stranded.
            wx.CallLater(1, self._flush)


class WorkerThread(threading.Thread):
    """Run a :class:`bleachbit.Worker.Worker` generator on a thread."""

    def __init__(self, ui_target, really_delete, operations):
        super().__init__(name='BleachBitWorker', daemon=True)
        self._ui_proxy = WxUIProxy(ui_target)
        # Validate settings before the frame switches to its busy state.
        self.results = Results()
        self.worker = Worker.Worker(self._ui_proxy, really_delete, operations,
                                    result_callback=self.results.append)

    def log_message(self, message, tag):
        """Batch worker diagnostics, which can occur once per file."""
        self._ui_proxy.append_messages([(message, tag)])

    def abort(self):
        """Request the worker to stop at the next safe point."""
        self.worker.abort()

    def shutdown(self):
        """Stop delivery even if the worker has just left its final batch."""
        self._ui_proxy.detach()
        if self.is_alive():
            self.abort()
            self.join(timeout=5.0)

    @property
    def ui_errors(self):
        """Return UI callback errors recorded by the proxy."""
        return self._ui_proxy.errors

    def run(self):  # noqa: D401 - threading.Thread API
        try:
            # Worker handles abort and still sends the final worker_done.
            for _ in self.worker.run():
                pass
        except Exception as exc:
            logger.exception('Worker raised unexpectedly')
            self._ui_proxy.worker_failed(str(exc))
