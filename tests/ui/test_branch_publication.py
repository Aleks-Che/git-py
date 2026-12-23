"""Publish from the toolbar or branch menu, including cancellation and route refresh."""
from __future__ import annotations

import pygit2
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox
from src.ui.dialogs.publish_branch_dialog import PublishBranchDialog
from src.ui.main_window import MainWindow
from src.utils.config import save_config


@pytest.fixture
def publish_window(qtbot, tmp_path, committed_repo):
    repo = committed_repo.repo
    servers = {}
    for name in ("origin", "mirror", "fork"):
        server = pygit2.init_repository(str(tmp_path / name), bare=True, initial_head="main")
        repo.remotes.create(name, server.path)
        servers[name] = server
    path = tmp_path / "settings.json"
    save_config(path, {"auto_fetch_enabled": False})
    window = MainWindow(config_path=path)
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(10)  # let deferred tab restoration finish before binding the fixture
    window.set_repository(committed_repo)
    errors = []
    vm = window.main_view_model()
    vm.error_occurred.connect(errors.append)
    qtbot.waitUntil(lambda: window._action_push.isEnabled(), timeout=10000)
    yield window, vm, servers, errors
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    window.close()


def _edit_dialog(edit):
    dialog = QApplication.activeModalWidget()
    assert isinstance(dialog, PublishBranchDialog)
    try:
        buttons = dialog.findChild(QDialogButtonBox)
        publish = next(b for b in buttons.buttons() if b.text() == "Publish Branch")
        edit(dialog, publish)
    finally:
        if dialog.isVisible():
            dialog.reject()


def test_cancel_invalid_input_and_explicit_remote_selection(publish_window):
    window, vm, servers, errors = publish_window
    assert window._action_push.text() == "&Publish Branch…"
    seen = []

    def cancel(dialog, publish):
        seen.append(True)
        assert dialog.selection() == ("", "main", False)
        assert not publish.isEnabled()
        dialog._remote.setCurrentText("mirror")
        assert publish.isEnabled()
        for invalid in ("", "HEAD", "refs/heads/topic", "a..b", "-option", "a b", "a.lock"):
            dialog._branch.setText(invalid)
            assert not publish.isEnabled()
        dialog._branch.setText("team/topic")
        assert publish.isEnabled() and not publish.isDefault()
        assert dialog._target.text() == "mirror · refs/heads/team/topic"
        dialog.reject()

    QTimer.singleShot(0, lambda: _edit_dialog(cancel))
    window._action_push.trigger()
    assert seen and not errors and not vm.is_busy()
    assert all(not server.listall_references() for server in servers.values())


def test_repository_switch_closes_publication_form(publish_window):
    window, vm, servers, errors = publish_window
    dismissed = []

    def switch(dialog, publish):
        dialog._remote.setCurrentText("mirror")
        assert publish.isEnabled()
        vm.close_repository()
        dismissed.append(not dialog.isVisible())

    QTimer.singleShot(0, lambda: _edit_dialog(switch))
    window._action_push.trigger()
    assert dismissed == [True] and not errors
    assert all(not server.listall_references() for server in servers.values())


@pytest.mark.parametrize("override", [None, "remote.pushDefault", "branch.main.pushRemote"])
def test_real_dialog_publishes_to_selected_remote_and_refreshes_both_menus(
    publish_window, committed_repo, qtbot, override,
):
    window, vm, servers, errors = publish_window
    repo = committed_repo.repo
    if override:
        repo.config["remote.pushDefault"] = "origin"
        repo.config[override] = "fork"
        vm.branch_panel_view_model().refresh()
    before = {a.text(): a for a in window._left_panel._local_branch_actions("main")}
    assert "Publish Branch…" in before

    def confirm(dialog, publish):
        dialog._remote.setCurrentText("mirror")
        dialog._branch.setText("team/topic")
        dialog._upstream.setChecked(True)
        if override:
            assert dialog._push_note.isVisible() and "fork" in dialog._push_note.text()
        assert publish.isEnabled()
        publish.click()

    QTimer.singleShot(0, lambda: _edit_dialog(confirm))
    if override:
        before["Publish Branch…"].trigger()
    else:
        window._action_push.trigger()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert not errors
    assert servers["mirror"].lookup_branch("team/topic").target == repo.head.target
    assert not servers["fork"].listall_references()
    assert not servers["origin"].listall_references()
    expected = "Push to fork/main" if override else "Push to mirror/team/topic"
    assert window._action_push.text() == "&" + expected
    assert expected in window._action_push.toolTip()
    assert window._action_pull.text() == "&Pull from mirror/team/topic"
    after = {a.text() for a in window._left_panel._local_branch_actions("main")}
    assert expected in after and "Pull from mirror/team/topic" in after
    assert "Publish Branch…" not in after
