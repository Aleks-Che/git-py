"""Callable for long-running Git operations on a Qt thread pool.

Per ``docs/architecture/DEVELOPMENT_RULES.md`` (section 3), network or long-running
ops (push, pull, fetch, clone, rebase, large merges) MUST run off the
UI thread. Callers wire up the worker's signals to update the UI on
completion; the work callable itself must not touch widgets.

The ``failed`` signal carries the **exception object** raised by the
work callable, so the UI can route on the actual type
(``MergeConflictError`` vs generic ``GitError`` vs ``AuthError``)
rather than guessing from a stringified message (R2.2 C7/M8/M25).

Pass the Python callable to ``QThreadPool.start``. Qt owns a short-lived
runnable for the call, while the ViewModel owns the worker through delivery
of its queued signals. With a non-auto-deleting QRunnable, PySide6 keeps a
reference in the pool for every completed job, including each idle poll.

Usage::

    worker = AsyncWorker(some_long_call, arg1, kw=value)
    worker.signals.finished.connect(on_done)
    worker.signals.failed.connect(on_error)
    worker.signals.lifespan_finished.connect(on_cleanup)  # no payload
    QThreadPool.globalInstance().start(worker)
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QCoreApplication, QMetaObject, QObject, Qt, QThread, Signal
from shiboken6 import isValid


class _WorkerSignals(QObject):
    """Signals that must originate from a :class:`QObject` parent.

    ``started`` and the no-payload ``lifespan_finished`` fire from
    the worker thread; ``finished`` and ``failed`` carry payloads
    and are also delivered to the UI thread via Qt's queued
    connections.  All four live on the same :class:`QObject` so they
    share one set of cross-thread metadata.
    """

    started = Signal()
    finished = Signal(object)  # carries the result of fn(...)
    failed = Signal(object)    # carries the exception object raised by fn
    lifespan_finished = Signal()  # unconditional lifecycle hook (no payload)


class AsyncWorker:
    """Run ``fn(*args, **kwargs)`` once in the caller's chosen thread pool."""

    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        # A fast UI can release the last application reference while the pool
        # is still returning from emit(). Keep destruction on the owner thread.
        app = QCoreApplication.instance()
        parent = app if app is not None and app.thread() == QThread.currentThread() else None
        self.signals = _WorkerSignals(parent)

    def run(self) -> None:
        """Execute ``fn`` on a worker thread, surfacing results via signals."""
        # During QApplication shutdown Qt can delete the signal source while
        # the Python callable is still completing on the thread pool.
        if isValid(self.signals):
            self.signals.started.emit()
        try:
            result = self._fn(*self._args, **self._kwargs)
        except Exception as exc:  # noqa: BLE001 - boundary; UI routes by type
            # Carry the exception object itself (not ``str(exc)``)
            # so the slot can detect the actual class.
            if isValid(self.signals):
                self.signals.failed.emit(exc)
        else:
            if isValid(self.signals):
                self.signals.finished.emit(result)
        finally:
            # Unconditional lifecycle hook — separate from
            # :attr:`finished` so cleanup logic does not depend on
            # the caller's argument shape.
            if isValid(self.signals):
                self.signals.lifespan_finished.emit()
            # Queue disposal only after *all* callbacks have been posted. A
            # direct deleteLater() can invalidate sender() before delivery.
            # Deleting the source releases callbacks that capture this worker.
            if isValid(self.signals):
                QMetaObject.invokeMethod(
                    self.signals, "deleteLater", Qt.ConnectionType.QueuedConnection,
                )

    __call__ = run
