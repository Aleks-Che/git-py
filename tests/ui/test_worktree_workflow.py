"""Worktree navigation and management from a real asynchronous main window."""

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QInputDialog
from src.ui.dialogs.worktree_dialog import AddWorktreeDialog
from src.ui.main_window import MainWindow
from src.utils.config import load_config, save_config


@pytest.fixture
def window(qtbot, tmp_path, committed_repo):
    settings = tmp_path / "worktrees.json"
    save_config(settings, {"worktree_refresh_interval_ms": 60_000})
    app = MainWindow(config_path=settings)
    qtbot.addWidget(app)
    app.show()
    qtbot.waitExposed(app)
    assert not app._action_worktrees.isEnabled()
    app.set_repository(committed_repo)
    assert app._action_worktrees.isEnabled()
    yield app
    main = app.main_view_model()
    qtbot.waitUntil(lambda: not main.is_busy())
    app.close()
    qtbot.waitUntil(lambda: main._worktree_refresh_worker is None)


def _wait(qtbot, window):
    vm = window.main_view_model().worktrees
    qtbot.waitUntil(lambda: not (vm.busy or vm.files_busy or vm.patch_busy), timeout=12_000)
    assert not vm.error


@pytest.mark.parametrize("source", ["branch", "chip", "commit"])
def test_context_add_review_and_explicit_open_reuses_tab(
    qtbot, window, tmp_path, committed_repo, source, monkeypatch,
):
    main = window.main_view_model()
    vm = main.worktrees
    panel = main.commit_panel_view_model()
    panel.set_commit_summary("Draft for main")
    panel.set_commit_description("Details for the first tab")
    branch = "ui/new" if source != "commit" else None
    commit = committed_repo.repo.head.peel()
    if branch:
        committed_repo.repo.create_branch(branch, commit)
        main.branch_panel_view_model().refresh()
    else:
        commit = commit.parents[0]
    target = tmp_path / "Работа c пробелами"
    seen = []

    def submit(form):
        form._path.setText(str(target))
        seen.append(form.choice())
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AddWorktreeDialog, "exec", submit)
    _wait(qtbot, window)
    if source == "branch":
        actions = window._left_panel._local_branch_actions(branch)
    elif source == "chip":
        actions = window._graph_table._build_branch_menu_actions({
            "display": "new", "full_name": branch, "is_remote": False,
            "row_sha": str(commit.id),
        })
    else:
        menu = window._graph_table._build_node_menu(str(commit.id), "commit")
        actions = menu.actions()
    add = next(a for a in actions if a.text().startswith("Add worktree"))
    assert add.isEnabled()
    _wait(qtbot, window)
    assert window._action_worktrees.isEnabled()
    if source == "branch":
        with qtbot.waitSignal(window._left_panel.add_worktree_requested, timeout=1000):
            add.trigger()
    else:
        add.trigger()
    assert window._pending_worktree_add == (branch, str(commit.id))
    _wait(qtbot, window)
    qtbot.waitUntil(lambda: window._pending_worktree_add is None)
    assert seen, (window._worktree_dialog.isVisible(), vm.error, vm.items, main.is_busy())
    _wait(qtbot, window)
    assert seen == [(str(target), branch, str(commit.id))]
    assert vm.selected.sha == str(commit.id) and Path(vm.selected.path) == target
    assert not vm.selected.is_current and vm.selected.clean
    assert main.repository_manager() is committed_repo
    tabs = window.repo_tabs_view_model()
    assert tabs.count == 1
    dialog = window._worktree_dialog
    assert dialog.isVisible() and dialog._open.isEnabled()
    dialog._open.click()
    _wait(qtbot, window)
    assert not dialog.isVisible()
    assert tabs.count == 2 and Path(tabs.active_path) == target
    linked = window.main_view_model()
    assert linked is not main and Path(linked.repository_manager().path) == target
    linked_panel = linked.commit_panel_view_model()
    assert not linked_panel.commit_message()
    linked_panel.set_commit_summary("Draft for worktree")
    tabs.set_active_tab(0)
    _wait(qtbot, window)
    assert panel.commit_summary() == "Draft for main"
    assert panel.commit_description() == "Details for the first tab"
    window._action_worktrees.trigger()
    _wait(qtbot, window)
    vm.select_worktree(next(i for i, row in enumerate(vm.items) if not row.is_main))
    assert dialog._open.text() == "Switch to tab"
    assert not dialog._remove.isEnabled()
    assert "tab" in dialog._remove.toolTip()
    dialog._open.click()
    _wait(qtbot, window)
    assert tabs.count == 2 and window.main_view_model() is linked
    assert Path(linked.repository_manager().path) == target
    assert linked_panel.commit_summary() == "Draft for worktree"
    assert not linked_panel.commit_description()
    tabs.remove_tab(1)
    _wait(qtbot, window)
    tabs.add_tab(str(target))
    _wait(qtbot, window)
    assert window.main_view_model() is not linked
    assert not window.main_view_model().commit_panel_view_model().commit_message()


def test_sidebar_focus_preview_without_switching_and_saved_layout(
    qtbot, committed_repo, linked_worktree, window, tmp_path,
):
    root = Path(linked_worktree.path)
    (root / "hello.txt").write_bytes(b"edited in another checkout\n")
    main = window.main_view_model()
    main.graph_view_model().refresh_graph()
    other = main.graph_view_model().other_worktrees()[0]
    left = window._left_panel
    group = left._group_worktrees
    assert not main.worktrees.items
    group.setExpanded(True)
    _wait(qtbot, window)
    assert group.childCount() == 3
    item = next(group.child(i) for i in range(3) if "1 changed" in group.child(i).text(0))
    assert other.branch in item.text(0)
    pos = left.visualItemRect(item).center()
    qtbot.mouseClick(left.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    assert main.selected_commit_sha() == other.node_id
    main.set_selected_commit(None)
    main.worktrees.focus(other.path)
    assert main.selected_commit_sha() == other.node_id
    before = [(Path(m.repo.path) / "index").read_bytes() for m in (committed_repo, linked_worktree)]
    window._right_panel._preview_worktree_button.click()
    _wait(qtbot, window)
    dialog = window._worktree_dialog
    assert dialog.isVisible() and "+edited in another checkout" in dialog._diff.toPlainText()
    assert Path(main.worktrees.selected.path) == root and not dialog._remove.isEnabled()
    assert main.repository_manager() is committed_repo
    assert window.repo_tabs_view_model().count == 1
    assert before == [
        (Path(m.repo.path) / "index").read_bytes() for m in (committed_repo, linked_worktree)
    ]
    dialog.resize(924, 584)
    dialog.reject()
    assert not main.worktrees.patch and not main.worktrees.files
    window.close()
    saved = load_config(tmp_path / "worktrees.json")
    assert saved["worktree_window_size"] == [924, 584]
    for key in ("worktree", "worktree_vertical"):
        assert all(size > 0 for size in saved["splitter_sizes"][key])


def test_new_branch_and_checkout_have_independent_undo(
    qtbot, window, tmp_path, committed_repo, monkeypatch,
):
    main = window.main_view_model()
    target = tmp_path / "hotfix"
    sha = str(committed_repo.repo.head.peel().parents[0].id)
    window._action_worktrees.trigger()
    _wait(qtbot, window)
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("fix/cost", True))

    def create_then_add(form):
        form._new_branch.click()
        _wait(qtbot, window)
        assert form._checkout.currentData() == "fix/cost"
        assert form._confirm.isEnabled()
        assert form._sha.text() == sha and form._sha.isReadOnly()
        assert not target.exists()
        form._path.setText(str(target))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AddWorktreeDialog, "exec", create_then_add)
    window._worktree_dialog.show_add(sha=sha)
    _wait(qtbot, window)
    assert target.is_dir() and main.worktrees.selected.branch == "fix/cost"
    assert committed_repo.repo.head.shorthand == "main"
    window._worktree_dialog.reject()
    window._action_undo.trigger()
    _wait(qtbot, window)
    assert not target.exists()
    assert str(committed_repo.repo.branches.local["fix/cost"].target) == sha
    window._action_undo.trigger()
    _wait(qtbot, window)
    assert "fix/cost" not in committed_repo.repo.branches.local
    assert committed_repo.repo.head.shorthand == "main"


def test_real_shell_exit_restores_safe_remove(
    qtbot, window, linked_worktree,
):
    main = window.main_view_model()
    window._show_worktrees(linked_worktree.path)
    _wait(qtbot, window)
    dialog = window._worktree_dialog
    assert dialog._remove.isEnabled()
    shell = window._terminal
    shell._start_shell(main.repository_manager().path)
    try:
        assert not dialog._remove.isEnabled()
        assert "shell" in dialog._remove.toolTip()
    finally:
        shell._stop_shell()
    qtbot.waitUntil(dialog._remove.isEnabled)
    dialog.reject()
