"""Tests for :class:`src.viewmodels.graph_viewmodel.GraphViewModel`.

The ViewModel is pure logic + Qt signals — no widget is created —
so we drive it with :func:`qtbot.waitSignal` and inspect the
emitted payloads directly. Repositories come from the
``committed_repo`` and ``tmp_git_repo`` fixtures in ``conftest.py``.
"""
from __future__ import annotations

import time
from pathlib import Path

import pygit2
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from src.core.repository import RepositoryManager
from src.viewmodels.graph_viewmodel import GraphViewModel


def _ensure_app() -> None:
    """Make sure a QCoreApplication exists for signal delivery."""
    QApplication.instance() or QApplication([])


# ----- binding / refresh -----------------------------------------------


def test_graph_updated_shares_the_snapshot_with_direct_and_queued_readers(qtbot) -> None:
    vm = GraphViewModel()
    snapshot = [{"sha": "a" * 40, "cells": [{"lane": 0}]}]
    direct, queued = [], []
    vm.graph_updated.connect(direct.append)
    vm.graph_updated.connect(queued.append, Qt.ConnectionType.QueuedConnection)
    vm.graph_updated.emit(snapshot)
    vm.graph_updated.emit([])
    qtbot.waitUntil(lambda: len(queued) == 2)
    assert direct[0] is queued[0] is snapshot
    assert direct[1] is queued[1] and not queued[1]


def test_refresh_with_no_repository_emits_empty_list(qtbot) -> None:
    _ensure_app()
    vm = GraphViewModel()
    with qtbot.waitSignal(vm.graph_updated, timeout=1000) as blocker:
        vm.refresh_graph()
    assert blocker.args[0] == []


def test_refresh_on_empty_repo_emits_empty_list(qtbot, tmp_git_repo: Path) -> None:
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    vm = GraphViewModel(mgr)
    with qtbot.waitSignal(vm.graph_updated, timeout=1000) as blocker:
        vm.refresh_graph()
    assert blocker.args[0] == []


def test_refresh_on_populated_repo_emits_rows_with_expected_keys(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]
    assert len(rows) == 2
    for row in rows:
        for key in (
            "sha", "short_sha", "subject", "author_name", "author_time",
            "parents", "refs", "lane", "color", "row",
        ):
            assert key in row, f"missing key {key!r} in row {row!r}"


def test_set_repository_triggers_refresh(qtbot, tmp_git_repo: Path) -> None:
    _ensure_app()
    vm = GraphViewModel()
    # First call: no repo, should emit empty list.
    with qtbot.waitSignal(vm.graph_updated, timeout=1000) as blocker:
        vm.refresh_graph()
    assert blocker.args[0] == []

    # After binding a populated repo, the next emission must be non-empty.
    mgr = RepositoryManager(str(tmp_git_repo))
    sig = pygit2.Signature("tester", "t@example.com", int(time.time()), 0)
    (tmp_git_repo / "x.txt").write_text("x\n")
    mgr.repo.index.add("x.txt")
    mgr.repo.index.write()
    tree = mgr.repo.index.write_tree()
    mgr.repo.create_commit("refs/heads/main", sig, sig, "first", tree, [])

    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.set_repository(mgr)
    assert len(blocker.args[0]) == 1


def test_set_repository_to_none_clears_graph(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000):
        vm.refresh_graph()
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.set_repository(None)
    assert blocker.args[0] == []


def test_refresh_handles_corrupt_history_quietly(
    qtbot, committed_repo: RepositoryManager, monkeypatch,
) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)

    def _boom(*_args, **_kwargs):
        from src.core.exceptions import GitError
        raise GitError("simulated failure")

    # ``monkeypatch.setattr`` rebinds the function on the instance,
    # so we no longer get the ``self`` auto-injection of a method.
    monkeypatch.setattr(committed_repo, "get_history_window", _boom)
    with qtbot.waitSignal(vm.error_occurred, timeout=1000) as blocker:
        vm.refresh_graph()
    assert "simulated failure" in blocker.args[0]


def test_graph_viewmodel_handles_stash_list_failure(
    qtbot, committed_repo: RepositoryManager, monkeypatch,
) -> None:
    _ensure_app()

    def _boom(_self):
        from src.core.exceptions import GitError
        raise GitError("simulated stash failure")

    monkeypatch.setattr(
        RepositoryManager,
        "stash_list",
        property(_boom),
    )
    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.error_occurred, timeout=1000) as blocker:
        vm.refresh_graph()
    assert blocker.args[0] == "Stash list failed: simulated stash failure"


# ----- select_commit ---------------------------------------------------


def test_select_commit_emits_signal(qtbot) -> None:
    _ensure_app()
    vm = GraphViewModel()
    with qtbot.waitSignal(vm.commit_selected, timeout=1000) as blocker:
        vm.select_commit("a" * 40)
    assert blocker.args[0] == "a" * 40


# ----- get_commit_details ---------------------------------------------


def test_get_commit_details_returns_commit_info(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)
    head_sha = committed_repo.head_commit.sha
    info = vm.get_commit_details(head_sha)
    assert info is not None
    assert info.sha == head_sha
    assert info.message.strip() == "greet the world"


def test_get_commit_details_for_unknown_sha_returns_none(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)
    assert vm.get_commit_details("0" * 40) is None


def test_get_commit_details_with_no_repository_returns_none() -> None:
    _ensure_app()
    vm = GraphViewModel()
    assert vm.get_commit_details("a" * 40) is None


# ----- integration: rows reflect the real repo ------------------------


def test_graph_updated_carries_head_and_branch_label(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]
    head_row = rows[0]  # newest first
    assert "HEAD" in head_row["refs"]
    # Branch names live in ``branch_refs`` now, with their
    # ``is_head`` / ``is_remote`` metadata, so the widget can draw
    # decorations in the left-hand column.
    assert any(b["name"] == "main" and b["is_head"] for b in head_row["branch_refs"])
    # The head commit's first parent must be the previous commit.
    assert rows[1]["sha"] in head_row["parents"]


def test_graph_updated_layout_changes_after_new_commit(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    initial_rows = blocker.args[0]
    assert len(initial_rows) == 2

    # Add a third commit on top of the existing tip. The worktree
    # path is whatever ``committed_repo.path`` resolves to.
    from pathlib import Path
    sig = pygit2.Signature("tester", "t@example.com", int(time.time()), 0)
    worktree = Path(committed_repo.path)
    (worktree / "extra.txt").write_text("extra\n")
    committed_repo.repo.index.add("extra.txt")
    committed_repo.repo.index.write()
    tree = committed_repo.repo.index.write_tree()
    head = committed_repo.repo.head.target
    committed_repo.repo.create_commit(
        "refs/heads/main", sig, sig, "third commit", tree, [head],
    )

    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    new_rows = blocker.args[0]
    assert len(new_rows) == 3
    assert new_rows[0]["subject"] == "third commit"


# ----- WIP node (Stage 3) ---------------------------------------------


def test_wip_node_appears_when_worktree_has_changes(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    """A modified worktree file triggers a synthetic WIP node above HEAD."""
    from pathlib import Path

    _ensure_app()
    (Path(committed_repo.path) / "hello.txt").write_text("hello, modified\n")
    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]
    # WIP node on top, then the existing two commits.
    assert rows[0]["is_uncommitted"] is True
    assert rows[0]["subject"] == "WIP: Uncommitted changes"
    assert rows[0]["parents"] == [rows[1]["sha"]]  # WIP's parent is real HEAD
    assert len(rows) == 3


def test_wip_node_absent_on_clean_worktree(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]
    assert all(not r.get("is_uncommitted", False) for r in rows)


def test_wip_node_on_unborn_head_with_untracked_file(
    qtbot, tmp_git_repo: Path,
) -> None:
    """The very-first-commit case: unborn HEAD + an untracked file."""
    _ensure_app()
    (tmp_git_repo / "first.txt").write_text("hi\n")
    vm = GraphViewModel(RepositoryManager(str(tmp_git_repo)))
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]
    assert len(rows) == 1
    assert rows[0]["is_uncommitted"] is True
    # Unborn HEAD → WIP has no parent commit.
    assert rows[0]["parents"] == []


@pytest.mark.parametrize("bad", ["", "not-a-sha"])
def test_select_commit_emits_whatever_it_is_given(qtbot, bad) -> None:
    """The ViewModel doesn't validate the SHA; the panel does.

    This documents the contract: a click on an unknown commit will
    just produce a ``commit_selected`` signal with the offending
    string. The detail panel turns that into a "no such commit"
    display.
    """
    _ensure_app()
    vm = GraphViewModel()
    with qtbot.waitSignal(vm.commit_selected, timeout=1000) as blocker:
        vm.select_commit(bad)
    assert blocker.args[0] == bad


# ----- stash nodes (Stage 7) -----------------------------------------


def test_stash_nodes_appear_in_graph(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    """Stash entries appear as synthetic nodes above WIP in the graph."""
    _ensure_app()
    from pathlib import Path

    (Path(committed_repo.path) / "hello.txt").write_text("stashed\n")
    from src.core.operations import stash_push

    stash_push(committed_repo, "graph-stash")

    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]
    stash_nodes = [r for r in rows if r.get("kind") == "stash"]
    assert len(stash_nodes) == 1
    assert "Stash @{0}" in stash_nodes[0]["subject"]
    # The stash node carries the real commit OID, not a synthetic SHA.
    assert stash_nodes[0]["short_sha"] is not None
    assert stash_nodes[0]["short_sha"] != "stash@0"


def test_multiple_stash_nodes_appear_in_order(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    """Two stash entries → two synthetic nodes, STASH_1 before STASH_0."""
    _ensure_app()
    from pathlib import Path

    from src.core.operations import stash_push

    (Path(committed_repo.path) / "hello.txt").write_text("first\n")
    stash_push(committed_repo, "first stash")
    (Path(committed_repo.path) / "hello.txt").write_text("second\n")
    stash_push(committed_repo, "second stash")

    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]
    stash_nodes = [r for r in rows if r.get("kind") == "stash"]
    assert len(stash_nodes) == 2
    # Most recent stash (index 0, created second) is at row 0 (top).
    assert "Stash @{0}" in stash_nodes[0]["subject"]
    assert "Stash @{1}" in stash_nodes[1]["subject"]


def test_stash_with_uncommitted_keeps_wip_on_main_lane(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    """With both a stash and uncommitted changes, WIP must be on lane 0.

    Reproduces the bug where a stash on the worktree plus dirty files
    caused the WIP node to land on an offset lane and the stash to
    inherit the main lane.  The expected layout (top → bottom):

      * WIP node on lane 0 (the main line)
      * Stash node on lane 1 (an offset branch off HEAD)
      * HEAD on lane 0
    """
    _ensure_app()
    from pathlib import Path

    from src.core.operations import stash_push

    (Path(committed_repo.path) / "hello.txt").write_text("stashed\n")
    stash_push(committed_repo, "graph-stash")
    # Now make a fresh change so the worktree is dirty again.
    (Path(committed_repo.path) / "hello.txt").write_text("uncommitted\n")

    vm = GraphViewModel(committed_repo)
    with qtbot.waitSignal(vm.graph_updated, timeout=2000) as blocker:
        vm.refresh_graph()
    rows = blocker.args[0]

    wip_rows = [r for r in rows if r.get("is_uncommitted")]
    stash_rows = [r for r in rows if r.get("kind") == "stash"]
    assert len(wip_rows) == 1
    assert len(stash_rows) == 1

    wip = wip_rows[0]
    stash = stash_rows[0]

    assert wip["lane"] == 0, f"WIP must sit on lane 0, got lane {wip['lane']}"
    assert stash["lane"] >= 1, (
        f"Stash must sit on an offset lane (>=1), got lane {stash['lane']}"
    )
    # The WIP node appears above the stash in the rendered output.
    assert rows.index(wip) < rows.index(stash)


# ----- infinite scroll (load_more_commits) -------------------------------


def _make_linear_repo(path: Path, count: int) -> RepositoryManager:
    """A repo with ``count`` linear commits on ``main``."""
    mgr = RepositoryManager(str(path))
    sig = pygit2.Signature("tester", "t@example.com", int(time.time()), 0)
    parents: list = []
    for i in range(count):
        (path / "f.txt").write_text(f"{i}\n")
        mgr.repo.index.add("f.txt")
        mgr.repo.index.write()
        tree = mgr.repo.index.write_tree()
        oid = mgr.repo.create_commit("refs/heads/main", sig, sig, f"c{i}", tree, parents)
        parents = [oid]
    return mgr


def test_load_more_commits_extends_history_one_page_at_a_time(
    qtbot, tmp_git_repo: Path,
) -> None:
    _ensure_app()
    mgr = _make_linear_repo(tmp_git_repo, 25)
    vm = GraphViewModel(history_limit=10)
    vm.set_repository(mgr)
    assert vm.truncated_count == 15

    vm.load_more_commits()
    assert vm.history_limit == 20
    assert vm.truncated_count == 5

    vm.load_more_commits()
    assert vm.history_limit == 30
    assert vm.truncated_count == 0

    # No-op once the full DAG is visible: the window must not grow.
    vm.load_more_commits()
    assert vm.history_limit == 30


def test_load_more_commits_noop_without_repository(qtbot) -> None:
    _ensure_app()
    vm = GraphViewModel(history_limit=10)
    vm.load_more_commits()  # must not raise
    assert vm.history_limit == 10


def test_set_repository_resets_history_window(qtbot, tmp_git_repo: Path) -> None:
    _ensure_app()
    mgr = _make_linear_repo(tmp_git_repo, 25)
    vm = GraphViewModel(history_limit=10)
    vm.set_repository(mgr)
    vm.load_more_commits()
    assert vm.history_limit == 20
    # Re-binding starts a fresh one-page window — the new repo must
    # not inherit the previous session's grown limit.
    vm.set_repository(mgr)
    assert vm.history_limit == 10


def test_load_more_emits_history_loading_signal(qtbot, tmp_git_repo: Path) -> None:
    _ensure_app()
    mgr = _make_linear_repo(tmp_git_repo, 25)
    vm = GraphViewModel(history_limit=10)
    vm.set_repository(mgr)
    states: list[bool] = []
    vm.history_loading_changed.connect(states.append)

    vm.load_more_commits()
    assert states == [True, False]

    vm.load_more_commits()
    assert states == [True, False, True, False]

    # History drained: no page to load, no loading burst.
    vm.load_more_commits()
    assert states == [True, False, True, False]


# ----- async infinite scroll (async_enabled=True) -----------------------


def test_load_more_commits_async_loads_page_off_thread(
    qtbot, tmp_git_repo: Path,
) -> None:
    """With ``async_enabled`` the recompute runs on a worker: the method
    returns immediately (UI thread stays free for the spinner), and the
    new page arrives with the ``graph_updated`` emission."""
    _ensure_app()
    mgr = _make_linear_repo(tmp_git_repo, 25)
    vm = GraphViewModel(history_limit=10, async_enabled=True)
    vm.set_repository(mgr)
    assert vm.truncated_count == 15

    states: list[bool] = []
    vm.history_loading_changed.connect(states.append)
    vm.load_more_commits()
    # The loading burst has started but nothing was delivered yet —
    # a synchronous implementation would have completed by now.
    assert states == [True]

    with qtbot.waitSignal(vm.graph_updated, timeout=5000) as blocker:
        pass
    assert len(blocker.args[0]) == 20
    assert vm.history_limit == 20
    assert vm.truncated_count == 5
    assert states == [True, False]


def test_load_more_commits_async_ignores_reentrant_calls(
    qtbot, tmp_git_repo: Path,
) -> None:
    """The scroll trigger re-fires on every scrollbar tick; while a
    page load is in flight further calls must not grow the window."""
    _ensure_app()
    mgr = _make_linear_repo(tmp_git_repo, 60)
    vm = GraphViewModel(history_limit=10, async_enabled=True)
    vm.set_repository(mgr)

    vm.load_more_commits()
    assert vm.history_limit == 20
    vm.load_more_commits()  # in flight — must be ignored
    assert vm.history_limit == 20

    with qtbot.waitSignal(vm.graph_updated, timeout=5000) as blocker:
        pass
    assert len(blocker.args[0]) == 20

    # Once the page landed, the next request works again.
    vm.load_more_commits()
    assert vm.history_limit == 30
    with qtbot.waitSignal(vm.graph_updated, timeout=5000) as blocker:
        pass
    assert len(blocker.args[0]) == 30


def test_load_more_commits_async_drops_result_after_repo_rebind(
    qtbot, tmp_git_repo: Path,
) -> None:
    """A page-load result computed for the previous binding must not
    overwrite the freshly bound repository's state (mirrors R2.2 C7)."""
    _ensure_app()
    mgr = _make_linear_repo(tmp_git_repo, 25)
    vm = GraphViewModel(history_limit=10, async_enabled=True)
    vm.set_repository(mgr)
    vm.load_more_commits()

    other_path = tmp_git_repo / "other"
    pygit2.init_repository(str(other_path), initial_head="main")
    other = _make_linear_repo(other_path, 3)
    emissions: list[list] = []
    vm.graph_updated.connect(emissions.append)
    vm.set_repository(other)  # rebind while the worker is in flight
    assert vm.truncated_count == 0

    QTest.qWait(300)  # give the stale worker time to deliver its result
    assert [len(rows) for rows in emissions] == [3]
    assert vm.truncated_count == 0
    assert not vm._load_more_in_flight  # noqa: SLF001
