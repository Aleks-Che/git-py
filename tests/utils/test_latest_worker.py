"""Reentrant busy listeners must not revive obsolete requests."""
from threading import Event

from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool
from src.utils.latest_worker import LatestWorker


def test_result_sender_survives_early_deferred_delete_pass(qapp):
    loader = LatestWorker()
    done = []
    loader.finished.connect(lambda key, value: done.append((key, value)))
    loader.submit("file", lambda: "preview")
    assert QThreadPool.globalInstance().waitForDone(5000)
    # A deferred-deletion pass can run before queued results reach the UI.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    assert done == [("file", "preview")]
    assert not loader.has_workers and not loader.busy


def test_newer_request_wins_during_busy_notification(qtbot):
    worker = LatestWorker()
    release = Event()
    done = []
    worker.finished.connect(lambda key, value: done.append((key, value)))
    # Occupy both read slots so the new request has to use the pending slot.
    worker.submit(1, lambda: release.wait(5))
    worker.submit(2, lambda: release.wait(5))
    worker.invalidate()

    def replace(busy):
        if busy:
            worker.submit(4, lambda: "current")

    worker.busy_changed.connect(replace)
    try:
        worker.submit(3, lambda: "obsolete")
    finally:
        release.set()
    qtbot.waitUntil(lambda: not worker.busy)
    assert done == [(4, "current")]
