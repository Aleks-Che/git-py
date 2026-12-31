"""Main window routes for F11, from review through real asynchronous Git commands."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFileDialog
from src.core.repository import RepositoryManager
from src.ui.dialogs.patch_dialog import ReviewPatchDialog
from src.ui.main_window import MainWindow
from src.utils.config import load_config
from src.viewmodels.graph_viewmodel import WIP_SHA


def _idle(qtbot, window):
    main = window.main_view_model()
    qtbot.waitUntil(
        lambda: not main.is_busy() and not main.patches.busy and not main._activity_count,
        timeout=30000,
    )


def _show(qtbot, root, config):
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    qtbot.wait(15)
    main = window.main_view_model()
    if not main.repository_manager():
        window.set_repository(RepositoryManager(str(root)))
    main.stop_worktree_refresh()
    errors = []
    main.error_occurred.connect(errors.append)
    _idle(qtbot, window)
    return window, main, errors


def _confirm(qtbot, window):
    dialog = window._patch_dialog
    assert dialog._apply.isEnabled()

    def confirm():
        review = QApplication.activeModalWidget()
        try:
            assert isinstance(review, ReviewPatchDialog)
            review._confirm.click()
        finally:
            if review and review.isVisible():
                review.reject()

    QTimer.singleShot(0, confirm)
    dialog._apply.click()
    qtbot.waitUntil(lambda: window.main_view_model().patch_mutating, timeout=10000)
    assert not window.close()
    assert window._repo_bar.isEnabled() and not window._action_apply_patch.isEnabled()
    assert not window.active_page.session.can_close
    _idle(qtbot, window)
    assert not dialog.isVisible()


def _action(menu, name):
    return next(action for action in menu.actions() if action.text() == name)


def test_commit_f02_series_and_wip_export(qtbot, interactive_history, tmp_path, monkeypatch):
    root, git = interactive_history
    cfg = tmp_path / "cfg.json"
    window, main, errors = _show(qtbot, root, cfg)
    first, last = git("rev-parse", "HEAD~1"), git("rev-parse", "HEAD")
    menu = window._graph_table._build_node_menu(last, "commit")
    _action(menu, "Export patch…").trigger()
    _idle(qtbot, window)
    vm = main.patches
    data = vm.preview.data
    assert b"+modify two" in data and b"+modify one" not in data
    dialog = window._patch_dialog
    dialog.resize(1040, 645)
    path = tmp_path / "полный коммит.patch"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(path), ""))
    dialog._save.click()
    assert main.patches.saving and not window.close()
    _idle(qtbot, window)
    assert path.read_bytes() == data and not main.command_processor().can_undo
    dialog.reject()

    window._compare_commits(first, last)
    compare = window._compare_dialog
    qtbot.waitUntil(lambda: compare._export.isEnabled(), timeout=10000)
    compare._export.click()
    _idle(qtbot, window)
    assert vm.source == "compare" and vm.preview.data == data
    dialog.reject()
    compare._swap.click()
    qtbot.waitUntil(lambda: compare._export.isEnabled(), timeout=10000)
    compare._export.click()
    _idle(qtbot, window)
    assert b"-modify two" in vm.preview.data and b"+prerequisite" in vm.preview.data
    dialog.reject()
    compare.reject()

    menu = window._graph_table._build_multi_select_menu([last, first])
    _action(menu, "Export patch series…").trigger()
    _idle(qtbot, window)
    assert vm.source == "series" and vm.preview.data.count(b"Subject: ") == 2, errors
    dialog.reject()
    (root / "two").write_bytes(b"working only\n")
    wip = window._graph_table._build_node_menu(WIP_SHA, "wip")
    _action(wip, "Export unstaged patch…").trigger()
    _idle(qtbot, window)
    assert b"+working only" in vm.preview.data and not errors
    assert window.close()
    saved = load_config(cfg)
    assert saved["patch_window_size"] == [1040, 645]
    assert saved["last_patch_directory"] == str(tmp_path)
    assert all(saved["splitter_sizes"]["patch"])


def test_apply_to_index_then_undo_without_source(qtbot, interactive_history, tmp_path):
    root, git = interactive_history
    patch = tmp_path / "staging.patch"
    patch.write_bytes(b"diff --git a/one b/one\n--- a/one\n+++ b/one\n"
                      b"@@ -1 +1 @@\n-modify one\n+index only\n")
    window, main, errors = _show(qtbot, root, tmp_path / "cfg.json")
    window._action_apply_patch.trigger()
    assert window._patch_dialog.isVisible() and main.patches.source == "import"
    main.patches.open("import", path=str(patch), target="index")
    _idle(qtbot, window)
    assert main.patches.can_apply, errors
    _confirm(qtbot, window)
    assert git("show", ":one") == "index only" and (root / "one").read_bytes() == b"modify one\n"
    assert main.selected_commit_sha() == WIP_SHA
    assert main.commit_panel_view_model().staged_files() == ["one"]
    assert window._action_undo.isEnabled() and not errors
    patch.unlink()
    window._action_undo.trigger()
    _idle(qtbot, window)
    assert git("show", ":one") == "modify one" and not git("status", "--porcelain")
    window._action_redo.trigger()
    _idle(qtbot, window)
    assert git("show", ":one") == "index only" and not errors
    window.close()


def test_mailbox_conflicts_then_reopen_and_abort(qtbot, patch_mailbox, tmp_path):
    root, git, path = patch_mailbox
    before = git("rev-parse", "HEAD")
    window, main, errors = _show(qtbot, root, tmp_path / "cfg.json")
    window._action_apply_series.trigger()
    assert main.patches.source == "am" and window._patch_dialog.isVisible()
    main.patches.open("am", path=str(path))
    _idle(qtbot, window)
    assert main.patches.can_apply, errors
    _confirm(qtbot, window)
    panel = window._conflict_panel
    assert panel.isVisible() and panel._steps.count() == 2 and not errors
    assert "Patch series · Step 1 of 2" in panel._title.text()
    assert panel._files.currentItem().text() == "one"
    assert not window._action_undo.isEnabled() and not window._action_apply_series.isEnabled()
    assert not window._action_push.isEnabled()
    panel.resolve_requested.emit("one")
    editor = window._conflict_editor
    qtbot.waitUntil(lambda: editor.viewmodel.snapshot is not None)
    assert editor.viewmodel.snapshot.path == "one"
    editor.set_result_text("resolved in app\n")
    editor._on_mark_resolved()
    _idle(qtbot, window)
    assert "Step 2 of 2" in panel._title.text() and not errors
    assert window.close()

    window, main, errors = _show(qtbot, root, tmp_path / "second.json")
    panel = window._conflict_panel
    assert "Step 2 of 2" in panel._title.text()
    assert panel._files.currentItem().text() == "two"
    panel._abort_btn.click()
    _idle(qtbot, window)
    assert not panel.isVisible() and not main.conflict_state() and not errors
    assert git("rev-parse", "HEAD") == before and not git("status", "--porcelain")
    assert window._action_apply_series.isEnabled()
    window.close()
