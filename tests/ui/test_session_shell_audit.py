"""R0–R9. Menu commands and session panels always follow the active page."""
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog
from src.core.operations import stash_drop, stash_push
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.dialogs.command_palette_dialog import CommandPaletteDialog
from src.ui.main_window import MainWindow
from src.utils.config import save_config


@pytest.fixture
def mixed_window(qtbot, tmp_path, monkeypatch, committed_repo, interactive_history):
    root, _ = interactive_history
    monkeypatch.setattr(
        "src.viewmodels.remote_repository_viewmodel.SshTransport",
        lambda *args, **kwargs: LocalTransport(root),
    )
    config = tmp_path / "settings.json"
    save_config(config, {"auto_fetch_enabled": False, "repo_tab_layout": "stacked"})
    window = MainWindow(config)
    qtbot.addWidget(window)
    window.resize(1170, 660)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    local = window.active_page
    local.session.vm.stop_worktree_refresh()
    window.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/repo")
    remote = window.active_page
    qtbot.waitUntil(lambda: not remote.session.busy, timeout=30000)
    assert remote.session.vm.remote.can_write
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)
    yield window, local, remote
    qtbot.waitUntil(lambda: not remote.session.busy, timeout=30000)
    assert window.close()


def test_remote_log_and_history_do_not_expose_local_terminal(mixed_window):
    win, local, remote = mixed_window
    tabs = win.repo_tabs_view_model()
    assert remote._bottom_tabs.isVisible()
    assert remote._bottom_tabs.indexOf(remote._terminal_slot) == -1
    assert not win._terminal.isVisible() and not remote._reflog_button.isVisible()
    assert not remote._action_view_terminal.isEnabled()
    assert not remote._action_view_terminal.isChecked()
    assert remote._action_view_history.isEnabled()
    assert remote._remote_panel._graph.height() >= 230
    local.session.vm.log_message.emit("local only")
    remote.session.vm.log_message.emit("ssh only")
    assert remote._log_widget.isVisible() and "ssh only" in remote._log_widget.toPlainText()
    assert "local only" not in remote._log_widget.toPlainText()
    remote._bottom_tabs.setCurrentWidget(remote._action_history)
    assert remote._action_history.isVisible()
    remote._action_view_history.trigger()
    assert not remote._action_history.isVisible()
    tabs.set_active_tab(0)
    assert local._action_view_history.isChecked() and win._terminal.isVisible()
    assert local._reflog_button.isVisible() and "ssh only" not in local._log_widget.toPlainText()
    tabs.set_active_tab(1)
    assert not remote._action_view_history.isChecked()
    assert not win._terminal.isVisible() and remote._log_widget.isVisible()
    remote._action_view_history.trigger()
    remote._bottom_tabs.setCurrentWidget(remote._action_history)
    assert remote._action_history.isVisible()


def test_bottom_panel_visibility_is_per_repository_and_preserves_tabs(mixed_window):
    win, local, remote = mixed_window
    tabs = win.repo_tabs_view_model()
    headings = win.menuBar().actions()
    view = next(a.menu() for a in headings if a.text().replace("&", "") == "View")
    toggle = remote._action_view_bottom_panel
    assert toggle in view.actions() and toggle.text() == "Bottom Panel"
    remote._bottom_tabs.setCurrentWidget(remote._action_history)
    toggle.trigger()
    assert not toggle.isChecked() and not remote._bottom_tabs.isVisible()
    assert remote._action_view_history.isChecked() and not remote._action_view_terminal.isChecked()

    tabs.set_active_tab(0)
    assert local._action_view_bottom_panel.isChecked() and win._terminal.isVisible()
    local._action_view_history.trigger()
    local._action_view_bottom_panel.trigger()
    assert not local._bottom_tabs.isVisible() and local._action_view_terminal.isChecked()
    tabs.set_active_tab(1)
    assert not remote._bottom_tabs.isVisible()
    toggle.trigger()
    assert toggle.isChecked() and remote._action_history.isVisible()
    assert remote._bottom_tabs.indexOf(remote._terminal_slot) == -1
    assert not win._terminal.isVisible() and not remote._action_view_terminal.isChecked()

    tabs.set_active_tab(0)
    assert not local._bottom_tabs.isVisible()
    local._action_view_bottom_panel.trigger()
    assert win._terminal.isVisible() and not local._action_view_history.isChecked()


def test_ssh_bottom_panel_restores_last_tab_and_keeps_log_messages(mixed_window, qtbot):
    win, _, remote = mixed_window
    panel = remote._bottom_tabs
    log = remote._action_view_log
    history = remote._action_view_history
    toggle = remote._action_view_bottom_panel
    headings = win.menuBar().actions()
    view = next(a.menu() for a in headings if a.text().replace("&", "") == "View")
    assert log in view.actions() and log.text() == "Log" and log.isChecked()
    remote.session.vm.log_message.emit("before hiding")
    log.trigger()
    assert not panel.isTabVisible(panel.indexOf(remote._log_widget))
    assert remote._action_history.isVisible()
    history.trigger()
    assert not panel.isVisible() and not toggle.isChecked()
    assert remote._show_bottom_button.isVisible()

    qtbot.mouseClick(remote._show_bottom_button, Qt.MouseButton.LeftButton)
    assert toggle.isChecked() and remote._action_history.isVisible()
    assert history.isChecked() and not log.isChecked()
    assert panel.indexOf(remote._terminal_slot) == -1
    log.trigger()
    panel.setCurrentWidget(remote._log_widget)
    assert remote._hide_bottom_button.isVisible()
    qtbot.mouseClick(remote._hide_bottom_button, Qt.MouseButton.LeftButton)
    assert not panel.isVisible() and not toggle.isChecked()
    assert log.isChecked() and history.isChecked()
    remote.session.vm.log_message.emit("while hidden")
    qtbot.mouseClick(remote._show_bottom_button, Qt.MouseButton.LeftButton)
    assert remote._log_widget.isVisible() and toggle.isChecked()
    messages = remote._log_widget.toPlainText()
    assert "before hiding" in messages and "while hidden" in messages
    assert panel.indexOf(remote._terminal_slot) == -1 and not win._terminal.isVisible()


def test_repository_menu_follows_the_active_tab(mixed_window):
    win, local, remote = mixed_window
    for index in (1, 0, 1):
        win.repo_tabs_view_model().set_active_tab(index)
        visible = [a.text().replace("&", "") for a in win.menuBar().actions() if a.isVisible()]
        if index:
            assert visible == ["File", "View", "Help"]
            assert remote._remote_panel._manage.isVisible()
            assert remote._remote_panel._manage.defaultAction() is remote._action_manage_remotes
        else:
            assert visible == ["File", "Repository", "View", "Help"]
            assert local._action_manage_remotes in local._repository_menu.actions()


def test_remote_history_shows_only_its_own_operations(mixed_window, qtbot, interactive_history):
    win, local, remote = mixed_window
    root, git = interactive_history
    (root / "one").write_bytes(b"edited on the server\n")
    vm = remote.session.vm.remote
    vm.refresh()
    qtbot.waitUntil(lambda: not remote.session.busy, timeout=30000)
    remote._remote_panel._stage_all.click()
    qtbot.waitUntil(lambda: not remote.session.busy, timeout=30000)
    assert git("diff", "--cached", "--name-only") == "one"
    history = remote._action_history
    remote._bottom_tabs.setCurrentWidget(history)
    assert history._applied_root.childCount() == 1
    assert local._action_history._applied_root.childCount() == 0
    qtbot.keyClick(win, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: not remote.session.busy, timeout=30000)
    assert git("diff", "--cached", "--name-only") == ""
    assert history._undone_root.childCount() == 1
    assert local._action_history._undone_root.childCount() == 0


def test_remote_left_panel_and_find_shortcut_follow_selection(qtbot, mixed_window):
    win, local, remote = mixed_window
    tabs = win.repo_tabs_view_model()
    assert remote._action_view_left_panel.isEnabled() and remote._remote_panel._refs.isVisible()
    remote._action_view_left_panel.trigger()
    assert not remote._remote_panel._refs.isVisible()
    for index in (1, 0, 1):
        tabs.set_active_tab(index)
        assert not remote._remote_panel._refs.isVisible()
        search = remote._remote_panel._search_bar if index else local._search_bar
        assert win._action_find_commits.isEnabled()
        assert win._action_filter_history.isEnabled() == (index == 0)
        search.clearFocus()
        qtbot.keyClick(win, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        qtbot.waitUntil(search.hasFocus, timeout=1500)
    remote._action_view_left_panel.trigger()
    assert remote._remote_panel._refs.isVisible()
    tabs.set_active_tab(0)
    local._action_view_left_panel.trigger()
    local._on_selected_file_changed("hello.txt")
    local._on_selected_file_changed(None)
    assert not local._left_panel.isVisible()
    tabs.set_active_tab(1)
    assert remote._remote_panel._refs.isVisible()


def test_palette_distinguishes_ssh_limitations_and_stale_commands(mixed_window, monkeypatch):
    win, local, remote = mixed_window
    commands = {}

    def choose(dialog):
        for i in range(dialog._list.topLevelItemCount()):
            row = dialog._list.topLevelItem(i)
            commands[row.text(0)] = row.text(1)
        dialog.chosen = remote._action_view_history
        win.repo_tabs_view_model().set_active_tab(0)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(CommandPaletteDialog, "exec", choose)
    remote._action_palette.trigger()
    assert win.active_page is local
    assert "Open a repository" not in commands.values()
    assert commands["Filter History…"] == commands["Terminal"] == "Local repositories only"
    assert commands["Stash Pop"] == "Select a stash"
    assert commands["Undo"] == "Nothing to undo"
    assert remote._action_view_history.isChecked() and local._action_view_history.isChecked()


def test_inactive_close_action_cannot_close_a_different_session(mixed_window):
    win, local, remote = mixed_window
    tabs = win.repo_tabs_view_model()
    before = tabs.entries
    local._action_close.trigger()
    assert tabs.entries == before and win.active_page is remote
    tabs.set_active_tab(0)
    remote._action_close.trigger()
    assert tabs.entries == before and win.active_page is local


def test_tab_menu_ignores_local_paths_after_close_and_reopen(mixed_window, monkeypatch):
    win, local, remote = mixed_window
    tabs = win.repo_tabs_view_model()
    bar = win._repo_bar
    path = local.tab.path
    actions = bar._build_tab_context_menu_actions(0, path, tabs.count)
    captured = []
    monkeypatch.setattr(remote.session.vm, "copy_repo_path", captured.append)
    monkeypatch.setattr(remote.session.vm, "show_repo_in_folder", captured.append)
    tabs.remove_tab(0)
    tabs.add_tab(path, activate=False)
    assert win.active_page is remote
    for action in actions:
        if action.text() in ("Show repo folder", "Copy repo path"):
            action.trigger()
    assert captured == []


@pytest.mark.parametrize("removed", [False, True])
def test_local_pop_follows_selected_stash_if_another_client_changes_the_list(
    qtbot, committed_repo, removed,
):
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"selected\n")
    stash_push(committed_repo, "selected")
    selected = committed_repo.stash_list[0].sha
    path.write_bytes(b"newer\n")
    stash_push(committed_repo, "second")
    window = MainWindow()
    qtbot.addWidget(window)
    window.set_repository(committed_repo)
    window.main_view_model().stop_worktree_refresh()
    window.main_view_model().set_selected_commit(selected)
    assert window._action_stash_pop.isEnabled()
    path.write_bytes(b"newest\n")
    stash_push(committed_repo, "third")
    if removed:
        stash_drop(committed_repo, 2)
    remaining = [entry.sha for entry in committed_repo.stash_list if entry.sha != selected]
    window._action_stash_pop.trigger()
    qtbot.waitUntil(lambda: not window.main_view_model().is_busy())
    if removed:
        assert not committed_repo.get_status()
        assert not window._action_stash_pop.isEnabled()
        assert "no longer exists" in window.statusBar().currentMessage()
    else:
        assert path.read_bytes() == b"selected\n"
    assert [entry.sha for entry in committed_repo.stash_list] == remaining
    assert window.close()
