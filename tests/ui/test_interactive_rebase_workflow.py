"""Rebase from graph and palette, Qt mutation queue, conflict panel and history."""
import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication
from src.core.repository import RepositoryManager
from src.ui.dialogs.command_palette_dialog import CommandPaletteDialog
from src.ui.dialogs.interactive_rebase_dialog import ReviewRebaseDialog
from src.ui.main_window import MainWindow
from src.utils.config import load_config, save_config
from src.viewmodels.commands import CreateBranchCommand

pytestmark = pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)


def _show(qtbot, root, path):
    window = MainWindow(config_path=path)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    qtbot.wait(15)
    main = window.main_view_model()
    if main.repository_manager() is None:
        window.set_repository(RepositoryManager(str(root)))
    main.stop_worktree_refresh()
    errors = []
    main.error_occurred.connect(errors.append)
    _idle(qtbot, window)
    return window, errors


def _idle(qtbot, window):
    main = window.main_view_model()
    qtbot.waitUntil(
        lambda: not main.is_busy() and not main.interactive_rebase.loading
        and not main._activity_count, timeout=30000,
    )


def _start(dialog):
    def confirm():
        review = QApplication.activeModalWidget()
        try:
            assert isinstance(review, ReviewRebaseDialog)
            assert dialog._vm.plan.original_sha in review._branch.text()
            review._confirm.click()
        finally:
            if review and review.isVisible():
                review.reject()

    QTimer.singleShot(0, confirm)
    dialog._review.click()
    assert not dialog.isVisible()


def test_from_graph_through_editor_and_external_resolution_to_exact_history(
    qtbot, interactive_history, tmp_path,
):
    root, git = interactive_history
    before = git("rev-parse", "HEAD")
    cfg = tmp_path / "cfg.json"
    save_config(cfg, {"interactive_rebase_count": 1})
    window, errors = _show(qtbot, root, cfg)
    main = window.main_view_model()
    proc = main.command_processor()
    proc.execute(CreateBranchCommand(main.repository_manager(), "prior"))
    assert window._action_undo.isEnabled()
    first = git("rev-parse", "HEAD~2")
    menu = window._graph_table._build_node_menu(first, "commit")
    next(a for a in menu.actions() if a.text() == "Interactive rebase from here…").trigger()
    _idle(qtbot, window)
    dialog = window._interactive_rebase_dialog
    vm = main.interactive_rebase
    assert dialog.isVisible() and len(vm.steps) == 3 and vm.steps[0].sha == first, errors
    assert dialog._count.isHidden()
    dialog.resize(1012, 636)
    dialog._table.setCurrentIndex(dialog._model.index(0, 0))
    dialog._action.setCurrentIndex(dialog._action.findData("drop"))
    dialog._tabs.setCurrentIndex(1)
    assert "modify one" in dialog._preview.toPlainText()
    assert dialog._review.isEnabled() and vm.steps[0].action == "drop"
    _start(dialog)
    assert main.interactive_rebase_mutating and not window.close()
    assert not window._conflict_panel.isEnabled()
    assert not window._action_undo.isEnabled() and window._repo_bar.isEnabled()
    assert not window.active_page.session.can_close
    _idle(qtbot, window)
    panel = window._conflict_panel
    assert not errors and panel.isVisible() and panel._steps.count() == 3
    assert "Step 2 of 3" in panel._title.text()
    assert "main" in panel._subtitle.text()
    assert not window._action_undo.isEnabled() and not proc.can_undo
    assert "undo paused" in window._action_history._applied_root.text(0)
    assert not window._action_interactive_rebase.isEnabled()
    assert panel._files.isEnabled() and panel._files.currentItem().text() == "one"
    qtbot.mouseClick(panel._files.viewport(), Qt.MouseButton.LeftButton,
                     pos=panel._files.visualItemRect(panel._files.item(0)).center())
    editor = window._conflict_editor
    assert window._graph_stack.currentWidget() is editor
    qtbot.waitUntil(lambda: editor.viewmodel.snapshot is not None)
    assert editor.viewmodel.snapshot.path == "one"
    editor.set_result_text("resolved in app\n")
    editor._on_mark_resolved()
    _idle(qtbot, window)
    assert not errors and panel.isVisible() and "Step 3 of 3" in panel._title.text()
    assert panel._files.isEnabled() and panel._files.currentItem().text() == "two"
    assert window._graph_stack.currentWidget() is not editor
    assert window.close()
    saved = load_config(cfg)
    assert saved["interactive_rebase_window_size"] == [1012, 636]
    assert all(saved["splitter_sizes"]["interactive_rebase"])

    # Fresh application instance, restored from the native sequencer and sidecar.
    window, errors = _show(qtbot, root, tmp_path / "restarted.json")
    main = window.main_view_model()
    panel = window._conflict_panel
    assert panel.isVisible() and "Step 3 of 3" in panel._title.text()
    assert not window._action_interactive_rebase.isEnabled()
    (root / "two").write_bytes(b"resolved externally\n")
    git("add", "two")
    panel._continue_btn.click()
    _idle(qtbot, window)
    assert panel.isHidden() and not errors
    after = git("rev-parse", "HEAD")
    assert after != before and main.selected_commit_sha() == after
    assert len(main.command_processor().undo_stack_snapshot()) == 1
    assert window._action_undo.isEnabled() and window._action_interactive_rebase.isEnabled()
    window._action_undo.trigger()
    _idle(qtbot, window)
    assert git("rev-parse", "HEAD") == before and not errors
    assert not window._action_undo.isEnabled() and window._action_redo.isEnabled()
    window._action_redo.trigger()
    _idle(qtbot, window)
    assert git("rev-parse", "HEAD") == after and not errors
    assert (root / "one").read_bytes() == b"resolved in app\n"
    assert (root / "two").read_bytes() == b"resolved externally\n"
    assert not git("status", "--porcelain")
    window.close()


def test_palette_then_reopen_keeps_edits_and_abort_returns_original_branch(
    qtbot, interactive_history, tmp_path,
):
    root, git = interactive_history
    window, errors = _show(qtbot, root, tmp_path / "cfg.json")
    before = git("rev-parse", "HEAD")

    def select():
        palette = QApplication.activeModalWidget()
        try:
            assert isinstance(palette, CommandPaletteDialog)
            palette._query.setText("interactive rebase")
            assert palette._list.currentItem().text(0) == "Interactive Rebase…"
            qtbot.keyClick(palette._query, Qt.Key.Key_Return)
        finally:
            if palette and palette.isVisible():
                palette.reject()

    QTimer.singleShot(0, select)
    window._action_palette.trigger()
    _idle(qtbot, window)
    dialog = window._interactive_rebase_dialog
    dialog._action.setCurrentIndex(dialog._action.findData("drop"))
    plan = dialog._vm.plan
    window._action_interactive_rebase.trigger()
    assert dialog._vm.plan is plan and plan.steps[0].action == "drop"
    _start(dialog)
    _idle(qtbot, window)
    panel = window._conflict_panel
    assert panel._abort_btn.isEnabled() and not errors
    panel._abort_btn.click()
    _idle(qtbot, window)
    assert panel.isHidden() and not window._action_undo.isEnabled()
    assert git("rev-parse", "HEAD") == before and git("branch", "--show-current") == "main"
    assert not git("status", "--porcelain") and not errors
    window.close()
