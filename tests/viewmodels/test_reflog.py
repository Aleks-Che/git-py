"""Reflog paging, stale responses, graph navigation and recovery across sessions."""
from pathlib import Path
from threading import Event

import pygit2
import pytest
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git
from src.utils.config import normalize_config, save_config
from src.viewmodels import reflog_viewmodel
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.main_viewmodel import MainViewModel


def _main(repo, config, *, background=False):
    save_config(config, {"reflog_page_size": 1, "graph_history_limit": 1})
    main = MainViewModel(config_path=config, async_enabled=background, auto_fetch_enabled=False)
    main.set_repository(repo)
    main.stop_worktree_refresh()
    return main


def _git_at(repo, *args):
    return _git(repo.path, ["-c", "user.name=Tester", "-c", "user.email=t@example.org",
                            *args]).decode().strip()


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("limit", [2, 500])
def test_reflog_tip_does_not_hide_last_commit(qtbot, committed_repo, background, limit):
    repo = committed_repo.repo
    head = repo.head.peel()
    root = committed_repo.get_all_history()[-1].sha
    tip = head.id
    for i in range(2, limit + 1):
        tip = repo.create_commit(
            "HEAD", head.author, head.committer, f"extra {i}", head.tree_id, [tip],
        )
    _git_at(committed_repo, "reset", "--soft", "HEAD~1")
    assert committed_repo.count_all_history() == limit
    assert committed_repo.count_all_history(extra_tips=[str(tip), str(tip)]) == limit + 1
    graph = GraphViewModel(committed_repo, history_limit=limit, async_enabled=background)
    snapshots = []
    graph.graph_updated.connect(lambda rows: snapshots.append({r["sha"] for r in rows}))
    with qtbot.waitSignal(graph.commit_revealed, timeout=10000):
        graph.reveal_commit(str(tip), include_head=True)
    assert graph.truncated_count == 1
    assert str(tip) in snapshots[-1] and root not in snapshots[-1]
    graph.refresh_graph()
    assert graph.truncated_count == 1
    assert str(tip) in snapshots[-1] and root not in snapshots[-1]
    with qtbot.waitSignal(graph.graph_updated, timeout=10000):
        graph.load_more_commits()
    assert graph.truncated_count == 0
    assert {root, str(tip)} <= snapshots[-1]


def test_refresh_drops_pruned_navigation_tip_from_both_walks(committed_repo):
    rows, error = GraphViewModel._compute_graph(
        committed_repo, history_limit=1, navigation_tip="f" * 40,
    )
    assert error is None
    assert rows[0]["truncated_count"] == 1
    assert rows[0]["sha"] == committed_repo.head_info()[0]


def test_newer_commits_do_not_evict_the_reflog_tip_from_the_next_page(qapp, committed_repo):
    repo = committed_repo.repo
    tip = repo.head.peel()
    _git_at(committed_repo, "reset", "--soft", "HEAD~1")
    graph = GraphViewModel(committed_repo, history_limit=2)
    pages = []
    graph.graph_updated.connect(lambda rows: pages.append({r["sha"] for r in rows}))
    graph.reveal_commit(str(tip.id), include_head=True)
    newer = pygit2.Signature("test", "t@example.org", tip.commit_time + 10, 0)
    for msg in ("newer", "newest"):
        repo.create_commit("HEAD", newer, newer, msg, tip.tree_id, [repo.head.target])
    graph.refresh_graph()
    assert str(tip.id) not in pages[-1] and graph.truncated_count == 2
    graph.load_more_commits()
    assert str(tip.id) in pages[-1] and graph.truncated_count == 0


def test_paging_does_not_splice_logs_or_reuse_an_old_confirmation(qapp, committed_repo, tmp_path):
    repo = committed_repo
    _git_at(repo, "reset", "--soft", "HEAD~1")
    main = _main(repo, tmp_path / "cfg.json")
    errors = []
    main.error_occurred.connect(errors.append)
    vm = main.reflog
    vm.open()
    first = vm.selected
    assert first and first.old_available and vm.has_more, vm.error
    vm.load_more()
    assert len(vm.entries) == 2 and vm.selected is first
    vm.refresh()
    assert vm.selected == first and vm.selected is not first
    vm.recover_branch(first, first.old_sha, "stale")
    assert "selection" in errors[-1] and not repo.repo.lookup_branch("stale")
    vm.recover_branch(vm.selected, "f" * 40, "unrelated")
    assert "unavailable" in errors[-1] and not repo.repo.lookup_branch("unrelated")
    _git_at(repo, "reset", "--soft", first.old_sha)
    vm.load_more()
    assert vm.error and not vm.has_more and vm.entries == (first,)
    assert not main.command_processor().can_undo
    vm.refresh()
    assert vm.selected.sha == first.old_sha and not vm.error


def test_broken_head_log_does_not_hide_other_refs(qapp, committed_repo, tmp_path, monkeypatch):
    main = _main(committed_repo, tmp_path / "cfg.json")
    original = reflog_viewmodel.read_reflog_page

    def broken_head(manager, ref, **kwargs):
        if ref == "HEAD":
            raise GitError("Cannot read HEAD log")
        return original(manager, ref, **kwargs)

    monkeypatch.setattr(reflog_viewmodel, "read_reflog_page", broken_head)
    vm = main.reflog
    vm.open()
    assert vm.error and "refs/heads/main" in vm.refs
    vm.select_ref("refs/heads/main")
    assert not vm.error and vm.selected.sha == committed_repo.head_info()[0]


@pytest.mark.parametrize("event", ["close", "switch", "new-request"])
def test_late_reflog_results_are_ignored(
    qtbot, committed_repo, linked_worktree, tmp_path, monkeypatch, event,
):
    main = _main(committed_repo, tmp_path / "cfg.json", background=True)
    vm = main.reflog
    entered, release = Event(), Event()
    original = reflog_viewmodel._read
    errors = []
    main.error_occurred.connect(errors.append)

    def delayed(path, ref, *args):
        if ref == "HEAD":
            entered.set()
            assert release.wait(10)
            if event == "switch":
                raise GitError("late error from previous worktree")
        return original(path, ref, *args)

    monkeypatch.setattr(reflog_viewmodel, "_read", delayed)
    vm.open()
    try:
        qtbot.waitUntil(entered.is_set)
        assert vm.busy
        if event == "close":
            vm.close()
        else:
            if event == "switch":
                main.set_repository(linked_worktree)
                main.stop_worktree_refresh()
            vm.open("refs/heads/main")
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._loader._workers and not vm.busy)
    assert not errors
    if event == "close":
        assert not vm.refs and not vm.entries and vm.selected is None
    else:
        assert vm.ref == "refs/heads/main" and len(vm.entries) == 1
        assert vm.selected.ref == vm.ref


def test_reveal_and_recover_with_unborn_current_branch(qapp, committed_repo, tmp_path):
    repo = committed_repo
    lost = repo.head_info()[0]
    _git_at(repo, "symbolic-ref", "HEAD", "refs/heads/unborn")
    _git_at(repo, "update-ref", "-d", "refs/heads/main")
    assert repo.repo.head_is_unborn and repo.count_all_history() == 0
    main = _main(repo, tmp_path / "cfg.json")
    vm = main.reflog
    vm.open()
    assert vm.selected and lost in (vm.selected.old_sha, vm.selected.sha)
    vm.reveal_commit(vm.selected, lost)
    assert not vm.busy and main.selected_commit_sha() == lost, vm.error
    vm.recover_branch(vm.selected, lost, "rescued")
    assert not vm.error and repo.repo.head_is_unborn
    assert repo.count_all_history() == 2 and repo.get_all_history()[0].sha == lost


def test_graph_contention_cancel_and_retry(qtbot, committed_repo, tmp_path):
    main = _main(committed_repo, tmp_path / "cfg.json", background=True)
    vm, graph = main.reflog, main.graph_view_model()
    vm.open("refs/heads/main")
    qtbot.waitUntil(lambda: not vm.busy)
    sha = vm.selected.sha
    graph.reveal_commit(sha)
    vm.reveal_commit(vm.selected, sha)
    assert vm.busy and not vm.error
    graph.cancel_reveal()
    assert not vm.busy
    vm.reveal_commit(vm.selected, sha)
    assert vm.busy
    graph.cancel_reveal()
    assert not vm.busy
    vm.reveal_commit(vm.selected, sha)
    qtbot.waitUntil(lambda: not graph._navigation_loader._workers and not vm.busy)
    assert not vm.error and main.selected_commit_sha() == sha


def test_pruned_tip_does_not_break_refresh_or_create_a_branch(qapp, committed_repo, tmp_path):
    repo = committed_repo
    lost = repo.head_info()[0]
    _git_at(repo, "reset", "--soft", "HEAD~1")
    main = _main(repo, tmp_path / "cfg.json")
    vm, graph = main.reflog, main.graph_view_model()
    graphs, errors = [], []
    graph.graph_updated.connect(graphs.append)
    main.error_occurred.connect(errors.append)
    vm.open()
    vm.reveal_commit(vm.selected, lost)
    assert graph.navigation_tip == lost
    rows = {row["sha"]: row for row in graphs[-1]}
    head = repo.head_info()[0]
    assert rows["WIP"]["parents"] == [head]
    assert rows["WIP"]["lane"] == rows[head]["lane"] != rows[lost]["lane"]
    repo.release_handles()
    obj = Path(repo.repo.path, "objects", lost[:2], lost[2:])
    obj.rename(tmp_path / "removed-object")
    graphs.clear()
    main.refresh_state()
    assert graphs and not errors and graph.navigation_tip is None
    assert repo.head_info()[0] in {row["sha"] for row in graphs[-1]}
    vm.recover_branch(vm.selected, lost, "missing")
    assert vm.error and errors == [vm.error] and not repo.repo.lookup_branch("missing")
    assert not main.command_processor().can_undo
    vm.refresh()
    assert not vm.selected.old_available and vm.selected.available


def test_undo_while_reading_recovered_branch_log(qtbot, committed_repo, tmp_path, monkeypatch):
    main = _main(committed_repo, tmp_path / "cfg.json", background=True)
    vm = main.reflog
    vm.open("refs/heads/main")
    qtbot.waitUntil(lambda: not vm.busy)
    vm.recover_branch(vm.selected, vm.selected.sha, "saved")
    qtbot.waitUntil(lambda: not vm.busy, timeout=10000)
    assert not vm.error
    original = reflog_viewmodel._read
    entered, release = Event(), Event()

    def delayed(path, ref, *args):
        result = original(path, ref, *args)
        if ref == "refs/heads/saved":
            entered.set()
            assert release.wait(15)
        return result

    monkeypatch.setattr(reflog_viewmodel, "_read", delayed)
    vm.select_ref("refs/heads/saved")
    try:
        qtbot.waitUntil(entered.is_set)
        main.undo()
        qtbot.waitUntil(lambda: not vm.mutating, timeout=10000)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm.busy and not vm._loader._workers)
    assert not vm.error and vm.ref == "HEAD"
    assert "refs/heads/saved" not in vm.refs
    assert all(entry.ref == "HEAD" for entry in vm.entries)
    assert main.command_processor().can_redo


def test_sha256_detached_restart_keeps_reflog_but_not_undo_stack(qapp, repo256):
    path = str(repo256)
    for msg in ("base", "lost"):
        _git(path, ["commit", "--allow-empty", "-m", msg])
    lost = _git(path, ["rev-parse", "HEAD"]).decode().strip()
    _git(path, ["switch", "--detach"])
    _git(path, ["reset", "--soft", "HEAD~1"])
    _git(path, ["update-ref", "refs/heads/main", "HEAD"])
    config = repo256 / ".git" / "test.json"
    manager = RepositoryManager(path)
    main = _main(manager, config)
    vm = main.reflog
    vm.open()
    assert vm.selected.old_sha == lost and len(lost) == 64
    vm.reveal_commit(vm.selected, lost)
    assert main.selected_commit_sha() == lost, vm.error
    head = (repo256 / ".git" / "HEAD").read_bytes()
    vm.recover_branch(vm.selected, lost, "saved")
    assert not vm.error and main.command_processor().can_undo
    main.set_repository(None)
    manager.close()
    manager = RepositoryManager(path)
    reopened = _main(manager, config)
    reopened.reflog.open()
    assert reopened.reflog.selected.old_sha == lost
    assert not reopened.command_processor().can_undo
    assert _git_at(manager, "rev-parse", "refs/heads/saved") == lost
    assert (Path(path) / ".git" / "HEAD").read_bytes() == head


def test_invalid_layout_and_page_size_are_normalized():
    config = normalize_config({"reflog_page_size": 0, "reflog_window_size": [1, "missing"]})
    assert 1 <= config["reflog_page_size"] <= 500
    assert config["reflog_window_size"] == [980, 600]
