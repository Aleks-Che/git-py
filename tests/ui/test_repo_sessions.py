"""Exercise actual repository pages and workers, with SSH replaced by local Git."""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event, get_ident

import pygit2
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QMenu, QStackedWidget
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.main_window import MainWindow
from src.utils.config import save_config
from src.viewmodels.graph_viewmodel import WIP_SHA

_FACTORY = "src.viewmodels.remote_repository_viewmodel.SshTransport"
_LEFT = Qt.MouseButton.LeftButton


def _show_window(qtbot, config):
    win = MainWindow(config)
    win.resize(1160, 760)
    qtbot.addWidget(win)
    win.show()
    qtbot.waitExposed(win)
    return win


@pytest.fixture
def window(qtbot, tmp_path, committed_repo):
    config = tmp_path / "sessions.json"
    save_config(config, {
        "auto_fetch_enabled": False, "worktree_refresh_interval_ms": 60000,
        "use_default_git_credentials": False, "author_name": "Session tester",
        "author_email": "test@example.org", "remote_control_master": False,
    })
    win = _show_window(qtbot, config)
    win.set_repository(committed_repo)
    qtbot.waitUntil(lambda: not win.main_view_model().is_busy())
    return win


def _repository(root: Path, subject: str) -> str:
    repo = pygit2.init_repository(str(root), initial_head="main")
    repo.config["core.autocrlf"] = False
    (root / "hello.txt").write_bytes(subject.encode() + b"\n")
    repo.index.add("hello.txt")
    repo.index.write()
    sig = pygit2.Signature("Tester", "test@example.org", 1700000000, 0)
    tree = repo.index.write_tree()
    return str(repo.create_commit("refs/heads/main", sig, sig, subject, tree, []))


class _DelayedRead(LocalTransport):
    """Block the initial read, leaving the real Git parsing and graph assembly intact."""

    def __init__(self, path):
        super().__init__(path)
        self.started = Event()
        self.release = Event()
        self.thread = None

    def run_batch(self, commands, *, timeout=None):
        self.thread = get_ident()
        self.started.set()
        assert self.release.wait(15), "The foreground UI did not release the SSH read"
        return super().run_batch(commands, timeout=timeout)


def _switch(qtbot, window, index):
    tabs = window._repo_bar._tab_bar
    assert tabs.isEnabled() and tabs.isTabEnabled(index)
    if tabs.isTabVisible(index):
        qtbot.mouseClick(tabs, _LEFT, pos=tabs.tabRect(index).center())
    else:
        # A long SSH name at high DPI can move a neighbour to the overflow menu.
        qtbot.mouseClick(window._repo_bar._more_btn, _LEFT)
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        try:
            hidden = [i for i in range(tabs.count()) if not tabs.isTabVisible(i)]
            action = menu.actions()[hidden.index(index)]
            qtbot.mouseClick(menu, _LEFT, pos=menu.actionGeometry(action).center())
        finally:
            menu.close()
    assert window.repo_tabs_view_model().active_index == index
    assert tabs.currentIndex() == index and tabs.isTabVisible(index)


def _commit(qtbot, window, subject):
    vm = window.main_view_model()
    repo = vm.repository_manager()
    file = Path(repo.path) / "hello.txt"
    file.write_bytes(subject.encode() + b"\n")
    vm.set_selected_commit(WIP_SHA)
    vm.stage_file(file.name)
    form = window._right_panel._commit_input
    form._summary.setText(subject)
    qtbot.waitUntil(lambda: form._commit_button.isVisible() and form._commit_button.isEnabled())
    qtbot.mouseClick(form._commit_button, _LEFT)
    qtbot.waitUntil(lambda: not vm.is_busy() and vm.command_processor().can_undo)
    assert repo.head_commit.message.strip() == subject
    assert window._action_undo.isEnabled()
    assert subject in vm.command_processor().undo_stack_snapshot()[-1]["name"]
    return repo.head_commit.sha


def test_hidden_local_pages_poll_less_and_catch_up_on_return(qtbot, tmp_path, committed_repo):
    config = tmp_path / "monitor.json"
    save_config(config, {"worktree_refresh_interval_ms": 10_000, "auto_fetch_enabled": False})
    win = _show_window(qtbot, config)
    win.set_repository(committed_repo)
    first = win.main_view_model()
    qtbot.waitUntil(lambda: not first.is_busy())
    timer = first._worktree_refresh_timer
    win._on_app_state_changed(Qt.ApplicationState.ApplicationInactive)
    assert timer.isActive() and timer.interval() == 10_000

    other_path = tmp_path / "other"
    _repository(other_path, "Base B")
    win.repo_tabs_view_model().add_tab(str(other_path))
    other = win.main_view_model()
    qtbot.waitUntil(lambda: not other.is_busy())
    assert timer.isActive() and timer.interval() == 15_000
    assert other._worktree_refresh_timer.interval() == 10_000

    # A save in the hidden checkout is picked up before the next regular tick.
    (Path(committed_repo.path) / "hello.txt").write_bytes(b"edited externally\n")
    _switch(qtbot, win, 0)
    assert timer.interval() == 10_000 and other._worktree_refresh_timer.interval() == 15_000
    panel = first.commit_panel_view_model()
    qtbot.waitUntil(lambda: panel.unstaged_paths() == ["hello.txt"], timeout=5000)
    qtbot.waitUntil(lambda: not first.session_workers_running())

    win.showMinimized()
    qtbot.waitUntil(lambda: timer.interval() == 15_000)
    first.stop_worktree_refresh()
    win.showNormal()
    qtbot.waitUntil(lambda: timer.interval() == 10_000)
    assert not timer.isActive() and first._worktree_refresh_worker is None
    assert other._worktree_refresh_timer.interval() == 15_000
    qtbot.waitUntil(lambda: not first.is_busy())
    assert win.close()


def test_hiding_a_page_preserves_a_long_configured_interval(window):
    vm = window.main_view_model()
    timer = vm._worktree_refresh_timer
    window.hide()
    assert timer.isActive() and timer.interval() == 60_000
    window.show()
    assert timer.interval() == 60_000 and vm._worktree_refresh_worker is None


def test_slow_ssh_finishes_on_its_own_page_while_local_commit_succeeds(
    qtbot, window, committed_repo, tmp_path, monkeypatch,
):
    root = tmp_path / "server"
    tip = _repository(root, "SSH only")
    delayed = _DelayedRead(root)
    calls = []

    def transport(target, path, *, control_master):
        calls.append((target, path))
        return delayed if len(calls) == 1 else LocalTransport(root)

    monkeypatch.setattr(_FACTORY, transport)
    tabs = window.repo_tabs_view_model()
    bar = window._repo_bar
    local = window.main_view_model()
    errors = []
    local.error_occurred.connect(errors.append)
    assert isinstance(window._workspace, QStackedWidget)
    local_page = window._workspace.currentWidget()
    local_graph = window._graph_table
    try:
        tabs.add_remote_tab(SshTarget("example.invalid"), "~/server")
        key = tabs.active_tab.key
        ssh_vm = window.main_view_model()
        ssh_page = window._workspace.currentWidget()
        panel = window._remote_panel
        qtbot.waitUntil(delayed.started.is_set)
        assert ssh_vm is not local and ssh_page is not local_page
        assert delayed.thread != get_ident()
        assert bar.session_busy(key) and ssh_vm.remote.busy
        _switch(qtbot, window, 0)
        assert window.main_view_model() is local
        assert window._workspace.currentWidget() is local_page
        assert window._graph_table is local_graph and local_graph.isVisible()
        qtbot.waitUntil(lambda: not window._busy_spinner.isVisible())
        assert not window._busy_spinner.isVisible() and ssh_vm.remote.busy
        sha = _commit(qtbot, window, "Commit while SSH is busy")
        # The local page also loads the new commit's details asynchronously.
        qtbot.waitUntil(lambda: not bar.session_busy(tabs.active_tab.key))
        assert bar.session_busy(key) and ssh_vm.remote.busy
        history = local.command_processor().undo_stack_snapshot()
        window._status.showMessage("Local status")
    finally:
        delayed.release.set()
    qtbot.waitUntil(lambda: not ssh_vm.remote.busy, timeout=15000)
    snapshot = ssh_vm.remote.snapshot
    assert snapshot and snapshot.head == (tip, "main")
    assert panel._graph.row_count() == len(snapshot.rows) == 1
    assert not panel.isVisible() and not bar.session_busy(key)
    assert window._status.currentMessage() == "Local status"
    assert window.main_view_model() is local and local.selected_commit_sha() == sha
    assert local.command_processor().undo_stack_snapshot() == history
    assert committed_repo.head_commit.sha == sha and not errors

    _switch(qtbot, window, 1)
    assert window.main_view_model() is ssh_vm and window._remote_panel is panel
    assert window._workspace.currentWidget() is ssh_page and panel.isVisible()
    assert ssh_vm.remote.snapshot is snapshot and len(calls) == 1
    assert not window._action_undo.isEnabled()
    ssh_vm.remote.select_commit(tip)
    qtbot.waitUntil(lambda: not ssh_vm.remote.busy, timeout=15000)
    assert ssh_vm.remote.commit.sha == tip
    _switch(qtbot, window, 0)
    assert window._action_undo.isEnabled() and local.selected_commit_sha() == sha
    _switch(qtbot, window, 1)
    assert panel._graph.row_count() == 1 and ssh_vm.remote.commit.sha == tip
    assert len(calls) == 2 and ssh_vm.remote.snapshot is snapshot


def test_local_sessions_keep_independent_history_and_menu_undo_redo(qtbot, window, tmp_path):
    second_path = tmp_path / "second"
    second_base = _repository(second_path, "Base B")
    tabs = window.repo_tabs_view_model()
    first = window.main_view_model()
    first_base = first.repository_manager().head_commit.sha
    first_page = window._workspace.currentWidget()
    first_sha = _commit(qtbot, window, "Only A")
    tabs.add_tab(str(second_path))
    qtbot.waitUntil(lambda: not window.main_view_model().is_busy(), timeout=15000)
    second = window.main_view_model()
    assert second is not first
    assert second.command_processor() is not first.command_processor()
    assert second._mutation_pool is not first._mutation_pool
    assert second.repository_manager().head_commit.sha == second_base
    assert not window._action_undo.isEnabled()
    second_page = window._workspace.currentWidget()
    assert second_page is not first_page
    assert _commit(qtbot, window, "Only B") != second_base
    window._action_undo.trigger()
    qtbot.waitUntil(lambda: not second.is_busy() and window._action_redo.isEnabled())
    assert first.repository_manager().head_commit.sha == first_sha
    assert second.repository_manager().head_commit.sha == second_base

    _switch(qtbot, window, 0)
    assert window._workspace.currentWidget() is first_page
    assert window._action_history._processor is first.command_processor()
    assert window._action_undo.isEnabled() and not window._action_redo.isEnabled()
    window._action_undo.trigger()
    qtbot.waitUntil(lambda: not first.is_busy() and window._action_redo.isEnabled())
    assert first.repository_manager().head_commit.sha == first_base

    _switch(qtbot, window, 1)
    assert window._action_history._processor is second.command_processor()
    assert window._action_redo.isEnabled()
    window._action_redo.trigger()
    qtbot.waitUntil(lambda: not second.is_busy() and not window._action_redo.isEnabled())
    assert second.repository_manager().head_commit.message.strip() == "Only B"
    assert second.repository_manager().head_commit.sha != second_base
    assert first.repository_manager().head_commit.sha == first_base
    assert first.command_processor().can_redo

    # Re-opening an existing path selects its original session.
    assert tabs.add_tab(first.repository_manager().path) == 0
    assert tabs.count == 2 and window.main_view_model() is first
    assert window._workspace.currentWidget() is first_page and window._action_redo.isEnabled()
    window._action_redo.trigger()
    qtbot.waitUntil(lambda: not first.is_busy() and not window._action_redo.isEnabled())
    assert first.repository_manager().head_commit.message.strip() == "Only A"
    assert second.repository_manager().head_commit.message.strip() == "Only B"


def test_close_and_reopen_while_ssh_is_running_drops_late_result(
    qtbot, window, tmp_path, monkeypatch,
):
    first_root, second_root = tmp_path / "old", tmp_path / "new"
    _repository(first_root, "Stale result")
    new_tip = _repository(second_root, "Replacement result")
    old, new = _DelayedRead(first_root), _DelayedRead(second_root)
    readers = iter((old, new))
    monkeypatch.setattr(_FACTORY, lambda *a, **kw: next(readers))
    tabs = window.repo_tabs_view_model()
    local = window.main_view_model()
    target, path = SshTarget("example.invalid"), "~/checkout"
    try:
        tabs.add_remote_tab(target, path)
        key = tabs.active_tab.key
        retired = window.main_view_model().remote
        qtbot.waitUntil(old.started.is_set)
        done = QSignalSpy(window.active_page.session.drained)
        window._action_close.trigger()
        assert tabs.count == 1 and window.main_view_model() is local
        assert not window._repo_bar.session_busy(key) and not done.count()
        tabs.add_remote_tab(target, path)
        replacement = window.main_view_model().remote
        qtbot.waitUntil(new.started.is_set)
        assert replacement is not retired and replacement.busy
        old.release.set()
        qtbot.waitUntil(lambda: bool(done.count()), timeout=15000)
        assert replacement.snapshot is None and replacement.busy
        assert window._repo_bar.session_busy(key) and not window._remote_panel._graph.row_count()
    finally:
        old.release.set()
        new.release.set()
    qtbot.waitUntil(lambda: not replacement.busy, timeout=15000)
    assert replacement.snapshot.head == (new_tip, "main")
    assert not window._repo_bar.session_busy(key)


def test_restore_no_selection_waits_for_a_click_before_opening_first_server(
    qtbot, tmp_path, committed_repo, monkeypatch,
):
    calls = []

    def transport(target, path, *, control_master):
        calls.append((target.host, path))
        return LocalTransport(committed_repo.path)

    monkeypatch.setattr(_FACTORY, transport)
    config = tmp_path / "dormant.json"
    save_config(config, {
        "repo_tabs": [
            {"kind": "remote", "host": host, "path": "~/repo"}
            for host in ("first", "second")
        ],
        "active_repo_tab": -1,
        "auto_fetch_enabled": False,
    })
    win = _show_window(qtbot, config)
    tabs = win.repo_tabs_view_model()
    qtbot.waitUntil(lambda: tabs.count == 2)
    assert tabs.active_index == win._repo_bar._tab_bar.currentIndex() == -1
    assert win.active_page.tab is None and not win.main_view_model().remote.busy and not calls
    _switch(qtbot, win, 0)
    qtbot.waitUntil(lambda: not win.main_view_model().remote.busy, timeout=15000)
    assert calls == [("first", "~/repo")]
    assert win._remote_panel.isVisible() and win._remote_panel._graph.row_count() == 2
    assert win.close()

    # Once explicitly selected, only that server is contacted on the next launch.
    restored = _show_window(qtbot, config)
    qtbot.waitUntil(lambda: restored.repo_tabs_view_model().active_index == 0)
    qtbot.waitUntil(lambda: not restored.main_view_model().remote.busy, timeout=15000)
    assert restored.main_view_model().remote.snapshot is not None
    assert calls == [("first", "~/repo"), ("first", "~/repo")]


def test_mixed_tabs_restore_local_and_read_ssh_lazily_without_saving_secrets(
    qtbot, window, tmp_path, committed_repo, monkeypatch,
):
    root = tmp_path / "source"
    tip = _repository(root, "Remote history")
    pygit2.Repository(str(root)).remotes.create(
        "origin", "https://alice:secret-remote-token@example.invalid/git/project",
    )
    local_path = Path(committed_repo.path).resolve().as_posix()
    calls = []

    def transport(target, path, *, control_master):
        calls.append((target, path))
        return LocalTransport(root)

    monkeypatch.setattr(_FACTORY, transport)
    target = SshTarget("example.invalid", "alice", 2222, "/private/never-export-identity")
    remote_path = "~/projects/Проект с пробелами"
    tabs = window.repo_tabs_view_model()
    tabs.add_remote_tab(target, remote_path)
    qtbot.waitUntil(lambda: not window.main_view_model().remote.busy, timeout=15000)
    assert window.main_view_model().remote.snapshot.head == (tip, "main")
    assert len(calls) == 1
    window._repo_bar._tab_bar.moveTab(1, 0)
    _switch(qtbot, window, 1)
    assert tabs.active_path == local_path and window.close()
    config = tmp_path / "sessions.json"
    contents = config.read_text(encoding="utf-8")
    assert "secret-remote-token" not in contents and "never-export-identity" not in contents
    data = json.loads(contents)
    assert data["active_repo_tab"] == 1 and data["recent_repos"] == [local_path]
    assert data["repo_tabs"] == [
        {"kind": "remote", "host": "example.invalid", "user": "alice", "port": 2222,
         "path": remote_path, "from_config": False},
        {"kind": "local", "path": local_path},
    ]

    restored = _show_window(qtbot, config)
    new_tabs = restored.repo_tabs_view_model()
    qtbot.waitUntil(lambda: new_tabs.active_index == 1)
    qtbot.waitUntil(lambda: not restored.main_view_model().is_busy(), timeout=15000)
    assert new_tabs.entries == tabs.entries
    assert restored._graph_table.isVisible() and new_tabs.active_path == local_path
    assert len(calls) == 1
    _switch(qtbot, restored, 0)
    qtbot.waitUntil(lambda: not restored.main_view_model().remote.busy, timeout=15000)
    assert restored.main_view_model().remote.snapshot.head == (tip, "main")
    assert calls[1] == (SshTarget("example.invalid", "alice", 2222), remote_path)
    assert len(calls) == 2
