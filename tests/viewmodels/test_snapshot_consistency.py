"""Cross-panel snapshots and ordering within a single repository binding."""
from collections import Counter
from threading import Event

import pytest
from PySide6.QtCore import QThreadPool
from src.core.repository import RepositoryManager
from src.viewmodels.commands import DiscardFileCommand
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.session_refresh import SnapshotRequest


@pytest.fixture
def session(committed_repo, qtbot, tmp_path):
    vm = MainViewModel(
        async_enabled=True, auto_fetch_enabled=False, config_path=tmp_path / "config.json",
    )
    vm.set_repository(committed_repo)
    vm._worktree_refresh_timer.setInterval(60_000)
    try:
        yield vm
    finally:
        vm.stop_worktree_refresh()
        qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=10000)
        vm.set_repository(None)
        vm.deleteLater()


@pytest.mark.parametrize("synchronous", [False, True])
def test_single_reference_enumeration_per_snapshot(
    committed_repo, monkeypatch, tmp_path, qtbot, synchronous,
):
    calls = Counter()

    def counted(name, read):
        def wrapper(repo):
            calls[name] += 1
            return read(repo)
        return wrapper

    expected = committed_repo.head_info()[0]
    vm = MainViewModel(auto_fetch_enabled=False, config_path=tmp_path / "settings.json")
    for name in ("branches", "tags", "stash_list"):
        getter = getattr(RepositoryManager, name).fget
        monkeypatch.setattr(RepositoryManager, name, property(counted(name, getter)))
    with monkeypatch.context() as patch:
        patch.setattr(RepositoryManager, "head_info", counted("head", RepositoryManager.head_info))
        if synchronous:
            with qtbot.waitSignal(vm.graph_view_model().graph_updated) as signal:
                vm.set_repository(committed_repo)
            assert vm.branch_panel_view_model().head_sha == signal.args[0][0]["sha"] == expected
        else:
            data = SnapshotRequest(committed_repo.path, 10, None).read()
            assert data.branches["head_sha"] == data.rows[0]["sha"] == expected
    assert calls == {"branches": 1, "tags": 1, "stash_list": 1, "head": 1}
    vm.dispose_session()


def test_page_requests_during_full_refresh_are_coalesced(session, qtbot, monkeypatch):
    graph = session.graph_view_model()
    graph.history_limit = 1
    graph.refresh_graph()
    assert graph.truncated_count == 1
    reading, proceed = Event(), Event()
    original = SnapshotRequest.read

    def blocked(request):
        reading.set()
        assert proceed.wait(10)
        return original(request)

    monkeypatch.setattr(SnapshotRequest, "read", blocked)
    session.load_repository_data()
    try:
        qtbot.waitUntil(reading.is_set)
        graph.load_more_commits()
        graph.load_more_commits()
        assert graph.history_limit == 1
    finally:
        proceed.set()
    qtbot.waitUntil(lambda: not session.session_workers_running(), timeout=10000)
    assert graph.history_limit == 2 and graph.truncated_count == 0


def test_poll_observes_new_ref_at_same_oid(committed_repo, session, qtbot):
    repo = committed_repo.repo
    repo.create_branch("next", repo.head.peel())
    repo.set_head("refs/heads/next")
    assert session.branch_panel_view_model().current_branch_name() == "main"
    session.refresh_worktree()
    qtbot.waitUntil(lambda: not session.session_workers_running(), timeout=10000)
    assert session.branch_panel_view_model().current_branch_name() == "next"
    assert session.graph_view_model().current_branch_name() == "next"


@pytest.mark.parametrize("fail", [False, True])
def test_late_page_cannot_restore_discarded_wip(
    session, committed_repo, tmp_git_repo, qtbot, monkeypatch, fail,
):
    (tmp_git_repo / "hello.txt").write_bytes(b"temporary edits\n")
    graph = session.graph_view_model()
    graph.history_limit = 1
    graph.refresh_graph()
    assert graph.truncated_count == 1 and "WIP" in graph._visible_shas
    errors = []
    graph.error_occurred.connect(errors.append)
    execute = DiscardFileCommand.execute
    compute = GraphViewModel._compute_graph
    started, allow_write, ready, allow_page = (Event() for _ in range(4))

    def hold_write(cmd):
        started.set()
        assert allow_write.wait(15)
        return execute(cmd)

    def hold_page(*args, **kwargs):
        result = compute(*args, **kwargs)
        if "raw_status" not in kwargs and not allow_write.is_set():
            ready.set()
            assert allow_page.wait(15)
            if fail:
                raise RuntimeError("stale page failed")
        return result

    monkeypatch.setattr(DiscardFileCommand, "execute", hold_write)
    monkeypatch.setattr(GraphViewModel, "_compute_graph", staticmethod(hold_page))
    pool = QThreadPool.globalInstance()
    previous = pool.maxThreadCount()
    pool.setMaxThreadCount(max(previous, 2))
    try:
        session.discard_file_changes("hello.txt")
        qtbot.waitUntil(started.is_set)
        graph.load_more_commits()
        qtbot.waitUntil(ready.is_set)
        allow_write.set()
        qtbot.waitUntil(lambda: "WIP" not in graph._visible_shas, timeout=10000)
    finally:
        allow_write.set()
        allow_page.set()
        pool.setMaxThreadCount(previous)
    qtbot.waitUntil(lambda: not session.session_workers_running(), timeout=10000)
    assert not committed_repo.get_status()
    assert not session.commit_panel_view_model().file_changes()
    assert "WIP" not in graph._visible_shas and graph.truncated_count == 0
    assert errors == []
