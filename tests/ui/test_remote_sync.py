"""R7. Drive the Remote menu, toolbar and dialogs on an SSH repository page."""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QToolButton
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.dialogs.publish_branch_dialog import PublishBranchDialog
from src.ui.dialogs.pull_dialog import PullDialog
from src.ui.dialogs.remote_manage_dialog import RemoteManageDialog
from src.ui.main_window import MainWindow
from src.utils.config import save_config

_FACTORY = "src.viewmodels.remote_repository_viewmodel.SshTransport"


def _window(qtbot, tmp_path, monkeypatch, checkout=None):
    if checkout:
        monkeypatch.setattr(_FACTORY, lambda *args, **kw: LocalTransport(checkout))
    config = tmp_path / "settings.json"
    save_config(config, {"remote_control_master": False, "auto_fetch_enabled": False})
    win = MainWindow(config)
    qtbot.addWidget(win)
    win.resize(1320, 770)
    win.show()
    qtbot.waitExposed(win)
    win.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/linear history")
    main = win.main_view_model()

    def wait():
        qtbot.waitUntil(lambda: not (main.is_busy() or main.remote.busy), timeout=90000)

    wait()
    assert main.remote.snapshot, win._remote_panel._notice.text()
    return win, main, wait


def _button(win, action):
    return next(
        b for b in win._remote_panel.findChildren(QToolButton) if b.defaultAction() is action
    )


def test_review_decline_then_accept_pull_over_shell(
    qtbot, tmp_path, monkeypatch, ssh_upstream, ssh_shell,
):
    _, git, _ = ssh_upstream
    win, main, wait = _window(qtbot, tmp_path, monkeypatch)
    before = git("rev-parse", "HEAD")
    pull = _button(win, win._action_pull)
    assert pull.isEnabled() and pull.isVisible() and "SSH keys" in pull.toolTip()
    assert "origin/main" in pull.toolTip()
    previews = []
    errors = []
    main.error_occurred.connect(errors.append)

    def choose(dialog):
        assert not main.is_busy() and main.remote.can_write
        assert "example.invalid" in dialog.windowTitle()
        assert dialog._source.text() == "origin/main"
        previews.append(dialog._counts.text())
        if len(previews) == 1:
            return QDialog.DialogCode.Rejected
        dialog._ff_only.click()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(PullDialog, "exec", choose)
    pull.click()
    assert not pull.isEnabled() and not win._action_manage_remotes.isEnabled()
    wait()
    assert not errors and previews and git("rev-parse", "HEAD") == before
    assert "1 incoming" in pull.toolTip()
    pull.click()
    wait()
    assert len(previews) == 2 and git("rev-parse", "HEAD") == git("rev-parse", "main"), errors
    assert win._action_undo.isEnabled() and main._pending_pull is None
    win._action_undo.trigger()
    wait()
    assert git("rev-parse", "HEAD") == before
    win._action_redo.trigger()
    wait()
    assert git("rev-parse", "HEAD") == git("rev-parse", "main")
    assert len([cmd for cmd in ssh_shell if "--progress" in cmd]) == 2
    assert not errors and not win._remote_panel._progress.isVisible()


def test_publish_then_push_and_background_progress(qtbot, tmp_path, monkeypatch, ssh_upstream):
    root, git, bare = ssh_upstream
    git("checkout", "-qb", "topic")
    win, main, wait = _window(qtbot, tmp_path, monkeypatch, root)
    push = _button(win, win._action_push)
    assert push.isEnabled() and "Publish" in push.text() and not win._action_pull.isEnabled()
    events = []
    main.branch_published.connect(events.append)

    def publish(dialog):
        assert "example.invalid" in dialog.windowTitle()
        dialog._branch.setText("review/discount")
        dialog._upstream.setChecked(True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(PublishBranchDialog, "exec", publish)
    push.click()
    wait()
    assert events and git("rev-parse", "--abbrev-ref", "@{u}") == "origin/review/discount"
    assert "review/discount" in push.toolTip() and win._action_pull.isEnabled()
    assert not win._action_undo.isEnabled()
    (root / "two").write_bytes(b"edited on the server\n")
    git("commit", "-qam", "another change")
    main.remote.refresh()
    wait()
    hold = threading.Event()
    real = LocalTransport.run_network

    def transfer(transport, args, **kwargs):
        kwargs["progress"](43)
        assert hold.wait(30)
        return real(transport, args, **kwargs)

    monkeypatch.setattr(LocalTransport, "run_network", transfer)
    progress = win._remote_panel._progress
    try:
        push.click()
        qtbot.waitUntil(lambda: progress.isVisible() and progress.value() == 43, timeout=30000)
        assert not push.isEnabled() and not win._action_fetch.isEnabled()
        assert win._repo_bar._spin_timer.isActive()
    finally:
        hold.set()
        wait()
    assert not progress.isVisible() and push.isEnabled()
    assert git("-C", str(bare), "rev-parse", "review/discount") == git("rev-parse", "HEAD")


def test_manage_dialog_follows_async_add_remove_and_undo(
    qtbot, tmp_path, monkeypatch, ssh_upstream,
):
    root, git, bare = ssh_upstream
    git("remote", "remove", "origin")
    win, main, wait = _window(qtbot, tmp_path, monkeypatch, root)
    assert win._action_manage_remotes.isEnabled() and not win._action_fetch.isEnabled()
    seen = []

    def manage(dialog):
        assert "example.invalid" in dialog.windowTitle() and not dialog._table.rowCount()
        dialog.add_requested.emit("team", bare.as_posix())
        assert not dialog.isEnabled()
        wait()
        assert dialog.isEnabled() and dialog._table.rowCount() == 1
        assert dialog._table.item(0, 0).text() == "team"
        dialog.remove_requested.emit("team")
        wait()
        assert dialog.isEnabled() and not dialog._table.rowCount()
        seen.append(True)
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(RemoteManageDialog, "exec", manage)
    _button(win, win._action_manage_remotes).click()
    assert seen and not main.list_remotes()
    win._action_undo.trigger()
    wait()
    assert win._action_fetch.isEnabled() and main.list_remotes()[0].name == "team"
    main.add_remote("mirror", bare.as_posix())
    wait()
    assert not main.remote_targets().fetch
    monkeypatch.setattr(QInputDialog, "getItem", lambda *args: ("mirror", True))
    win._action_fetch.trigger()
    wait()
    assert git("branch", "-r") == "mirror/main"


def test_fetch_other_remote_in_narrow_window(qtbot, tmp_path, monkeypatch, ssh_upstream):
    root, git, bare = ssh_upstream
    git("remote", "add", "fork", bare.as_posix())
    win, main, wait = _window(qtbot, tmp_path, monkeypatch, root)
    panel = win._remote_panel
    win.resize(880, 660)
    fetch = _button(win, win._action_fetch)
    qtbot.waitUntil(lambda: panel._server.geometry().bottom() < fetch.geometry().top())
    assert win.width() == 880
    assert panel._refresh.geometry().right() < panel.width()
    assert main.remote_targets().fetch == "origin"
    refs = panel._refs
    group = next(refs.topLevelItem(i) for i in range(refs.topLevelItemCount())
                 if refs.topLevelItem(i).text(0) == "Remotes")
    item = group.child(0)
    assert "fork" in item.text(0)

    def choose():
        menu = QApplication.activePopupWidget()
        try:
            action = menu.actions()[0]
            assert action.text() == "Fetch from fork"
            point = menu.actionGeometry(action).center()
            qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=point)
        finally:
            menu.close()

    QTimer.singleShot(30, refs, choose)
    refs.customContextMenuRequested.emit(refs.visualItemRect(item).center())
    wait()
    assert git("branch", "-r") == "fork/main"
    assert main.remote_targets().fetch == "origin"


def test_pull_review_waits_for_its_own_tab(
    qtbot, tmp_path, monkeypatch, ssh_upstream, committed_repo,
):
    root, git, _ = ssh_upstream
    win, main, wait = _window(qtbot, tmp_path, monkeypatch, root)
    tabs = win.repo_tabs_view_model()
    original = git("rev-parse", "HEAD")
    started, release = threading.Event(), threading.Event()
    real = LocalTransport.run_network
    reviews = []

    def pause(transport, args, **kwargs):
        started.set()
        assert release.wait(45)
        return real(transport, args, **kwargs)

    def cancel(dialog):
        reviews.append((win.main_view_model(), dialog._source.text()))
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(LocalTransport, "run_network", pause)
    monkeypatch.setattr(PullDialog, "exec", cancel)
    win._action_pull.trigger()
    try:
        qtbot.waitUntil(started.is_set, timeout=30000)
        assert tabs.add_tab(str(committed_repo.path)) == 1
        local = win.main_view_model()
        assert local is not main and local.remote.tab is None
        assert main.remote.writing and not main.remote.can_write
        tabs.remove_tab(0)
        assert tabs.count == 2
    finally:
        release.set()
        wait()
    assert not reviews and main._pending_pull and local._pending_pull is None
    tabs.set_active_tab(0)
    qtbot.waitUntil(lambda: len(reviews) == 1, timeout=5000)
    assert reviews == [(main, "origin/main")] and main._pending_pull is None
    assert git("rev-parse", "HEAD") == original
    assert git("rev-parse", "origin/main") == git("rev-parse", "main")
    assert not main.command_processor().can_undo and not local.command_processor().can_undo
