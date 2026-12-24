"""Reflog through the real main window, its background queue and session history."""
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git
from src.ui.dialogs.command_palette_dialog import CommandPaletteDialog
from src.ui.dialogs.reflog_dialog import RecoverBranchDialog
from src.ui.main_window import MainWindow
from src.utils.config import load_config, save_config


def _window(qtbot, repo, config):
    save_config(config, {"reflog_page_size": 1, "graph_history_limit": 1,
                         "worktree_refresh_interval_ms": 60000})
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    qtbot.wait(15)
    assert not window._action_reflog.isEnabled()
    window.set_repository(repo)
    window.main_view_model().stop_worktree_refresh()
    return window


def _ready(qtbot, main):
    qtbot.waitUntil(lambda: not main.reflog.busy and not main._activity_count, timeout=15000)
    assert not main.reflog.error


def test_reset_in_another_client_then_find_recover_undo_redo(qtbot, committed_repo, tmp_path):
    root = Path(committed_repo.path)
    lost = committed_repo.head_info()[0]
    parent = str(committed_repo.repo.head.peel().parents[0].id)
    committed_repo.close()
    _git(str(root), ["-c", "user.name=Tester", "-c", "user.email=t@example.org",
                     "reset", "--soft", parent])
    (root / "hello.txt").write_bytes(b"edited on top of the staged version\n")
    (root / "local.md").write_bytes(b"untracked\n")
    repo = RepositoryManager(str(root))
    config = tmp_path / "cfg.json"

    def checkout():
        return repo.head_info(), tuple((root / p).read_bytes() for p in (
            ".git/HEAD", ".git/index", ".git/logs/HEAD", "hello.txt", "local.md",
        ))

    original = checkout()
    assert original[0] == (parent, "main")
    window = _window(qtbot, repo, config)
    main = window.main_view_model()
    main.commit_panel_view_model().set_commit_message("Keep my draft")
    vm = main.reflog
    window._action_reflog.trigger()
    _ready(qtbot, main)
    dialog = window._reflog_dialog
    panel = dialog.panel
    assert dialog.isVisible() and vm.selected.old_sha == lost
    assert panel._before.isChecked() and vm.has_more
    panel._more.click()
    _ready(qtbot, main)
    assert len(vm.entries) == 2 and panel._before.isChecked()
    panel._show.click()
    _ready(qtbot, main)
    assert not dialog.isVisible() and main.selected_commit_sha() == lost
    assert main.graph_view_model().navigation_tip == lost
    assert checkout() == original and not main.command_processor().can_undo
    window._reflog_button.click()
    _ready(qtbot, main)
    dialog.resize(1010, 620)
    name = "recover/lost-tip"

    def confirm():
        form = QApplication.activeModalWidget()
        try:
            assert isinstance(form, RecoverBranchDialog)
            assert form._sha.text() == lost
            form._name.setText(name)
            form._confirm.click()
        finally:
            if form and form.isVisible():
                form.reject()

    QTimer.singleShot(0, confirm)
    panel._recover.click()
    assert vm.mutating and not window._action_undo.isEnabled()
    assert window._repo_bar.isEnabled() and not window._terminal.isEnabled()
    assert not window.active_page.session.can_close
    vm.recover_branch(vm.selected, lost, "duplicate")
    dialog.reject()
    assert dialog.isVisible() and not window.close()
    _ready(qtbot, main)
    assert window._repo_bar.isEnabled() and window._terminal.isEnabled()
    assert repo.repo.lookup_branch("duplicate") is None
    assert str(repo.repo.lookup_branch(name).target) == lost
    assert name in panel._status.text() and checkout() == original
    assert f"refs/heads/{name}" in main.branch_panel_view_model().branch_tips()
    assert window._action_undo.isEnabled()
    window._action_undo.trigger()
    _ready(qtbot, main)
    assert repo.repo.lookup_branch(name) is None and checkout() == original
    assert window._action_redo.isEnabled()
    window._action_redo.trigger()
    _ready(qtbot, main)
    assert str(repo.repo.lookup_branch(name).target) == lost
    assert main.commit_panel_view_model().commit_message() == "Keep my draft"
    assert checkout() == original
    assert window.close()
    saved = load_config(config)
    assert saved["reflog_window_size"] == [1010, 620]
    assert all(saved["splitter_sizes"]["reflog"])


def test_reflog_from_palette_branch_tree_graph_and_tab_switch(
    qtbot, committed_repo, linked_worktree, tmp_path,
):
    repo = committed_repo.repo
    repo.references.create("refs/remotes/demo/main", repo.head.target)
    window = _window(qtbot, committed_repo, tmp_path / "cfg.json")
    main = window.main_view_model()

    def select():
        palette = QApplication.activeModalWidget()
        try:
            assert isinstance(palette, CommandPaletteDialog)
            palette._query.setText("reflog")
            assert palette._list.currentItem().text(0) == "Reflog…"
            qtbot.keyClick(palette._query, Qt.Key.Key_Return)
        finally:
            if palette and palette.isVisible():
                palette.reject()

    QTimer.singleShot(0, select)
    window._action_palette.trigger()
    _ready(qtbot, main)
    dialog = window._reflog_dialog
    assert dialog.isVisible() and main.reflog.ref == "HEAD"
    dialog.close()
    left = window._left_panel
    local = left._local_branch_actions("main")
    remote = left._remote_branch_actions("demo/main")
    graph = window._graph_table._build_branch_menu_actions({
        "display": "main", "full_name": "demo/main", "is_remote": True,
    })
    for actions, ref in [(local, "refs/heads/main"), (remote, "refs/remotes/demo/main"),
                         (graph, "refs/remotes/demo/main")]:
        action = next(a for a in actions if a.text() == "View reflog…")
        action.trigger()
        _ready(qtbot, main)
        assert dialog.isVisible() and main.reflog.ref == ref
        if "remotes" in ref:
            assert "server" in dialog.panel._notice.text()
        dialog.close()
    stale = next(a for a in local if a.text() == "View reflog…")
    stale.trigger()
    dialog.panel._filter.setText("query in the first worktree")
    window.set_repository(linked_worktree)
    assert not dialog.isVisible()
    stale.trigger()
    next(a for a in graph if a.text() == "View reflog…").trigger()
    assert not dialog.isVisible()
    sibling = window.main_view_model()
    qtbot.waitUntil(lambda: not sibling.is_busy())
    window._action_reflog.trigger()
    _ready(qtbot, sibling)
    other = window._reflog_dialog
    assert other is not dialog and other.isVisible() and not other.panel._filter.text()
    window.repo_tabs_view_model().set_active_tab(0)
    assert not other.isVisible() and dialog.isVisible()
    assert dialog.panel._filter.text() == "query in the first worktree"
    window.close()
