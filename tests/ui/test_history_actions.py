"""History commands shared by the graph, reference tree and command palette."""

import pygit2
import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication
from src.ui.dialogs.branch_compare_dialog import BranchCompareDialog
from src.ui.dialogs.command_palette_dialog import CommandPaletteDialog
from src.ui.dialogs.publish_branch_dialog import PublishBranchDialog
from src.ui.main_window import MainWindow
from src.utils.config import load_config, save_config
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel


@pytest.fixture
def history_window(qtbot, tmp_path, committed_repo):
    repo = committed_repo.repo
    tip = repo.head.peel()
    repo.create_branch("topic", tip.parents[0])
    repo.references.create("refs/remotes/mirror/topic", tip.parents[0].id)
    repo.references.create("refs/remotes/mirror/feature", tip.id)
    repo.references.create("refs/remotes/mirror/HEAD", "refs/remotes/mirror/feature")
    config = tmp_path / "actions.json"
    save_config(config, {"hotkeys": {"command_palette": "Ctrl+J", "find_commits": "Alt+F3"}})
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    qtbot.wait(10)
    window.set_repository(committed_repo)
    window.main_view_model().stop_worktree_refresh()
    return window


def test_branch_tips_include_hidden_duplicates_in_both_load_paths(history_window, committed_repo):
    vm = history_window.main_view_model().branch_panel_view_model()
    assert "mirror/topic" not in {b.name for b in vm.remote_branches()}
    snapshot = vm.branch_tips()
    assert snapshot["refs/heads/topic"] == snapshot["refs/remotes/mirror/topic"]
    assert "refs/remotes/mirror/HEAD" not in snapshot
    other = BranchPanelViewModel()
    other.set_repository(committed_repo, refresh=False)
    other._apply_branch_data(other._compute_branch_data(committed_repo))
    assert other.branch_tips() == snapshot
    other.set_repository(None)
    assert other.branch_tips() == {}


def test_palette_search_keyboard_and_hotkey(qtbot, history_window):
    window = history_window
    assert window._action_find_commits.shortcut().toString() == "Alt+F3"
    seen = []

    def select():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, CommandPaletteDialog)
            dialog._query.setText("unavailable name")
            assert dialog._list.currentItem() is None
            qtbot.keyClick(dialog._query, Qt.Key.Key_Return)
            assert dialog.isVisible()
            dialog._query.clear()
            qtbot.keyClick(dialog._query, Qt.Key.Key_Down)
            assert dialog._list.currentItem().text(0) == "Filter History…"
            dialog._query.setText("COMMIT find")
            seen.append(dialog._list.currentItem().text(1))
            qtbot.keyClick(dialog._query, Qt.Key.Key_Return)
        finally:
            if dialog and dialog.isVisible():
                dialog.reject()

    window._search_bar.clearFocus()
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)
    QTimer.singleShot(20, select)
    qtbot.keyClick(window, Qt.Key.Key_J, Qt.KeyboardModifier.ControlModifier)
    assert seen == ["Alt+F3"]
    qtbot.waitUntil(window._search_bar.hasFocus)


@pytest.mark.parametrize("reason", ["disabled", "target"])
def test_palette_will_not_run_stale_or_disabled_command(qtbot, reason):
    action = QAction("Push to mirror/topic")
    action.setData("old")
    action.setEnabled(reason != "disabled")
    dialog = CommandPaletteDialog([(action, "Open a repository")])
    qtbot.addWidget(dialog)
    dialog.show()
    if reason == "target":
        action.setData("other")
    qtbot.keyClick(dialog._query, Qt.Key.Key_Return)
    assert dialog.chosen is None and dialog.isVisible()
    qtbot.keyClick(dialog._query, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


def test_compare_branches_from_edit_preserves_displayed_tips(qtbot, history_window, committed_repo):
    window = history_window
    repo = committed_repo.repo
    tip = repo.head.peel()
    parent = tip.parents[0].id
    before = repo.index.write_tree()

    def choose():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, BranchCompareDialog)
            assert dialog.choice()[0] == "refs/heads/main"
            dialog._right.setCurrentIndex(dialog._left.currentIndex())
            assert not dialog._compare.isEnabled()
            dialog._right.setCurrentIndex(dialog._right.findData("refs/remotes/mirror/topic"))
            dialog._from_base.setChecked(True)
            repo.references["refs/remotes/mirror/topic"].set_target(tip.id)
            dialog._compare.click()
        finally:
            if dialog and dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(0, choose)
    window._action_compare_branches.trigger()
    vm = window._comparison
    assert vm.first_ref == "refs/heads/main"
    assert vm.right == str(parent)
    qtbot.waitUntil(lambda: not vm.files_busy)
    assert not vm.error and not vm.files
    assert repo.index.write_tree() == before and repo.head.target == tip.id
    assert window._compare_dialog.isVisible()


def test_reference_menus_pin_two_shas_and_reject_a_stale_menu(
    qtbot, history_window, committed_repo,
):
    window = history_window
    repo = committed_repo.repo
    original = repo.head.peel()
    panel = window._left_panel
    local = {a.text(): a for a in panel._local_branch_actions("topic")}
    assert "Compare with current branch" in local
    local["Select for comparison"].trigger()
    vm = window._comparison
    assert vm.first_ref == "refs/heads/topic"
    repo.lookup_branch("topic").set_target(original.id)
    partner = panel._remote_branch_actions("mirror/feature")
    next(a for a in partner if a.text().startswith("Compare with selected")).trigger()
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert (vm.left, vm.right) == (str(original.parent_ids[0]), str(original.id))
    assert "hello, world" in vm.patch
    assert repo.head.shorthand == "main" and repo.head.target == original.id
    dialog = window._compare_dialog
    window.set_repository(None)
    local["Select for comparison"].trigger()
    assert vm.first_sha is None and not dialog.isVisible()
    assert window._comparison is not vm and window._comparison.first_sha is None
    assert all(not a.isEnabled() for a in window._history_actions())


def test_publish_then_find_and_compare_the_new_remote_via_palette(
    qtbot, history_window, committed_repo, tmp_path,
):
    """A newly published remote should immediately be available to both history tools."""
    window = history_window
    vm = window.main_view_model()
    repo = committed_repo.repo
    server = pygit2.init_repository(str(tmp_path / "server"), bare=True, initial_head="main")
    repo.remotes.create("demo", server.path)
    vm.branch_panel_view_model().refresh()
    head = repo.head.peel()
    results = []

    def publish():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, PublishBranchDialog)
            dialog._branch.setText("review/demo")
            dialog._upstream.setChecked(True)
            assert dialog.selection() == ("demo", "review/demo", True)
            dialog.accept()
        finally:
            if dialog and dialog.isVisible():
                dialog.reject()

    def choose_command(text, then=None):
        def find():
            dialog = QApplication.activeModalWidget()
            try:
                assert isinstance(dialog, CommandPaletteDialog)
                dialog._query.setText(text)
                results.append(dialog._list.currentItem().text(0))
                qtbot.keyClick(dialog._query, Qt.Key.Key_Return)
                if then:
                    QTimer.singleShot(0, then)
            finally:
                if dialog and dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, find)
        window._action_palette.trigger()

    with qtbot.waitSignal(vm.branch_published, timeout=10000):
        choose_command("publish", publish)
    assert server.lookup_branch("review/demo").target == head.id
    assert window._action_push.text() == "&Push to demo/review/demo"
    ref = "refs/remotes/demo/review/demo"
    assert vm.branch_panel_view_model().branch_tips()[ref] == str(head.id)
    choose_command("filter history")
    filters = window._search_filters
    assert filters._ref.findText(ref) >= 0
    filters._ref.setCurrentText(ref)
    filters._author.setText("tester@example.com")
    filters._path.setText("hello.txt")
    filters._text.setText("init:")
    filters._limit.setValue(1)
    filters._preset.setEditText("Remote roots")
    filters._save.click()
    with qtbot.waitSignal(window.graph_view_model().search_results_changed):
        filters.accept()
    assert window._search_bar._more.isVisible()
    with qtbot.waitSignal(window.graph_view_model().commit_revealed):
        window._search_bar._more.click()
    assert vm.selected_commit_sha() == str(head.parent_ids[0])
    assert len(window._graph_table._rows) == 2

    def compare():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, BranchCompareDialog)
            dialog._left.setCurrentIndex(dialog._left.findData("refs/heads/topic"))
            dialog._right.setCurrentIndex(dialog._right.findData(ref))
            dialog._compare.click()
        finally:
            if dialog and dialog.isVisible():
                dialog.reject()

    choose_command("compare branches", compare)
    qtbot.waitUntil(lambda: bool(window._comparison.patch))
    assert window._comparison.pair.right_ref == ref
    assert "hello, world" in window._comparison.patch
    assert repo.head.target == head.id and not repo.status()
    assert results == ["Publish Branch…", "Filter History…", "Compare Branches…"]
    window.close()
    config = load_config(tmp_path / "actions.json")
    assert config["history_search_presets"]["Remote roots"]["refs"] == [ref]
    assert config["hotkeys"]["command_palette"] == "Ctrl+J"
