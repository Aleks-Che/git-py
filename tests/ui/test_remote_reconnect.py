"""R8. Drive actual Qt pages and the session registry without contacting an SSH host."""
from __future__ import annotations

import json
import subprocess
from threading import Event

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialogButtonBox
from src.core.exceptions import SshConnectionError
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.dialogs.settings_dialog import SettingsDialog
from src.ui.main_window import MainWindow
from src.ui.widgets.repo_bar_widget import globe_icon
from src.utils.config import save_config

_FACTORY = "src.viewmodels.remote_repository_viewmodel.SshTransport"
_SERVER = SshTarget("build", user="dev", port=2222, from_config=True)
_PATH = "~/work tree"
_ADDRESS = "dev@build:2222:~/work tree"


def _window(qtbot, path):
    window = MainWindow(path)
    qtbot.addWidget(window)
    window.resize(1150, 730)
    window.show()
    qtbot.waitExposed(window)
    return window


def _action(window, index, label):
    tabs = window.repo_tabs_view_model()
    actions = window._repo_bar._build_tab_context_menu_actions(
        index, tabs.entries[index], tabs.count,
    )
    return next(action for action in actions if action.text() == label)


def _idle(qtbot, remote):
    qtbot.waitUntil(lambda: not remote.busy, timeout=30000)


@pytest.mark.parametrize(("code", "diagnostic", "hint", "offline"), [
    (255, b"ssh: connect to host private: Network is unreachable", "unreachable", True),
    (255, b"ssh: connect to host private: Connection timed out", "timed out", True),
    (255, b"private: Permission denied (publickey).", "authentication", False),
    (127, b"sh: private: git: not found", "Git was not found", False),
    (128, b"fatal: cannot change to private: Permission denied", "directory permissions", False),
])
def test_ssh_process_errors_control_the_actual_retry_button(
    qtbot, tmp_path, monkeypatch, code, diagnostic, hint, offline,
):
    config = tmp_path / "settings.json"
    save_config(config, {"remote_auto_reconnect": True, "remote_control_master": False})
    window = _window(qtbot, config)
    run = subprocess.run
    connections = []

    def invoke(args, **kwargs):
        if args[0] != "ssh":
            return run(args, **kwargs)
        connections.append(args)
        return subprocess.CompletedProcess(args, code, b"", diagnostic)

    monkeypatch.setattr(subprocess, "run", invoke)
    name = "/tmp/<b>project</b>"
    window.repo_tabs_view_model().add_remote_tab(_SERVER, name)
    remote = window.main_view_model().remote
    panel = window._remote_panel
    _idle(qtbot, remote)
    assert len(connections) == 1
    assert panel._directory.text() == name and "&lt;b&gt;" in panel._directory.toolTip()
    assert hint.lower() in panel._notice.text().lower() and "private" not in panel._notice.text()
    assert remote.offline == remote._reconnect_timer.isActive() == offline
    assert panel._refresh.text() == ("Reconnect" if offline else "Retry")
    assert window.close()


def test_lost_connection_keeps_draft_until_reconnect_and_restores_title(
    qtbot, tmp_path, monkeypatch, committed_repo,
):
    path = tmp_path / "session.json"
    save_config(path, {"theme": "light", "auto_fetch_enabled": False})
    down, hold = Event(), Event()

    def connect(*args, **kwargs):
        if down.is_set():
            raise SshConnectionError("SSH server unreachable.")
        assert hold.wait(15)
        return LocalTransport(committed_repo.path)

    monkeypatch.setattr(_FACTORY, connect)
    hold.set()
    window = _window(qtbot, path)
    tabs = window.repo_tabs_view_model()
    tabs.add_remote_tab(_SERVER, _PATH)
    panel = window._remote_panel
    remote = window.main_view_model().remote
    key = tabs.active_tab.key
    _idle(qtbot, remote)
    assert _ADDRESS in window.windowTitle()
    server = panel._server
    assert server.width() > server.fontMetrics().horizontalAdvance(server.text())
    assert window.windowIcon().pixmap(16).toImage() == globe_icon().pixmap(16).toImage()
    panel._summary.setText("Preserve this draft")
    rows = panel._graph.row_count()
    assert rows and panel._create.isEnabled()
    down.set()
    panel._refresh.click()
    _idle(qtbot, remote)
    assert window._repo_bar.session_offline(key) and "Offline" in window.windowTitle()
    assert "Offline" in panel._notice.text() and panel._notice.isVisible()
    assert panel._refresh.text() == "Reconnect" and panel._refresh.isEnabled()
    assert not panel._create.isEnabled() and rows == panel._graph.row_count()
    assert not remote._reconnect_timer.isActive()
    assert window.windowIcon().pixmap(16).toImage() == globe_icon(offline=True).pixmap(16).toImage()
    # A connection notice must not swallow unrelated errors sent to the same page.
    assert not getattr(window, "_toast_label", None)
    tabs.add_tab(str(tmp_path / "missing-checkout"))
    assert window._toast_label.isVisible()
    assert "missing-checkout" in window.statusBar().currentMessage()
    window._dismiss_toast()
    assert tabs.active_index == 0 and remote.offline
    hold.clear()
    down.clear()
    try:
        qtbot.keyClick(window, Qt.Key.Key_F5)
        assert window._repo_bar.session_busy(key) and not panel._refresh.isEnabled()
        assert panel._refresh.text() == "Reconnecting…"
        assert "Reconnecting" in window.statusBar().currentMessage()
        assert not _action(window, 0, "Reconnect").isEnabled()
        assert "Reconnecting" in window._repo_bar._tab_bar.tabToolTip(0)
    finally:
        hold.set()
    _idle(qtbot, remote)
    assert not window._repo_bar.session_offline(key) and "Offline" not in window.windowTitle()
    assert panel._notice.isHidden() and panel._refresh.text() == "Refresh"
    assert panel._summary.text() == "Preserve this draft" and panel._create.isEnabled()
    window.set_repository(committed_repo)
    assert window.windowTitle() == "git-py"
    tabs.set_active_tab(0)
    assert _ADDRESS in window.windowTitle()


def test_restart_only_contacts_selected_tab_and_reconnect_respects_background(
    qtbot, tmp_path, monkeypatch, committed_repo,
):
    config = tmp_path / "restart.json"
    save_config(config, {"auto_fetch_enabled": False, "remote_auto_reconnect": True})
    calls, down = [], {"build"}

    def connect(target, path, *, control_master):
        calls.append(target.host)
        if target.host in down:
            raise SshConnectionError("Cannot resolve the SSH host.")
        return LocalTransport(committed_repo.path)

    monkeypatch.setattr(_FACTORY, connect)
    window = _window(qtbot, config)
    tabs = window.repo_tabs_view_model()
    tabs.add_remote_tab(_SERVER, _PATH)
    tabs.add_remote_tab(SshTarget("archive"), "/data", activate=False)
    remote = window.main_view_model().remote
    _idle(qtbot, remote)
    assert remote.offline and remote._reconnect_timer.isActive()
    assert window.close()
    assert not remote._reconnect_timer.isActive()
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["active_repo_tab"] == 0
    assert all("offline" not in entry and "busy" not in entry for entry in saved["repo_tabs"])
    assert calls == ["build"]
    down.clear()
    window = _window(qtbot, config)
    tabs = window.repo_tabs_view_model()
    qtbot.waitUntil(lambda: tabs.active_index == 0)
    active = window.main_view_model().remote
    _idle(qtbot, active)
    assert active.can_write and active.auto_reconnect and not active.offline
    assert calls == ["build", "build"] and _ADDRESS in window.windowTitle()
    inactive = tabs.entries[1]
    assert not window._sessions.get(inactive.key)
    down.add("archive")
    _action(window, 1, "Reconnect").trigger()
    background = window._sessions.get(inactive.key).vm.remote
    _idle(qtbot, background)
    assert background.offline and background._reconnect_timer.isActive()
    assert tabs.active_index == 0 and window.main_view_model().remote is active
    assert "Offline" not in window.windowTitle() and window._remote_panel._notice.isHidden()
    _action(window, 1, "Copy SSH path").trigger()
    assert QApplication.clipboard().text() == "archive:/data"
    down.clear()
    _action(window, 1, "Reconnect").trigger()
    _idle(qtbot, background)
    assert background.can_write and not background._reconnect_timer.isActive()
    assert tabs.active_index == 0 and _ADDRESS in window.windowTitle()
    tabs.set_active_tab(1)
    assert "archive:/data" in window.windowTitle()
    assert calls == ["build", "build", "archive", "archive"]


@pytest.mark.parametrize("persist", [True, False])
def test_general_settings_propagate_to_active_inactive_and_new_sessions(
    qtbot, tmp_path, monkeypatch, persist,
):
    config = tmp_path / "settings.json" if persist else None
    if config:
        save_config(config, {"auto_fetch_enabled": False})

    def fail(*args, **kwargs):
        raise SshConnectionError("SSH connection refused.")

    monkeypatch.setattr(_FACTORY, fail)
    window = _window(qtbot, config)
    tabs = window.repo_tabs_view_model()

    def add(host):
        tabs.add_remote_tab(SshTarget(host), "/repo")
        remote = window.main_view_model().remote
        _idle(qtbot, remote)
        assert remote.offline
        return remote

    first, second = add("first"), add("second")

    def change(dialog):
        dialog._remote_call_timeout_spin.setValue(19)
        dialog._remote_op_timeout_spin.setValue(40)
        dialog._remote_auto_reconnect_cb.click()
        dialog._button_box.button(QDialogButtonBox.StandardButton.Ok).click()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", change)
    window._action_settings.trigger()
    third = add("third")
    for remote in (first, second, third):
        assert remote.remote_settings["remote_call_timeout_s"] == 19
        assert remote.remote_settings["remote_op_timeout_s"] == 40
        assert remote.auto_reconnect and remote._reconnect_timer.isActive()
    window._action_settings.trigger()
    assert all(not vm._reconnect_timer.isActive() for vm in (first, second, third))
    window._action_settings.trigger()
    key = third.tab.key
    window._action_close.trigger()
    assert third.tab is None and not third._reconnect_timer.isActive()
    assert not window._repo_bar.session_offline(key)
    assert first._reconnect_timer.isActive() and second._reconnect_timer.isActive()
    assert window.close()
    if persist:
        reopened = _window(qtbot, config)
        qtbot.waitUntil(lambda: reopened.repo_tabs_view_model().count == 2)
        vm = reopened.main_view_model().remote
        _idle(qtbot, vm)
        assert vm.offline and vm._reconnect_timer.isActive()
        assert vm.remote_settings["remote_call_timeout_s"] == 19
