"""Refreshes reuse snapshots instead of repeating worktree scans."""
from pathlib import Path
from threading import get_ident

import pygit2
import pytest
from src.core.repository import RepositoryManager
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.main_viewmodel import MainViewModel


def test_merge_never_estimates_the_tree_diff_in_gui(qtbot, committed_repo, monkeypatch):
    repo = committed_repo.repo
    head = repo.head.peel()
    repo.create_branch("older", head.parents[0])
    vm = MainViewModel(async_enabled=True, auto_fetch_enabled=False)
    vm.set_repository(committed_repo)
    vm.stop_worktree_refresh()
    calls = []
    monkeypatch.setattr(repo, "diff", lambda *args: calls.append(get_ident()))
    try:
        vm.merge_branch("main", target="older", no_ff=True)
        qtbot.waitUntil(lambda: not vm.session_workers_running())
        assert repo.head.peel().parent_ids == [head.parent_ids[0], head.id]
        assert calls == []
    finally:
        vm.dispose_session()


def test_graph_uses_supplied_status_even_when_empty(committed_repo, monkeypatch):
    def unexpected():
        raise AssertionError("Graph must reuse the panel's status snapshot")

    monkeypatch.setattr(committed_repo, "get_raw_status", unexpected)
    rows, error = GraphViewModel._compute_graph(
        committed_repo, other_worktrees=[], raw_status={},
    )
    assert rows and error is None
    assert not any(row["sha"] == "WIP" for row in rows)


@pytest.mark.parametrize("operation", ["open", "fetch", "auto_fetch"])
def test_background_load_reads_each_checkout_once(
    operation, qtbot, committed_repo, linked_worktree, tmp_path, monkeypatch,
):
    bare = tmp_path / "origin.git"
    pygit2.init_repository(str(bare), bare=True)
    remote = committed_repo.repo.remotes.create("origin", str(bare))
    remote.push(["refs/heads/main"])
    for manager in (committed_repo, linked_worktree):
        if operation == "auto_fetch" and manager is committed_repo:
            continue
        (Path(manager.path) / "hello.txt").write_bytes(b"dirty\n")
    vm = MainViewModel(async_enabled=True, config_path=tmp_path / "settings.json")
    vm.set_repository(committed_repo, refresh=False)
    vm.stop_worktree_refresh()
    original = RepositoryManager.get_raw_status
    calls = []
    gui_thread = get_ident()
    errors = []
    vm.error_occurred.connect(errors.append)
    test_root = tmp_path.resolve()

    def read(manager):
        # This class-level spy also sees pollers from unrelated Qt tests.
        # Count every read under this fixture, including duplicate scans.
        path = Path(manager.storage.workdir or manager.storage.path).resolve()
        if path.is_relative_to(test_root):
            calls.append((path, get_ident()))
        return original(manager)

    def unexpected_reload():
        pytest.fail("Opening and fetching must not reread the GUI index")

    monkeypatch.setattr(committed_repo, "refresh_index", unexpected_reload)
    monkeypatch.setattr(RepositoryManager, "get_raw_status", read)
    try:
        if operation == "open":
            vm.load_repository_data()
        elif operation == "fetch":
            vm.fetch_changes("origin")
        else:
            vm._on_auto_fetch_tick()
        assert vm.is_busy()
        qtbot.waitUntil(lambda: not vm._active_workers, timeout=10000)
        assert errors == []
        assert len(calls) == 2
        assert {path for path, _ in calls} == {
            Path(committed_repo.path).resolve(), Path(linked_worktree.path).resolve(),
        }
        assert all(thread != gui_thread for _, thread in calls)
        expected = [] if operation == "auto_fetch" else ["hello.txt"]
        assert vm.commit_panel_view_model().unstaged_paths() == expected
        assert vm.graph_view_model().other_worktrees()[0].count == 1
    finally:
        vm.stop_worktree_refresh()
        qtbot.waitUntil(lambda: not vm._active_workers, timeout=10000)
        vm.deleteLater()
