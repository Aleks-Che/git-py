"""Real Pull from both entry points, through the modal review and mutation queue."""
from pathlib import Path

import pygit2
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from src.ui.dialogs.pull_dialog import PullDialog
from src.ui.main_window import MainWindow
from src.utils.config import save_config


def _advance(repo, path, text):
    parent = repo.head.peel()
    tree = repo.TreeBuilder(parent.tree)
    tree.insert(path, repo.create_blob(text.encode()), pygit2.GIT_FILEMODE_BLOB)
    return repo.create_commit("HEAD", parent.author, parent.author, text, tree.write(), [parent.id])


@pytest.mark.parametrize("route", ["toolbar", "branch", "cancel", "stale", "up-to-date"])
def test_pull_through_main_window(
    qtbot, tmp_path, monkeypatch, committed_repo, route,
):
    server = pygit2.init_repository(str(tmp_path / "mirror"), bare=True, initial_head="release")
    repo = committed_repo.repo
    remote = repo.remotes.create("mirror", server.path)
    remote.push(["refs/heads/main:refs/heads/release"])
    remote.fetch()
    repo.branches.local["main"].upstream = repo.branches.remote["mirror/release"]
    if route != "up-to-date":
        _advance(server, "server.txt", "incoming")
    if route == "branch":
        local = _advance(repo, "local.txt", "outgoing")
        repo.reset(local, pygit2.GIT_RESET_HARD)
    before = repo.head.target
    tip = server.head.target
    cfg = tmp_path / "app.json"
    save_config(cfg, {"theme": "light", "auto_fetch_enabled": False})
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    vm = window.main_view_model()
    vm.stop_worktree_refresh()
    events, errors, dialogs = [], [], []
    vm.busy_changed.connect(lambda busy: events.append((busy, vm.active_remote_operation)))
    vm.error_occurred.connect(errors.append)
    original = PullDialog.exec

    def review(dialog):
        def choose():
            try:
                assert QApplication.activeModalWidget() is dialog
                if route == "toolbar":
                    vm.refresh_state()  # activation while reading the dialog
                assert not vm.is_busy() and repo.head.target == before
                assert repo.branches.remote["mirror/release"].target == tip
                assert dialog._source.text() == "mirror/release"
                assert dialog._target.text() == "main"
                assert dialog._fetched.text() == str(tip)[:12]
                dialogs.append(dialog._title.text())
                if route in ("up-to-date", "cancel"):
                    dialog._cancel.click()
                else:
                    if route == "branch":
                        assert not dialog._confirm.isEnabled()
                        dialog._merge.click()
                    else:
                        dialog._ff_only.click()
                    if route == "stale":
                        repo.branches.remote["mirror/release"].set_target(before)
                    dialog._confirm.click()
            finally:
                if dialog.isVisible():
                    dialog.reject()
        QTimer.singleShot(0, choose)
        return original(dialog)

    monkeypatch.setattr(PullDialog, "exec", review)
    if route == "branch":
        actions = {a.text(): a for a in window._left_panel._local_branch_actions("main")}
        actions["Pull from mirror/release"].trigger()
    else:
        window._git_toolbar.buttons["pull"].click()
    assert vm.is_busy() and not window._action_pull.isEnabled()
    assert not window.close()
    qtbot.waitUntil(lambda: bool(dialogs or errors) and not vm.is_busy(), timeout=12000)
    assert len(dialogs) == 1, errors
    assert window._action_pull.isEnabled()
    assert not vm.checkout_activity and vm.active_remote_operation is None
    starts = [name for busy, name in events if busy and name]
    assert starts == ["pull"] * (1 if route in ("up-to-date", "cancel") else 2)
    if route == "stale":
        assert errors and "out of date" in errors[-1]
    else:
        assert not errors
    if route in ("toolbar", "branch"):
        assert vm.command_processor().can_undo
        assert (Path(repo.workdir) / "server.txt").read_bytes() == b"incoming"
        if route == "branch":
            assert repo.head.peel().parent_ids == [before, tip]
        else:
            assert repo.head.target == tip
        vm.undo()
        qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
        assert repo.head.target == before
        assert not (Path(repo.workdir) / "server.txt").exists()
    else:
        assert repo.head.target == before and not vm.command_processor().can_undo
    assert window.close()
    server.free()
