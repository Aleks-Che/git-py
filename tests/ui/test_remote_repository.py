"""SSH tab integration. No network, user SSH config or real checkout is required."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QDialogButtonBox
from src.core.exceptions import NetworkError
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.dialogs.open_or_clone_dialog import OpenOrCloneDialog
from src.ui.dialogs.open_remote_dialog import OpenRemoteDialog
from src.ui.main_window import MainWindow
from src.utils.config import save_config

_LEFT = Qt.MouseButton.LeftButton
_FACTORY = "src.viewmodels.remote_repository_viewmodel.SshTransport"


def _window(qtbot, tmp_path, **options):
    config = tmp_path / "settings.json"
    save_config(config, {"remote_control_master": False, "auto_fetch_enabled": False, **options})
    window = MainWindow(config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    return window


def _click_item(qtbot, tree, item):
    tree.scrollToItem(item)
    rect = tree.visualItemRect(item).intersected(tree.viewport().rect())
    assert rect.isValid() and tree.itemAt(rect.center()) is item
    qtbot.mouseClick(tree.viewport(), _LEFT, pos=rect.center())


def _wait(qtbot, vm):
    qtbot.waitUntil(lambda: not vm.busy, timeout=15000)


def test_open_from_plus_graph_staged_unstaged_and_commit(
    qtbot, tmp_path, monkeypatch, committed_repo,
):
    root = Path(committed_repo.path)
    file = root / "hello.txt"
    file.write_bytes(b"index\n")
    index = committed_repo.repo.index
    index.add("hello.txt")
    index.write()
    file.write_bytes(b"worktree\r\n")
    committed_repo.repo.remotes.create("origin", "https://alex:secret@example.org/project")
    tip = committed_repo.head_commit.sha
    committed_repo.repo.create_reference("refs/tags/release", committed_repo.repo.head.target)
    ssh_config = tmp_path / "config"
    ssh_config.write_text("Host forge\n  HostName git.example.org\n  User alex\n  Port 2222\n")
    win = _window(qtbot, tmp_path, graph_history_limit=1)
    vm = win.main_view_model().remote
    panel = win._remote_panel
    calls = []

    def transport(target, path, *, control_master):
        calls.append((target, path, threading.get_ident()))
        return LocalTransport(root)

    def accept(dialog):
        dialog._remote_path_edit.setText("~/a b/Проект")
        dialog._button_box.button(QDialogButtonBox.StandardButton.Ok).click()
        return dialog.result()

    monkeypatch.setattr(_FACTORY, transport)
    monkeypatch.setattr(OpenOrCloneDialog, "choice", lambda self: "remote")
    monkeypatch.setattr("src.ui.main_window.OpenRemoteDialog",
                        lambda parent: OpenRemoteDialog(parent, ssh_config_path=ssh_config))
    monkeypatch.setattr(OpenRemoteDialog, "exec", accept)
    win._repo_bar._add_btn.click()
    assert panel.isVisible() and win._repo_bar._spin_timer.isActive()
    _wait(qtbot, vm)
    assert vm.snapshot is not None, panel._notice.text()
    assert panel._server.text() == "alex@forge:2222" and calls[0][0].from_config
    assert panel._directory.text() == calls[0][1] == "~/a b/Проект"
    assert panel._graph.row_count() == 2 and vm.graph.truncated_count == 1
    assert "secret" not in vm.branches.remotes()[0].url
    assert not panel._graph.acceptDrops() and not win._action_push.isEnabled()
    assert not win._terminal.isVisible() and not win._repo_bar._spin_timer.isActive()
    panel._graph._truncation_label.linkActivated.emit("load-more")
    _wait(qtbot, vm)
    assert panel._graph.row_count() == 3 and not vm.graph.truncated_count
    for i, data in enumerate((b"worktree\r\n", b"index\n")):
        _click_item(qtbot, panel._files, panel._files.topLevelItem(i).child(0))
        _wait(qtbot, vm)
        assert panel._diff.isVisible() and vm.preview.staged == bool(i)
        assert ("+" + data.decode().strip()) in vm.preview.patch
        panel._toggle.click()
        _wait(qtbot, vm)
        assert panel._file.isVisible() and panel._file.isReadOnly()
        assert vm.preview.content.data == data
        panel._file.setFocus()
        qtbot.keyClick(panel._file, Qt.Key.Key_Escape)
        assert vm.preview is None and panel._graph.isVisible()

    cfg = panel._graph._cfg
    pos = QPoint(panel._graph.width() - 50, cfg.header_height + 3 * cfg.row_height // 2)
    qtbot.mouseClick(panel._graph, _LEFT, pos=pos)
    _wait(qtbot, vm)
    assert vm.commit.sha == tip and "greet the world" in panel._details.toPlainText()
    assert panel._graph.selected_shas() == [tip]
    _click_item(qtbot, panel._files, panel._files.topLevelItem(0).child(0))
    _wait(qtbot, vm)
    assert "+hello, world" in vm.preview.patch
    panel._changes.click()
    assert vm.commit is None and vm.preview is None and panel._graph.isVisible()
    tag = panel._refs.findItems("release", Qt.MatchFlag.MatchRecursive)[0]
    _click_item(qtbot, panel._refs, tag)
    _wait(qtbot, vm)
    assert vm.commit.sha == tip and panel._graph.selected_shas() == [tip]
    assert all(t != threading.get_ident() for _, _, t in calls)
    assert file.read_bytes() == b"worktree\r\n"
    assert committed_repo.head_commit.sha == tip
    assert win.close()
    saved = (tmp_path / "settings.json").read_text(encoding="utf-8")
    assert "forge" in saved and "secret" not in saved and "identity_file" not in saved


def test_file_menu_offline_retry_refresh_then_close(qtbot, tmp_path, monkeypatch, tmp_git_repo):
    win = _window(qtbot, tmp_path)
    panel = win._remote_panel
    vm = win.main_view_model().remote
    errors = []
    win.main_view_model().error_occurred.connect(errors.append)

    def accept(dialog):
        dialog._use_config.setChecked(False)
        dialog._host_edit.setText("ci.example.org")
        dialog._remote_path_edit.setText("/srv/project")
        dialog._on_accept()
        return dialog.result()

    def offline(*args, **kwargs):
        raise NetworkError("Server unavailable")

    monkeypatch.setattr(_FACTORY, offline)
    monkeypatch.setattr("src.ui.main_window.OpenRemoteDialog",
                        lambda parent: OpenRemoteDialog(parent, ssh_config_path=tmp_path / "none"))
    monkeypatch.setattr(OpenRemoteDialog, "exec", accept)
    win._action_open_remote.trigger()
    _wait(qtbot, vm)
    assert vm.snapshot is None and errors == ["Server unavailable"]
    assert panel._notice.isVisible() and panel._refresh.text() == "Retry"
    assert win._action_close.isEnabled() and not win._action_push.isEnabled()
    monkeypatch.setattr(_FACTORY, lambda *a, **kw: LocalTransport(tmp_git_repo))
    panel._refresh.click()
    _wait(qtbot, vm)
    assert vm.snapshot and not vm.snapshot.rows and "No commits" in panel._head.text()
    (tmp_git_repo / "test.bin").write_bytes(b"binary\0")
    panel._refresh.click()
    _wait(qtbot, vm)
    assert vm.snapshot.rows[0]["sha"] == "WIP"
    _click_item(qtbot, panel._files, panel._files.topLevelItem(0).child(0))
    _wait(qtbot, vm)
    panel._toggle.click()
    _wait(qtbot, vm)
    assert "Binary file" in panel._file.toPlainText()
    win._action_close.trigger()
    assert vm.snapshot is None and not vm.busy and not panel.isVisible()
    assert not panel._file.toPlainText() and not panel._graph.row_count()


def test_server_shell_to_window_without_network(qtbot, tmp_path, ssh_shell, committed_repo):
    """Run the exact SSH command locally through sh, including framing and quoting."""
    path = "кириллица '$(echo test)' [x].txt"
    (Path(committed_repo.path) / path).write_bytes(b"literal path\r\n")
    calls = ssh_shell
    win = _window(qtbot, tmp_path)
    vm = win.main_view_model().remote
    win.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/repo")
    _wait(qtbot, vm)
    assert vm.snapshot and len(calls) == 2, win._remote_panel._notice.text()
    assert vm.snapshot.head == (committed_repo.head_commit.sha, "main")
    vm.open_file(path, content=True)
    _wait(qtbot, vm)
    assert vm.preview and vm.preview.content.data == b"literal path\r\n"
    assert len(calls) == 3


def test_close_sibling_preserves_ssh_preview(qtbot, tmp_path, monkeypatch, committed_repo):
    monkeypatch.setattr(_FACTORY, lambda *args, **kw: LocalTransport(committed_repo.path))
    win = _window(qtbot, tmp_path)
    win.set_repository(committed_repo)
    tabs = win.repo_tabs_view_model()
    tabs.add_remote_tab(SshTarget("first"), "~/project")
    vm = win.main_view_model().remote
    _wait(qtbot, vm)
    vm.open_file("hello.txt", content=True)
    _wait(qtbot, vm)
    preview = vm.preview
    assert preview and len(tabs.entries) == 2
    tabs.remove_tab(0)
    assert tabs.active_index == 0 and vm.tab == tabs.active_tab
    assert vm.preview is preview and not vm.busy and win._remote_panel._file.isVisible()


def test_leave_slow_ssh_tab_without_delivering_error_to_local(
    qtbot, tmp_path, monkeypatch, committed_repo,
):
    entered, release = threading.Event(), threading.Event()

    def offline(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        raise NetworkError("Old server unavailable")

    monkeypatch.setattr(_FACTORY, offline)
    win = _window(qtbot, tmp_path)
    win.set_repository(committed_repo)
    tabs = win.repo_tabs_view_model()
    vm = win.main_view_model()
    errors = []
    vm.error_occurred.connect(errors.append)
    try:
        tabs.add_remote_tab(SshTarget("offline"), "~/repo")
        remote_vm = win.main_view_model()
        remote_errors = []
        remote_vm.error_occurred.connect(remote_errors.append)
        qtbot.waitUntil(entered.is_set)
        assert remote_vm.remote.busy and win._repo_bar._spin_timer.isActive()
        assert not tabs.locked and not win._action_fetch.isEnabled()
        win._repo_bar._tab_bar.setCurrentIndex(0)
        qtbot.waitUntil(lambda: not vm.is_busy())
        assert not vm.remote.tab and not vm.remote.busy
        assert win._graph_table.isVisible() and win._action_fetch.isEnabled()
        assert win._repo_bar._spin_timer.isActive() and not win._busy_spinner.isVisible()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not remote_vm.remote.busy)
    assert remote_errors == ["Old server unavailable"]
    assert not win._repo_bar._spin_timer.isActive()
    assert not errors and vm.repository_manager().path == committed_repo.path
    assert not win._remote_panel.isVisible() and not win._busy_spinner.isVisible()
