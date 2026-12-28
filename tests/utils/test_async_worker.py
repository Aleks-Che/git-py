"""Worker lifetime during idle polling, command completion and Qt shutdown."""

import gc
import weakref
from threading import get_ident

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool
from shiboken6 import delete
from src.utils.async_worker import AsyncWorker


@pytest.mark.parametrize("fails", [False, True])
def test_pool_releases_workers_and_captured_callbacks_after_delivery(qtbot, fails):
    """Keep the pool alive, as it is for every refresh of an open tab."""
    pool = QThreadPool()
    pool.setMaxThreadCount(1)
    owner = get_ident()
    pending = set()
    events = []

    def work():
        if fails:
            raise ValueError("failed")
        return "done"

    def submit():
        worker = AsyncWorker(work)
        pending.add(worker)
        worker.signals.finished.connect(lambda value: events.append((value, get_ident())))
        worker.signals.failed.connect(lambda exc: events.append((str(exc), get_ident())))

        def finish():
            # MainViewModel command callbacks retain their own worker until delivery.
            pending.remove(worker)
            events.append(("finished", get_ident()))

        worker.signals.lifespan_finished.connect(finish)
        pool.start(worker)
        return weakref.ref(worker), weakref.ref(worker.signals)

    refs = [submit() for _ in range(32)]
    assert pool.waitForDone(5000)
    qtbot.waitUntil(lambda: not pending)
    expected = "failed" if fails else "done"
    assert events == [(expected, owner), ("finished", owner)] * len(refs)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()
    assert all(ref() is None for pair in refs for ref in pair)


@pytest.mark.parametrize("fails", [False, True])
def test_shutdown_while_work_is_running(qapp, fails):
    seen = []

    def work():
        delete(worker.signals)
        seen.append("ran")
        if fails:
            raise RuntimeError("work failed after shutdown")
        return "done"

    worker = AsyncWorker(work)
    worker.signals.started.connect(lambda: seen.append("started"))
    worker.signals.finished.connect(seen.append)
    worker.signals.failed.connect(seen.append)
    worker.signals.lifespan_finished.connect(lambda: seen.append("cleanup"))
    worker.run()
    assert seen == ["started", "ran"]
