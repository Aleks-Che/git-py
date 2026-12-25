"""Exercise both SSH clone entry points through the actual main window."""
from __future__ import annotations

import shlex
import subprocess
from threading import Event

import pytest
from PySide6.QtWidgets import QDialogButtonBox
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.dialogs.clone_dialog import CloneDialog
from src.ui.dialogs.open_or_clone_dialog import OpenOrCloneDialog
from src.ui.main_window import MainWindow
from src.utils.config import load_config, save_config


@pytest.fixture(autouse=True)
def remote_reads(monkeypatch, committed_repo):
    monkeypatch.setattr(
        "src.viewmodels.remote_repository_viewmodel.SshTransport",
        lambda target, path, *, control_master: LocalTransport(committed_repo.path),
    )


@pytest.mark.parametrize("configured", [False, True])
def test_clone_dialog_to_server_tab_and_back(
    qtbot, tmp_path, monkeypatch, committed_repo, configured,
):
    config = tmp_path / "settings.json"
    save_config(config, {
        "remote_control_master": False, "theme": "light" if configured else "dark",
    })
    ssh_config = tmp_path / "ssh-test"
    ssh_config.write_text("Host forge\n  HostName git.example.org\n  User alex\n  Port 2222\n")
    window = MainWindow(config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    vm = window.main_view_model()
    tabs = window.repo_tabs_view_model()
    bar = window._repo_bar
    if configured:
        window.set_repository(committed_repo)
        vm.stop_worktree_refresh()
    initial_head = committed_repo.repo.head.target
    source = "https://forge.invalid/team/repo.git"
    path = "/srv/git/Разработка 'A' & B"
    calls, errors = [], []
    vm.error_occurred.connect(errors.append)
    release = Event()
    run = subprocess.run

    def ssh(args, **kw):
        if args[0] != "ssh":
            return run(args, **kw)
        assert not kw["shell"]
        command = shlex.split(args[-1])
        git_args = command[command.index("git") + 1:]
        calls.append((args[-2], git_args))
        if git_args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, b"git version 2.45.0\n", b"")
        assert release.wait(5)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def clone(dialog):
        dialog._ssh_config_path = ssh_config
        dialog._tabs.setCurrentIndex(1)
        if not configured:
            dialog._use_config.setChecked(False)
            dialog._host_edit.setText("git.example.org")
            dialog._user_edit.setText("alex")
            dialog._port_edit.setText("2222")
        dialog._remote_url_edit.setText(source)
        dialog._remote_path_edit.setText(path)
        dialog._button_box.button(QDialogButtonBox.StandardButton.Ok).click()
        return dialog.result()

    monkeypatch.setattr(subprocess, "run", ssh)
    monkeypatch.setattr(CloneDialog, "exec", clone)
    monkeypatch.setattr(OpenOrCloneDialog, "choice", lambda self: "clone")
    try:
        if configured:
            window._action_clone.trigger()
        else:
            bar._add_btn.click()
        qtbot.waitUntil(lambda: len(calls) == 2 or bool(errors))
        assert not errors and vm.is_busy() and window._busy_spinner.isVisible()
        assert bar._spin_timer.isActive()
        assert not window._action_clone.isEnabled() and not window.close()
        assert tabs.count == int(configured) and not tabs.locked
        assert bar.isEnabled() and not window.active_page.session.can_close
        tabs.clear()
        assert tabs.count == int(configured)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm.is_busy() and not window.main_view_model().remote.busy)
    ssh_vm = window.main_view_model()
    assert ssh_vm.remote.snapshot and ssh_vm.remote.snapshot.rows
    host = "forge" if configured else "git.example.org"
    assert calls == [(host, ["--version"]), (host, ["clone", "--", source, path])]
    assert not errors and not bar._spin_timer.isActive() and window._action_clone.isEnabled()
    assert tabs.count == 1 + configured and tabs.active_path is None and not tabs.locked
    assert tabs.active_tab.target.host == host and tabs.active_tab.path == path
    assert not bar._tab_bar.tabIcon(tabs.active_index).isNull()
    assert window._action_close.isEnabled() and window._remote_panel.isVisible()
    assert window._remote_panel._directory.text() == path
    assert window._remote_panel._server.text() == f"alex@{host}:2222"
    assert not window._terminal.isVisible() and not window._graph_table.isVisible()
    # This fixture opens a working tree with no remotes. R7 lets the user
    # configure the first one before any transfer action becomes available.
    assert not ssh_vm.list_remotes()
    assert window._action_manage_remotes.isEnabled()
    assert host in window._action_manage_remotes.toolTip()
    assert window._action_find_commits.isEnabled()
    assert not any(action.isEnabled() for action in [
        window._action_fetch, window._action_pull, window._action_push, window._action_undo,
        window._action_worktrees,
        *(a for a in window._history_actions() if a is not window._action_find_commits),
    ])
    assert ssh_vm.repository_manager() is None
    if configured:
        assert ssh_vm is not vm and vm.repository_manager() is committed_repo
        bar._tab_bar.setCurrentIndex(0)
        qtbot.waitUntil(lambda: not vm.is_busy())
        assert not window._remote_panel.isVisible()
        assert vm.repository_manager().repo.head.target == initial_head
        assert window._action_fetch.isEnabled() and window._git_bar.isVisible()
        bar._tab_bar.setCurrentIndex(1)
        assert window.main_view_model() is ssh_vm and not ssh_vm.remote.busy
        assert window._remote_panel.isVisible() and ssh_vm.repository_manager() is None
    else:
        window._action_close.trigger()
        assert tabs.count == 0 and not window._remote_panel.isVisible()
        assert not window._action_close.isEnabled()
    assert window.close()
    assert len(calls) == 2
    assert len(load_config(config)["recent_repos"]) == int(configured)
    text = config.read_text(encoding="utf-8")
    assert source not in text
    if configured:
        saved = load_config(config)["repo_tabs"][1]
        assert saved["host"] == host and saved["path"] == path
    else:
        assert host not in text and path not in text


@pytest.mark.parametrize("from_remote", [False, True])
def test_ssh_failure_does_not_open_a_tab_or_rebind_the_source(
    qtbot, tmp_path, monkeypatch, committed_repo, from_remote,
):
    config = tmp_path / "settings.json"
    save_config(config, {"remote_control_master": False})
    window = MainWindow(config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    vm = window.main_view_model()
    tabs = window.repo_tabs_view_model()
    if from_remote:
        tabs.add_remote_tab(SshTarget("first"), "~/previous")
        vm = window.main_view_model()
        qtbot.waitUntil(lambda: not vm.remote.busy)
    previous = tabs.active_tab
    errors = []
    vm.error_occurred.connect(errors.append)
    run = subprocess.run

    def denied(args, **kwargs):
        if args[0] == "ssh":
            return subprocess.CompletedProcess(args, 255, b"", b"Permission denied (publickey)")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", denied)
    vm.clone_remote(SshTarget("target"), "/srv/team", "git@forge.invalid:team/project")
    assert not tabs.locked and not window.active_page.session.can_close
    tabs.remove_tab(tabs.active_index)
    assert tabs.active_tab == previous
    window._repo_bar._tab_bar.setCurrentIndex(0)
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert len(errors) == 1 and "authentication" in errors[0].lower()
    assert vm.repository_manager() is (None if from_remote else committed_repo)
    assert tabs.count == 1 + from_remote and not tabs.locked
    assert previous in tabs.entries
    assert window._repo_bar._tab_bar.currentIndex() == 0
    assert window._git_bar.isVisible()
    if from_remote:
        assert window.main_view_model() is not vm
        assert getattr(window, "_toast_label", None) is None
    assert window._action_clone.isEnabled() and window._action_close.isEnabled()
    assert not window._remote_panel.isVisible()
    assert not window._busy_spinner.isVisible()
    window.close()


def test_background_clone_adds_a_dormant_tab_without_stealing_focus(
    qtbot, tmp_path, monkeypatch, committed_repo, linked_worktree,
):
    window = MainWindow(tmp_path / "settings.json")
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    source = window.active_page
    tabs = window.repo_tabs_view_model()
    started, release = Event(), Event()
    run = subprocess.run

    def clone(args, **kwargs):
        if args[0] != "ssh":
            return run(args, **kwargs)
        if "--version" in args[-1]:
            return subprocess.CompletedProcess(args, 0, b"git version 2.45.0\n", b"")
        started.set()
        assert release.wait(10)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", clone)
    try:
        source.session.vm.clone_remote(SshTarget("target"), "/srv/team", "git@forge.invalid:team/p")
        qtbot.waitUntil(started.is_set)
        window.set_repository(linked_worktree)
        foreground = window.active_page
        assert foreground is not source and window._repo_bar.session_busy(source.tab.key)
        tabs.remove_tab(0)
        assert tabs.count == 2 and not window.close()
        assert window.active_page is foreground
    finally:
        release.set()
    qtbot.waitUntil(lambda: tabs.count == 3 and not source.session.busy)
    assert tabs.active_index == 1 and window.active_page is foreground
    assert not window._repo_bar.session_busy(source.tab.key)
    assert window._sessions.get(tabs.entries[2].key) is None
    tabs.set_active_tab(2)
    remote = window.main_view_model().remote
    qtbot.waitUntil(lambda: not remote.busy)
    assert remote.snapshot and remote.tab.path == "/srv/team"
    assert window.close()
