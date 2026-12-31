"""Tests for :class:`src.ui.widgets.graph_panel.GraphTableWidget`.

Covers the GitKraken-style infinite scroll: scrolling to the bottom
of the loaded history (or clicking the "Load more" link in the
truncation label) asks the GraphViewModel for the next page.
"""
from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pygit2
import pytest
from PySide6.QtCore import Qt
from src.core.remote.repository import RemoteRepositoryManager
from src.core.repository import RepositoryManager
from src.ui.widgets.graph_panel import GraphTableWidget
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.remote_repository_viewmodel import RemoteSnapshot, _RemoteGraphViewModel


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


def _make_panel(
    qtbot, tmp_git_repo: Path, count: int = 25,
) -> tuple[GraphTableWidget, GraphViewModel]:
    mgr = _make_linear_repo(tmp_git_repo, count)
    vm = GraphViewModel(history_limit=10)
    panel = GraphTableWidget(vm)
    qtbot.addWidget(panel)
    panel.resize(400, 200)
    panel.show()
    vm.set_repository(mgr)
    return panel, vm


def test_parent_outside_window_reveals_commit_and_returns_to_head(qtbot, tmp_git_repo):
    manager = _make_linear_repo(tmp_git_repo, 6)
    graph = GraphViewModel(manager, history_limit=2)
    table = GraphTableWidget(graph)
    qtbot.addWidget(table)
    table.resize(780, 410)
    table.show()
    graph.commit_revealed.connect(table.set_selected_sha)
    graph.refresh_graph()
    head, second = table._rows
    assert head["head_sha"] == head["sha"]
    table.set_selected_sha(second["sha"])
    target = second["parents"][0]
    assert target not in table._row_indices
    with qtbot.waitSignal(graph.commit_revealed) as signal:
        table._footer.parent_buttons[0].click()
    assert signal.args == [target]
    assert table.selected_sha() == target and target in table._row_indices
    table._footer.head.click()
    assert table.selected_sha() == head["sha"]


def test_divider_reuses_measurements_until_content_or_font_changes(qtbot, monkeypatch):
    vm = GraphViewModel()
    panel = GraphTableWidget(vm)
    qtbot.addWidget(panel)
    panel.resize(900, 400)
    measure = MagicMock(wraps=panel._measure_columns)
    monkeypatch.setattr(panel, "_measure_columns", measure)
    vm.graph_updated.emit([{"commit": {"subject": "wide " * 200}}])
    assert panel._h_scrollbars[2].maximum() > 0
    for x in range(165, 190):
        panel._move_divider(0, x)
    assert measure.call_count == 1
    vm.graph_updated.emit([{"commit": {"subject": "short"}}])
    assert measure.call_count == 2
    assert panel._h_scrollbars[2].maximum() == 0
    assert set(panel._subject_widths) == {"short"}
    font = panel.font()
    font.setPixelSize(36)
    panel.setFont(font)
    panel._update_scrollbar()
    assert measure.call_count == 3
    assert panel._subject_widths["short"] == panel.fontMetrics().horizontalAdvance("short")


def test_scroll_to_bottom_loads_next_page(qtbot, tmp_git_repo: Path) -> None:
    panel, vm = _make_panel(qtbot, tmp_git_repo)
    assert len(panel._rows) == 10

    panel._scrollbar.setValue(panel._scrollbar.maximum())

    assert vm.history_limit == 20
    assert len(panel._rows) == 20


def test_reflog_count_excludes_wip_and_menu_uses_snapshot(
    qtbot, tmp_git_repo: Path, monkeypatch,
) -> None:
    manager = _make_linear_repo(tmp_git_repo, 3)
    tip = manager.repo.head.target
    head = manager.repo.head.peel().parent_ids[0]
    manager.repo.reset(head, pygit2.GIT_RESET_SOFT)
    graph = GraphViewModel(manager, history_limit=2)
    panel = GraphTableWidget(graph)
    qtbot.addWidget(panel)
    panel.resize(1100, 400)
    panel.show()
    graph.reveal_commit(str(tip), include_head=True)
    assert len(panel._rows) == 3  # WIP and two real commits
    assert panel._truncation_label.toolTip() == "Showing 2 of 3 commits"
    panel._truncation_label.linkActivated.emit("load-more")
    assert len(panel._rows) == 4 and panel._truncation_label.isHidden()

    def no_git(*args):
        pytest.fail("A context menu must only use the graph snapshot")

    monkeypatch.setattr(manager, "head_info", no_git)
    monkeypatch.setattr(manager, "can_revert_commit", no_git)
    monkeypatch.setattr(graph, "repository", no_git)
    menu = panel._build_node_menu(str(tip), "commit")
    assert next(a for a in menu.actions() if a.text() == "Revert commit").isEnabled()
    actions = panel._build_branch_menu_actions(
        {"display": "feature", "full_name": "feature", "is_remote": False},
    )
    assert "Merge feature into main" in [a.text() for a in actions]


@pytest.mark.parametrize("ssh", [False, True])
def test_compact_graph_scroll_and_branch_hit(qtbot, committed_repo, ssh):
    repo = committed_repo.repo
    head = repo.head.peel()
    for i in range(32):
        repo.create_commit(
            f"refs/heads/f{i}", head.author, head.committer, f"feature {i}",
            head.tree_id, head.parent_ids,
        )
    graph = _RemoteGraphViewModel() if ssh else GraphViewModel(committed_repo)
    panel = GraphTableWidget(graph)
    qtbot.addWidget(panel)
    panel.resize(800, 420)
    panel.show()
    if ssh:
        remote = MagicMock(spec=RemoteRepositoryManager)
        remote.get_all_history.return_value = committed_repo.get_all_history()
        remote.head_info.return_value = committed_repo.head_info()
        remote.branches = committed_repo.branches
        remote.tags, remote.stash_list = [], []
        remote.get_status.return_value = []
        rows, error = GraphViewModel._compute_graph(remote)
        assert error is None
        graph.apply(RemoteSnapshot(
            remote, rows, {"local_branches": remote.branches}, {}, remote.head_info(),
            "", len(rows), 500,
        ))
    else:
        graph.refresh_graph()

    assert panel._rows[0]["max_lane"] == 32
    assert len(panel._rows[0]["cells"]) == 1
    bar = panel._h_scrollbars[1]
    assert bar.maximum() > 0
    far = next(row for row in panel._rows if row["lane"] == 32)
    graph.scroll_to_commit_requested.emit(far["sha"])
    assert bar.value() > 0
    name = far["branch_refs"][0]["name"]
    key = (far["sha"], name)
    qtbot.waitUntil(lambda: key in panel._branch_chip_rects)
    center = panel._branch_chip_rects[key]["rect"].center()
    pos = center.toPoint() if hasattr(center, "toPoint") else center
    with qtbot.waitSignal(panel.checkout_branch_requested) as emitted:
        qtbot.mouseDClick(panel, Qt.LeftButton, pos=pos)
    assert emitted.args == [name]


def test_scroll_away_from_bottom_does_not_load(qtbot, tmp_git_repo: Path) -> None:
    panel, vm = _make_panel(qtbot, tmp_git_repo)

    panel._scrollbar.setValue(0)

    assert vm.history_limit == 10
    assert len(panel._rows) == 10


def test_truncation_label_link_loads_next_page(qtbot, tmp_git_repo: Path) -> None:
    panel, vm = _make_panel(qtbot, tmp_git_repo)

    panel._truncation_label.linkActivated.emit("load-more")

    assert vm.history_limit == 20
    assert len(panel._rows) == 20


def test_scroll_to_bottom_stops_at_full_history(qtbot, tmp_git_repo: Path) -> None:
    panel, vm = _make_panel(qtbot, tmp_git_repo)

    # Drain the history page by page.
    for _ in range(3):
        panel._scrollbar.setValue(panel._scrollbar.maximum())

    assert vm.truncated_count == 0
    assert len(panel._rows) == 25
    # Once the full DAG is visible the window must not grow anymore.
    limit = vm.history_limit
    panel._scrollbar.setValue(panel._scrollbar.maximum())
    assert vm.history_limit == limit


def test_branch_overflow_measures_collapsed_row(qtbot, tmp_git_repo: Path) -> None:
    """Multi-branch rows render as ONE collapsed chip (+ ▼ badge);
    the hidden siblings live only in the hover popup.  The column
    overflow must be measured against that single chip — summing all
    ref names produced a phantom scrollbar wider than anything on
    screen (kilocode ``232d7f2c``, 3 long remote names).
    """
    from src.ui.widgets.graph_panel import _branch_display_name

    panel, _vm = _make_panel(qtbot, tmp_git_repo)
    refs = [
        {
            "name": "origin/convoy/research-only-audit-of-kilocode-prs-1176/e083/head",
            "is_remote": True,
            "is_head": False,
        },
        {
            "name": "origin/another-pretty-long-remote-branch-name-for-testing",
            "is_remote": True,
            "is_head": False,
        },
        {"name": "main", "is_remote": False, "is_head": False},
    ]
    fm = panel.fontMetrics()
    measured = panel._measure_branch_row(refs, fm)
    all_names_w = sum(fm.horizontalAdvance(_branch_display_name(b)) for b in refs)
    # One chip plus the collapse badge is dramatically narrower than
    # the full stack of names.
    assert 0 < measured < all_names_w // 2
