"""Submodule workflows in the main window, using real local repositories and dialogs."""
from pathlib import Path

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication
from src.core import submodule_operations
from src.core.repository import RepositoryManager
from src.ui.dialogs.command_palette_dialog import CommandPaletteDialog
from src.ui.main_window import MainWindow
from src.ui.widgets.submodule_panel import ReviewSubmoduleDialog
from src.utils.config import load_config


def _idle(qtbot, window):
    main = window.main_view_model()
    child = window._submodule_comparison
    qtbot.waitUntil(
        lambda: not main.submodules.busy and not main._activity_count
        and not child.files_busy and not child.patch_busy,
        timeout=45000,
    )


def _show(qtbot, root, config):
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    qtbot.wait(15)
    main = window.main_view_model()
    errors = []
    main.error_occurred.connect(errors.append)
    window.set_repository(RepositoryManager(str(root)))
    main.stop_worktree_refresh()
    _idle(qtbot, window)
    return window, main, errors


def _confirm(qtbot, window, button):
    def accept():
        review = QApplication.activeModalWidget()
        try:
            assert isinstance(review, ReviewSubmoduleDialog)
            review._confirm.click()
        finally:
            if review and review.isVisible():
                review.reject()

    assert button.isEnabled()
    QTimer.singleShot(0, accept)
    button.click()
    assert window.main_view_model().submodules.mutating
    assert window._busy_spinner.isVisible()
    assert window._repo_bar.isEnabled() and not window._terminal.isEnabled()
    assert not window.active_page.session.can_close
    assert not window.close() and not window._action_submodules.isEnabled()
    window._submodule_dialog.reject()
    assert window._submodule_dialog.isVisible()
    _idle(qtbot, window)
    assert window._repo_bar.isEnabled() and window._terminal.isEnabled()


def test_palette_init_pinned_update_open_child_tab_and_reuse(
    qtbot, submodule_history, tmp_path, monkeypatch,
):
    root, git, _, first, second = submodule_history
    monkeypatch.setattr(submodule_operations, "_ALLOW_FILE_TRANSPORT", True)
    cfg = tmp_path / "cfg.json"
    window, main, errors = _show(qtbot, root, cfg)
    tabs = window.repo_tabs_view_model()
    parent = git("rev-parse", "HEAD")
    main.commit_panel_view_model().set_commit_summary("For the parent")

    def choose():
        palette = QApplication.activeModalWidget()
        try:
            assert isinstance(palette, CommandPaletteDialog)
            palette._query.setText("submodules")
            assert palette._list.currentItem().text(0) == "Submodules…"
            qtbot.keyClick(palette._query, Qt.Key.Key_Return)
        finally:
            if palette and palette.isVisible():
                palette.reject()

    QTimer.singleShot(0, choose)
    window._action_palette.trigger()
    _idle(qtbot, window)
    dialog = window._submodule_dialog
    dialog.resize(1012, 615)
    panel = dialog.panel
    assert dialog.isVisible() and panel._index.text() == first
    _confirm(qtbot, window, panel._init)
    assert not panel._init.isEnabled() and not panel._open.isEnabled()
    _confirm(qtbot, window, panel._update)
    assert panel._child.text() == first and first != second and panel._open.isEnabled()
    assert not main.command_processor().can_undo and not main.command_processor().can_redo
    assert not errors, errors
    panel._open.click()
    qtbot.waitUntil(lambda: window.main_view_model() is not main)
    qtbot.waitUntil(lambda: not window.main_view_model().is_busy())
    _idle(qtbot, window)
    assert not dialog.isVisible()
    assert tabs.count == 2 and Path(tabs.active_path) == root / "deps/lib"
    child = window.main_view_model()
    assert child is not main and child.repository_manager().head_info()[0] == first
    assert not child.commit_panel_view_model().commit_summary()
    assert window._action_submodules.isEnabled()
    window._action_submodules.trigger()
    _idle(qtbot, window)
    assert child.submodules.items == () and not errors
    window._submodule_dialog.reject()
    tabs.set_active_tab(0)
    _idle(qtbot, window)
    assert main.commit_panel_view_model().commit_summary() == "For the parent"
    group = window._left_panel._group_submodules
    group.setExpanded(True)
    _idle(qtbot, window)
    assert group.childCount() == 2 and "deps/lib" in group.child(1).text(0)
    window._left_panel._on_double_clicked(group.child(1), 0)
    _idle(qtbot, window)
    assert panel._open.text() == "Switch to tab"
    panel._open.click()
    _idle(qtbot, window)
    assert tabs.count == 2 and tabs.active_index == 1
    assert window.main_view_model() is child
    assert git("rev-parse", "HEAD") == parent and not git("status", "--porcelain")
    assert not errors and window.close()
    config = load_config(cfg)
    assert config["submodule_window_size"] == [1012, 615]
    assert len(config["splitter_sizes"]["submodule"]) == 2


@pytest.mark.parametrize("submodule_history", ["sha1", "sha256"], indirect=True)
def test_staged_and_historical_gitlinks_compare_child_without_checkout(
    qtbot, submodule_history, tmp_path, monkeypatch,
):
    root, git, _, first, second = submodule_history
    monkeypatch.setattr(submodule_operations, "_ALLOW_FILE_TRANSPORT", True)
    git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", "deps/lib")
    parent_a = git("rev-parse", "HEAD")
    git("update-index", "--cacheinfo", "160000", second, "deps/lib")
    window, main, errors = _show(qtbot, root, tmp_path / "cfg.json")
    window._action_submodules.trigger()
    _idle(qtbot, window)
    panel = window._submodule_dialog.panel
    assert panel._head.text() == first and panel._index.text() == second
    assert panel._compare.isEnabled() and panel._update.isEnabled()
    panel._compare.click()
    _idle(qtbot, window)
    comparison = window._submodule_comparison
    child = window._submodule_compare_dialog
    assert child.isVisible() and not child._export.isVisible()
    assert (comparison.left, comparison.right) == (first, second)
    assert "+two" in comparison.patch and "-one" in comparison.patch
    assert comparison.commits == (("B", second, "two"),)
    assert child._commits.itemData(1) == second
    child._swap.click()
    _idle(qtbot, window)
    assert comparison.commits == (("A", second, "two"),)
    assert "+one" in comparison.patch and "-two" in comparison.patch
    child.close()
    _confirm(qtbot, window, panel._update)
    assert panel._child.text() == second
    window._submodule_dialog.reject()
    git("commit", "-qm", "Pin new release")
    parent_b = git("rev-parse", "HEAD")
    window._compare_commits(parent_a, parent_b)
    outer = window._comparison
    qtbot.waitUntil(lambda: not outer.files_busy and not outer.patch_busy, timeout=10000)
    assert outer.selected_gitlink == ("deps/lib", first, second)
    assert window._compare_dialog._gitlink.isVisible()
    window._compare_dialog._gitlink.click()
    assert not window._compare_dialog._gitlink.isEnabled() and window._busy_spinner.isVisible()
    _idle(qtbot, window)
    assert window._compare_dialog._gitlink.isEnabled()
    assert child.isVisible() and "+two" in comparison.patch
    assert outer.left == parent_a and outer.right == parent_b
    assert main.repository_manager().head_info()[0] == parent_b
    assert git("-C", "deps/lib", "rev-parse", "HEAD") == second
    assert not git("status", "--porcelain") and not errors
    assert window.repo_tabs_view_model().count == 1
    child.close()
    window._compare_dialog.close()


def test_stale_path_and_closed_dialog_do_not_hide_sidebar_refresh(
    qtbot, submodule_history, tmp_path,
):
    root, _, _, _, _ = submodule_history
    window, main, errors = _show(qtbot, root, tmp_path / "cfg.json")
    left = window._left_panel
    group = left._group_submodules
    group.setExpanded(True)
    window._action_submodules.trigger()
    window._submodule_dialog.reject()
    _idle(qtbot, window)
    assert group.childCount() == 2 and "deps/lib" in group.child(1).text(0)
    main.submodules.refresh_catalog()
    window._show_submodules("removed/path")
    _idle(qtbot, window)
    panel = window._submodule_dialog.panel
    assert not main.submodules.selected and "no longer listed" in panel._status.text()
    assert not panel._init.isEnabled() and not panel._update.isEnabled()
    panel._tree.setCurrentItem(panel._tree.topLevelItem(0))
    assert main.submodules.selected.path == "deps/lib" and not errors
    window._submodule_dialog.reject()
    _idle(qtbot, window)
