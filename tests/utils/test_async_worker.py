"""A pending Git operation may finish after Qt has destroyed its signal source."""

import pytest
from shiboken6 import delete
from src.utils.async_worker import AsyncWorker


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
