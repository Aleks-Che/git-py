from pathlib import Path

from PySide6.QtCore import Qt
from src.ui.dialogs.file_history_dialog import FileHistoryDialog
from src.ui.main_window import MainWindow
from src.utils.config import load_config, save_config
from src.viewmodels.file_history_viewmodel import FileHistoryViewModel


def test_dialog_revision_blame_and_navigation(qtbot, committed_repo):
    vm = FileHistoryViewModel()
    dialog = FileHistoryDialog(vm)
    qtbot.addWidget(dialog)
    vm.open_file(committed_repo.path, "hello.txt")
    dialog.show()
    assert dialog._history.rowCount() == 2
    dialog._history.setCurrentCell(1, 0)
    assert dialog._content.toPlainText() == "hello\n"
    assert "+hello" in dialog._diff.toPlainText()
    dialog._tabs.setCurrentIndex(2)
    assert dialog._blame.model().rowCount() == 1
    dialog._blame.setCurrentIndex(dialog._blame.model().index(0, 0))
    with qtbot.waitSignal(vm.commit_requested) as signal:
        qtbot.mouseClick(dialog._show_line, Qt.MouseButton.LeftButton)
    assert signal.args == [vm.revisions[1].sha]
    dialog.close()
    assert not vm.revisions


def test_menu_diff_and_old_commit_navigation(qtbot, committed_repo, tmp_path):
    config = tmp_path / "window.json"
    save_config(config, {"graph_history_limit": 1, "worktree_refresh_interval_ms": 60000})
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    qtbot.wait(10)
    window.show()
    window.set_repository(committed_repo)
    main = window.main_view_model()
    main.stop_worktree_refresh()
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"local edit\n")
    panel = main.commit_panel_view_model()
    panel.refresh_status()
    main.set_selected_commit("WIP")
    panel.select_file("hello.txt")
    qtbot.mouseClick(window._diff_view._history_button, Qt.MouseButton.LeftButton)
    history = main.file_history
    qtbot.waitUntil(lambda: history.preview is not None, timeout=10000)
    dialog = window._file_history_dialog
    assert dialog.isVisible()
    assert dialog._content.toPlainText() == "hello, world\n"
    dialog._history.setCurrentCell(1, 0)
    qtbot.waitUntil(lambda: history.preview is not None)
    old_sha = history.selected_revision.sha
    with qtbot.waitSignal(main.graph_view_model().commit_revealed, timeout=10000):
        qtbot.mouseClick(dialog._show_commit, Qt.MouseButton.LeftButton)
    assert main.selected_commit_sha() == old_sha
    assert window._graph_stack.currentWidget() is window._graph_table
    assert window._graph_table.selected_sha() == old_sha
    assert not dialog.isVisible()
    assert (root / "hello.txt").read_bytes() == b"local edit\n"

    # Commit menu pins the old revision, rather than using today's HEAD.
    detail = window._right_panel._commit_detail
    menu = detail._build_file_context_menu(["hello.txt"])
    next(a for a in menu.actions() if a.text() == "File History / Blame").trigger()
    qtbot.waitUntil(lambda: history.preview is not None)
    assert history.anchor == old_sha and len(history.revisions) == 1
    dialog.resize(1000, 620)
    window.close()
    assert load_config(config)["file_history_window_size"] == [1000, 620]
    assert history.repo_path is None


def test_wip_context_menus_route_history(qtbot, committed_repo, tmp_path):
    from src.ui.widgets.commit_panel import CommitPanel
    from src.viewmodels.main_viewmodel import MainViewModel

    main = MainViewModel(config_path=tmp_path / "config.json")
    main.set_repository(committed_repo)
    panel = CommitPanel(main)
    qtbot.addWidget(panel)
    for view in (panel._unstaged_list, panel._staged_list):
        menu = view._build_context_menu(["hello.txt"])
        with qtbot.waitSignal(main.file_history_requested):
            next(a for a in menu.actions() if a.text() == "File History / Blame").trigger()
        assert main.file_history.path == "hello.txt"
        assert len(main.file_history.revisions) == 2
