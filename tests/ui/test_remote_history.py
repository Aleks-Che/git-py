"""R5 graph, references, editor and recovery in real Qt SSH tabs."""
from __future__ import annotations

import subprocess

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QInputDialog, QMenu, QMessageBox
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.main_window import MainWindow
from src.utils.config import save_config


def _wait(qtbot, vm):
    qtbot.waitUntil(lambda: not vm.busy, timeout=60000)


def _window(qtbot, tmp_path, monkeypatch, local=None):
    if local:
        monkeypatch.setattr(
            "src.viewmodels.remote_repository_viewmodel.SshTransport",
            lambda *a, **k: LocalTransport(local),
        )
    monkeypatch.setattr(QMessageBox, "exec", lambda d: QMessageBox.StandardButton.Yes)
    config = tmp_path / "options.json"
    save_config(config, {"auto_fetch_enabled": False, "remote_control_master": False})
    win = MainWindow(config)
    qtbot.addWidget(win)
    win.resize(1320, 770)
    win.show()
    qtbot.waitExposed(win)
    win.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/repo")
    vm = win.main_view_model().remote
    _wait(qtbot, vm)
    panel = win._remote_panel
    assert vm.snapshot, panel._notice.text()
    return win, vm, panel


def _branch_action(qtbot, panel, prefix, branch="feature"):
    tree = panel._refs
    group = tree.topLevelItem(0)
    item = next(group.child(i) for i in range(group.childCount())
                if group.child(i).text(0) == branch)

    def choose():
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        try:
            action = next(a for a in menu.actions() if a.text().startswith(prefix))
            assert action.isEnabled()
            point = menu.actionGeometry(action).center()
            qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=point)
        finally:
            menu.close()

    QTimer.singleShot(20, panel, choose)
    tree.customContextMenuRequested.emit(tree.visualItemRect(item).center())


def _open_editor(qtbot, panel, vm, row=0):
    files = panel._conflict_panel._files
    assert files.isVisible() and files.isEnabled(), panel._notice.text()
    point = files.visualItemRect(files.item(row)).center()
    qtbot.mouseClick(files.viewport(), Qt.MouseButton.LeftButton, pos=point)
    _wait(qtbot, vm)
    editor = panel._conflict_editor
    assert editor and editor.isVisible(), panel._notice.text()
    return editor


def _commit_action(panel, prefix):
    panel._revision_menu.aboutToShow.emit()
    action = next(a for a in panel._revision_menu.actions() if a.text().startswith(prefix))
    assert action.isEnabled()
    action.trigger()


def test_branch_merge_manual_result_over_shell(
    qtbot, tmp_path, monkeypatch, ssh_diverged, ssh_shell,
):
    file, git = ssh_diverged
    main, feature = git("rev-parse", "main"), git("rev-parse", "feature")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch)
    panel._summary.setText("Keep my draft")
    _branch_action(qtbot, panel, "Merge")
    assert vm.writing and not panel._refresh.isEnabled()
    _wait(qtbot, vm)
    assert panel._conflict_panel.operation() == "merge", panel._notice.text()
    assert not panel._form.isVisible() and not win._action_undo.isEnabled()
    assert panel._conflict_panel._files.count() == 1
    editor = _open_editor(qtbot, panel, vm)
    assert editor.viewmodel.snapshot.base == b"common\n"
    assert editor.viewmodel.snapshot.ours == b"main side\n"
    assert editor.viewmodel.snapshot.theirs == b"feature side\n"
    editor.set_result_text("Both · принято\n")
    save = editor._button_box.button(QDialogButtonBox.StandardButton.Ok)
    assert save.isEnabled()
    save.click()
    assert vm.writing and not editor.isEnabled()
    _wait(qtbot, vm)
    assert vm.can_write and panel._form.isVisible(), panel._notice.text()
    assert not panel._conflict_panel.isVisible() and not editor.isVisible()
    assert panel._summary.text() == "Keep my draft"
    assert win._action_undo.isEnabled() and git("log", "-1", "--format=%P") == f"{main} {feature}"
    assert git("log", "-1", "--format=%s") == "Merge feature into main"
    assert file.read_bytes() == "Both · принято\n".encode()
    assert ssh_shell and all("принято" not in argv for argv in ssh_shell)
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert git("rev-parse", "HEAD") == main and file.read_bytes() == b"main side\n"


def test_carry_draft_between_files_and_finish_once(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    extra = file.parent / "other.txt"
    for branch in ("feature", "main"):
        git("checkout", "-q", branch)
        extra.write_bytes(branch.encode() + b"\n")
        git("add", extra.name)
        git("commit", "-qm", "add other")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    _branch_action(qtbot, panel, "Merge")
    _wait(qtbot, vm)
    assert vm.conflict_state()["conflicting_paths"] == [extra.name, file.name]
    editor = _open_editor(qtbot, panel, vm)
    editor.set_result_text("draft for other\n")
    _open_editor(qtbot, panel, vm, 1)
    editor.set_result_text("draft for story\n")
    editor._on_mark_resolved()
    _wait(qtbot, vm)
    assert vm.conflict_state()["conflicting_paths"] == [extra.name], panel._notice.text()
    assert not win._action_undo.isEnabled() and not editor.isVisible()
    _open_editor(qtbot, panel, vm)
    assert editor.result_text() == "draft for other\n"
    editor._on_mark_resolved()
    _wait(qtbot, vm)
    assert vm.can_write and win._action_undo.isEnabled(), panel._notice.text()
    assert git("show", "HEAD:story.txt") == "draft for story"
    assert git("show", "HEAD:other.txt") == "draft for other"
    assert git("rev-list", "--merges", "--count", "HEAD") == "1"


def test_rebase_external_continue_and_abort(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    tip = git("rev-parse", "main")
    _branch_action(qtbot, panel, "Rebase")
    _wait(qtbot, vm)
    assert panel._conflict_panel.operation() == "rebase", panel._notice.text()
    panel._conflict_panel._abort_btn.click()
    _wait(qtbot, vm)
    assert vm.can_write and vm.snapshot.head == (tip, "main"), panel._notice.text()
    _branch_action(qtbot, panel, "Rebase")
    _wait(qtbot, vm)
    file.write_bytes(b"external\n")
    git("add", file.name)
    panel._conflict_panel._continue_btn.click()
    _wait(qtbot, vm)
    assert vm.can_write and not panel._conflict_panel.isVisible(), panel._notice.text()
    assert git("show", "HEAD:story.txt") == "external"
    assert git("rev-parse", "HEAD^") == git("rev-parse", "feature")
    assert win.close()


def test_revision_pick_and_stale_editor_draft(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    vm.select_commit(git("rev-parse", "feature"))
    _wait(qtbot, vm)
    _commit_action(panel, "Cherry-pick")
    _wait(qtbot, vm)
    assert panel._conflict_panel.operation() == "cherry-pick", panel._notice.text()
    editor = _open_editor(qtbot, panel, vm)
    editor.set_result_text("manual result\n")
    editor.request_close()
    editor = _open_editor(qtbot, panel, vm)
    assert editor.result_text() == "manual result\n"
    file.write_bytes(b"external\n")
    editor._on_mark_resolved()
    _wait(qtbot, vm)
    assert editor.isVisible() and editor.result_text() == "manual result\n"
    assert file.read_bytes() == b"external\n" and panel._notice.isVisible()
    assert not win._action_undo.isEnabled() and not panel._conflict_panel.isEnabled()
    panel._refresh.click()
    _wait(qtbot, vm)
    assert editor.result_text() == "manual result\n" and panel._reload_file.isEnabled()
    panel._reload_file.click()
    _wait(qtbot, vm)
    assert editor.viewmodel.snapshot.worktree == b"external\n"
    assert editor.result_text() != "manual result\n"
    git("add", file.name)
    panel._refresh.click()
    _wait(qtbot, vm)
    assert not editor.isVisible() and panel._conflict_panel._continue_btn.isEnabled()
    panel._conflict_panel._continue_btn.click()
    _wait(qtbot, vm)
    assert vm.can_write and git("show", "HEAD:story.txt") == "external", panel._notice.text()


def test_reopen_delete_modify_and_confirm_deletion(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    git("checkout", "-qb", "removed", "main^")
    git("rm", file.name)
    git("commit", "-qm", "deleted")
    git("checkout", "-q", "main")
    result = subprocess.run(
        ["git", "-C", str(file.parent), "merge", "removed"], capture_output=True,
    )
    assert result.returncode == 1
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    _open_editor(qtbot, panel, vm)
    assert panel._delete_conflict.isVisible()
    panel._delete_conflict.click()
    _wait(qtbot, vm)
    assert vm.can_write and not file.exists() and not git("status", "--porcelain")
    assert win.close()


@pytest.mark.parametrize("deleted", [True, False])
def test_binary_choose_deleted_or_empty(qtbot, tmp_path, monkeypatch, ssh_diverged, deleted):
    file, git = ssh_diverged
    git("checkout", "-q", "feature")
    if deleted:
        git("rm", file.name)
    else:
        file.write_bytes(b"")
    git("commit", "-qam", "incoming")
    git("checkout", "-q", "main")
    file.write_bytes(b"binary\0main")
    git("commit", "-qam", "binary")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    _branch_action(qtbot, panel, "Merge")
    _wait(qtbot, vm)
    editor = _open_editor(qtbot, panel, vm)
    assert editor.is_binary() and editor.viewmodel.snapshot.theirs_missing == deleted
    editor._accept_theirs_btn.click()
    editor._button_box.button(QDialogButtonBox.StandardButton.Ok).click()
    _wait(qtbot, vm)
    assert vm.can_write and not git("status", "--short"), panel._notice.text()
    assert file.exists() != deleted
    if not deleted:
        assert file.read_bytes() == b""
    assert win.close()


def test_menu_squash_drop_and_revert(qtbot, tmp_path, monkeypatch, interactive_history):
    root, git = interactive_history
    for name in ("extra", "next"):
        (root / name).write_bytes(b"row\n")
        git("add", name)
        git("commit", "-qm", name)
    tip, parent = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, root)
    vm.select_commit(tip)
    _wait(qtbot, vm)
    panel._graph._extend_selection_to(parent)
    monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *a: ("Combined", True))
    _commit_action(panel, "Squash")
    _wait(qtbot, vm)
    assert git("log", "-1", "--format=%s") == "Combined", panel._notice.text()
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert vm.snapshot.head == (tip, "main")
    vm.select_commit(tip)
    _wait(qtbot, vm)
    _commit_action(panel, "Drop")
    _wait(qtbot, vm)
    assert vm.snapshot.head == (parent, "main")
    vm.select_commit(parent)
    _wait(qtbot, vm)
    _commit_action(panel, "Revert")
    _wait(qtbot, vm)
    assert git("rev-parse", "HEAD^") == parent and not (root / "extra").exists()
    assert win.close()
