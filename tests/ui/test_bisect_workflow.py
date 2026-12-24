"""F12 in a real window, including the graph, background checkout and restart."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication
from src.core.repository import RepositoryManager
from src.ui.dialogs.command_palette_dialog import CommandPaletteDialog
from src.ui.main_window import MainWindow
from src.ui.widgets.bisect_panel import ReviewBisectDialog


def _idle(qtbot, main):
    qtbot.waitUntil(
        lambda: not main.bisect.busy and not main._activity_count, timeout=30000,
    )


def _show(qtbot, path, config):
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    qtbot.wait(15)
    main = window.main_view_model()
    errors = []
    main.error_occurred.connect(errors.append)
    if main.repository_manager() is None:
        window.set_repository(RepositoryManager(str(path)))
    main.stop_worktree_refresh()
    _idle(qtbot, main)
    return window, main, window._bisect_panel, errors


def _bisect_action(menu):
    return next(action for action in menu.actions() if action.text().startswith("Bisect "))


def _confirm(window, button):
    def accept():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, ReviewBisectDialog)
            dialog._confirm.click()
        finally:
            if dialog and dialog.isVisible():
                dialog.reject()

    assert button.isEnabled()
    QTimer.singleShot(0, accept)
    button.click()
    assert window.main_view_model().bisect_mutating
    assert not window.close() and window._repo_bar.isEnabled()
    assert not window.active_page.session.can_close
    assert not window._terminal.isEnabled() and window._busy_spinner.isVisible()


def test_graph_pair_restart_find_regression_and_return(qtbot, interactive_history, tmp_path):
    root, git = interactive_history
    cfg = tmp_path / "cfg.json"
    good, bad = git("rev-parse", "HEAD~3"), git("rev-parse", "HEAD")
    regression = git("rev-parse", "HEAD~1")
    window, main, panel, errors = _show(qtbot, root, cfg)
    menu = window._graph_table._build_multi_select_menu([bad, good])
    _bisect_action(menu).trigger()
    assert panel.isVisible() and main.bisect.good == good and main.bisect.bad == bad
    panel._check.click()
    _idle(qtbot, main)
    assert git("rev-parse", "HEAD") == bad and main.bisect.can_start
    _confirm(window, panel._start)
    _idle(qtbot, main)
    assert main.bisect.can_mark and not errors
    assert window._terminal.isEnabled() and window._repo_bar.isEnabled()
    for action in (window._action_apply_patch, window._action_interactive_rebase,
                   window._action_amend, window._action_worktrees, window._action_undo):
        assert not action.isEnabled()
    panel._close.click()
    assert window._bisect_button.isVisible() and not panel.isVisible()
    window._bisect_button.click()
    assert panel.isVisible()
    step = main.bisect.state
    assert step.current_sha == git("rev-parse", "HEAD")
    (panel._bad if (root / "one").read_bytes() == b"modify one\n" else panel._good).click()
    _idle(qtbot, main)
    saved = main.bisect.state
    assert len(saved.answers) == 1 and not errors
    assert window.close()

    window, main, panel, errors = _show(qtbot, root, cfg)
    assert panel.isVisible() and main.bisect.state == saved
    assert not main.bisect.session_error and main.bisect.can_mark
    button = panel._bad if (root / "one").read_bytes() == b"modify one\n" else panel._good
    button.click()
    _idle(qtbot, main)
    assert main.bisect.state.result_sha == regression and not errors
    assert main.selected_commit_sha() == regression
    assert not panel._good.isVisible() and "First bad" in panel._step.text()
    panel._copy.click()
    assert QApplication.clipboard().text() == regression
    _confirm(window, panel._reset)
    _idle(qtbot, main)
    assert not main.bisect.active and not panel.isVisible() and not errors
    assert main.selected_commit_sha() == bad and window._action_worktrees.isEnabled()
    assert not window._bisect_button.isVisible() and window._action_apply_patch.isEnabled()
    assert git("branch", "--show-current") == "main" and git("rev-parse", "HEAD") == bad
    assert not git("status", "--porcelain")


def test_palette_dirty_worktrees_and_stale_graph_action(qtbot, interactive_history, tmp_path):
    root, git = interactive_history
    dirty = root / "notes"
    dirty.write_bytes(b"keep this")
    window, main, panel, errors = _show(qtbot, root, tmp_path / "cfg.json")

    def select():
        palette = QApplication.activeModalWidget()
        try:
            assert isinstance(palette, CommandPaletteDialog)
            palette._query.setText("bisect")
            assert palette._list.currentItem().text(0) == "Bisect…"
            qtbot.keyClick(palette._query, Qt.Key.Key_Return)
        finally:
            if palette and palette.isVisible():
                palette.reject()

    QTimer.singleShot(0, select)
    window._action_palette.trigger()
    assert panel.isVisible() and main.bisect.dirty and panel._worktrees.isVisible()
    assert not panel._check.isEnabled()
    panel._worktrees.click()
    qtbot.waitUntil(lambda: not main.worktrees.busy, timeout=15000)
    assert window._worktree_dialog.isVisible()
    window._worktree_dialog.reject()
    panel._close.click()
    good = git("rev-parse", "HEAD~3")
    old_action = _bisect_action(window._graph_table._build_node_menu(good, "commit"))
    old_action.trigger()
    assert panel.isVisible() and main.bisect.good == good and main.bisect.bad == "HEAD"
    assert not errors and dirty.read_bytes() == b"keep this"
    window.set_repository(RepositoryManager(str(root)))
    assert window.main_view_model() is main and main.bisect.good == good
    # Reopening an existing tab now preserves the session. Exercise stale
    # menu protection by explicitly changing the binding in this VM.
    main.set_repository(RepositoryManager(str(root)))
    _idle(qtbot, main)
    old_action.trigger()
    assert not main.bisect.active and not main.bisect.good and not panel.isVisible()


def test_linked_session_keeps_main_wip_on_tab_switch(qtbot, interactive_history, tmp_path):
    root, git = interactive_history
    linked = tmp_path / "linked checkout"
    git("worktree", "add", "-b", "testing", str(linked), "main")
    (root / "one").write_bytes(b"staged here\n")
    git("add", "one")
    (root / "one").write_bytes(b"working here\n")
    original = git("rev-parse", "HEAD")
    window, main, panel, errors = _show(qtbot, root, tmp_path / "cfg.json")
    tabs = window.repo_tabs_view_model()
    tabs.add_tab(str(linked))
    original_vm = main
    main = window.main_view_model()
    panel = window._bisect_panel
    main.error_occurred.connect(errors.append)
    assert main is not original_vm
    _idle(qtbot, main)
    window._action_bisect.trigger()
    main.bisect.set_bounds("HEAD~3", "HEAD")
    panel._check.click()
    _idle(qtbot, main)
    _confirm(window, panel._start)
    _idle(qtbot, main)
    panel._skip.click()
    _idle(qtbot, main)
    saved = main.bisect.state
    assert saved.plan.branch == "testing" and saved.answers[0][1] == "skip"
    tabs.set_active_tab(0)
    _idle(qtbot, original_vm)
    assert window.main_view_model() is original_vm
    assert not panel.isVisible() and original_vm.bisect.state is None
    assert original_vm.bisect.dirty and not original_vm.command_processor().bisect_active
    assert main.bisect.state == saved and main.command_processor().bisect_active
    tabs.set_active_tab(1)
    _idle(qtbot, main)
    assert panel.isVisible() and main.bisect.state == saved
    panel._log.setCurrentItem(panel._log.topLevelItem(1))
    panel._show.click()
    _idle(qtbot, main)
    assert main.selected_commit_sha() == saved.answers[0][0]
    assert git("-C", str(linked), "rev-parse", "HEAD") == saved.current_sha
    assert panel.isVisible() and main.bisect.state == saved
    _confirm(window, panel._reset)
    _idle(qtbot, main)
    assert git("-C", str(linked), "branch", "--show-current") == "testing"
    assert git("-C", str(linked), "rev-parse", "HEAD") == original
    assert not git("-C", str(linked), "status", "--porcelain")
    assert git("rev-parse", "HEAD") == original and git("show", ":one") == "staged here"
    assert (root / "one").read_bytes() == b"working here\n" and not errors
