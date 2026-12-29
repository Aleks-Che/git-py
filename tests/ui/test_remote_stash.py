"""R6. Exercise real widgets, workers, Git repositories and SSH shell commands."""
from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QApplication, QInputDialog, QMenu, QMessageBox
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.main_window import MainWindow
from src.utils.config import save_config


def _wait(qtbot, vm):
    qtbot.waitUntil(lambda: not vm.busy, timeout=90000)


def _window(qtbot, tmp_path, monkeypatch, local=None):
    if local:
        monkeypatch.setattr(
            "src.viewmodels.remote_repository_viewmodel.SshTransport",
            lambda *a, **k: LocalTransport(local),
        )
    monkeypatch.setattr(QMessageBox, "exec", lambda d: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: ("Tax on delivery", True))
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


def _action(menu, prefix):
    menu.aboutToShow.emit()
    action = next(a for a in menu.actions() if a.text().startswith(prefix))
    assert action.isEnabled()
    action.trigger()


def _context(qtbot, tree, item, prefix):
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

    QTimer.singleShot(20, tree, choose)
    tree.customContextMenuRequested.emit(tree.visualItemRect(item).center())


def _stash(panel, index=0):
    refs = panel._refs
    return next(refs.topLevelItem(i) for i in range(refs.topLevelItemCount())
                if refs.topLevelItem(i).text(0) == "Stash").child(index)


def test_push_preview_untracked_restore_and_redo_over_shell(
    qtbot, tmp_path, monkeypatch, ssh_diverged, ssh_shell,
):
    file, git = ssh_diverged
    file.write_bytes(b"index\n")
    git("add", file.name)
    file.write_bytes(b"worktree\n")
    note = file.parent / "notes.md"
    note.write_bytes(b"private new file\n")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch)
    panel._summary.setText("Keep this draft")
    assert win._action_stash_push.isEnabled() and panel._stash.isEnabled()
    _action(panel._stash_menu, "Stash all")
    assert vm.writing and not panel._stash.isEnabled() and not win._action_stash_push.isEnabled()
    _wait(qtbot, vm)
    assert vm.can_write and not git("status", "--short"), panel._notice.text()
    assert "Tax on delivery" in _stash(panel).text(0) and not note.exists()
    assert panel._summary.text() == "Keep this draft"
    assert not win._action_stash_push.isEnabled() and win._action_undo.isEnabled()
    panel._refs.itemClicked.emit(_stash(panel), 0)
    _wait(qtbot, vm)
    assert vm.selected_stash and win._action_stash_pop.isEnabled(), panel._notice.text()
    assert panel._revision_actions.text() == "Stash actions"
    group = panel._files.topLevelItem(0)
    assert group.childCount() == 2 and "notes.md" in group.child(0).text(0)
    item = group.child(0)
    panel._files.setCurrentItem(item)
    panel._files.itemClicked.emit(item, 0)
    _wait(qtbot, vm)
    assert "+private new file" in vm.preview.patch
    panel._toggle.click()
    _wait(qtbot, vm)
    assert vm.preview.content.data == b"private new file\n"
    assert panel._apply_files.isEnabled()
    panel._apply_files.click()
    _wait(qtbot, vm)
    assert git("show", ":notes.md") == "private new file", panel._notice.text()
    assert file.read_bytes() == b"main side\n" and git("stash", "list")
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert not note.exists() and not git("status", "--short")
    win._action_redo.trigger()
    _wait(qtbot, vm)
    assert note.read_bytes() == b"private new file\n" and win._action_undo.isEnabled()
    assert ssh_shell and all("private new file" not in cmd for cmd in ssh_shell)


def test_pop_selected_older_stash_and_confirm_drop(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    for label in ("first", "second"):
        file.write_bytes(f"{label}\n".encode())
        git("stash", "push", "-m", label)
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    panel._refs.itemClicked.emit(_stash(panel, 1), 0)
    _wait(qtbot, vm)
    assert vm.selected_stash.index == 1 and win._action_stash_pop.isEnabled()
    win.activateWindow()
    qtbot.waitUntil(win.isActiveWindow)
    modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    qtbot.keyClick(win, Qt.Key.Key_O, modifiers)
    _wait(qtbot, vm)
    assert file.read_bytes() == b"first\n" and "second" in _stash(panel).text(0)
    assert not win._action_stash_pop.isEnabled()
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert "first" in _stash(panel).text(0) and file.read_bytes() == b"main side\n"
    with monkeypatch.context() as m:
        m.setattr(QMessageBox, "exec", lambda d: QMessageBox.StandardButton.No)
        _context(qtbot, panel._refs, _stash(panel), "Drop")
    assert not vm.busy and len(vm.snapshot.manager.stash_list) == 2
    _context(qtbot, panel._refs, _stash(panel), "Drop")
    _wait(qtbot, vm)
    assert len(vm.snapshot.manager.stash_list) == 1 and "second" in _stash(panel).text(0)


def test_stash_staged_and_one_file(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    file.write_bytes(b"only staged\n")
    git("add", file.name)
    other = file.parent / "other"
    other.write_bytes(b"only new\n")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    _action(panel._stash_menu, "Stash staged")
    _wait(qtbot, vm)
    assert file.read_bytes() == b"main side\n" and other.exists(), panel._notice.text()
    assert git("show", "stash:story.txt") == "only staged"
    _context(qtbot, panel._files, panel._files.topLevelItem(0).child(0), "Stash this file")
    _wait(qtbot, vm)
    assert not other.exists() and git("show", "stash^3:other") == "only new"
    assert len(vm.snapshot.manager.stash_list) == 2
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert other.read_bytes() == b"only new\n" and git("status", "--short") == "?? other"


def test_graph_actions_and_restoring_two_files(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    file.write_bytes(b"saved story\n")
    extra = file.parent / "notes"
    extra.write_bytes(b"new notes\n")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    graph = panel._graph
    pos = QPoint(graph.width() - 50, graph._cfg.header_height + graph._cfg.row_height // 2)

    def save():
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        try:
            action = next(a for a in menu.actions() if a.text().startswith("Stash all"))
            point = menu.actionGeometry(action).center()
            qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=point)
        finally:
            menu.close()

    QTimer.singleShot(20, graph, save)
    graph.customContextMenuRequested.emit(pos)
    _wait(qtbot, vm)
    assert not git("status", "--short"), panel._notice.text()
    qtbot.mouseClick(graph, Qt.MouseButton.LeftButton, pos=pos)
    _wait(qtbot, vm)
    assert vm.selected_stash
    files = panel._files
    group = files.topLevelItem(0)
    for i, key in enumerate((Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ControlModifier)):
        point = files.visualItemRect(group.child(i)).center()
        qtbot.mouseClick(files.viewport(), Qt.MouseButton.LeftButton, key, pos=point)
        _wait(qtbot, vm)
    assert panel._apply_files.isEnabled() and "2 stashed files" in panel._apply_files.text()
    panel._apply_files.click()
    _wait(qtbot, vm)
    assert git("diff", "--cached", "--name-only").splitlines() == ["notes", "story.txt"]
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert not git("status", "--short") and git("stash", "list")


def test_conflicting_pop_keeps_stash_and_stages_only(qtbot, tmp_path, monkeypatch, ssh_diverged):
    file, git = ssh_diverged
    file.write_bytes(b"stashed\n")
    git("stash", "push", "-m", "stashed copy")
    sha = git("rev-parse", "stash")
    git("checkout", "-q", "feature")
    tip = git("rev-parse", "HEAD")
    win, vm, panel = _window(qtbot, tmp_path, monkeypatch, file.parent)
    vm.select_commit(sha)
    _wait(qtbot, vm)
    _action(panel._revision_menu, "Pop")
    _wait(qtbot, vm)
    conflict = panel._conflict_panel
    assert vm.can_resume and conflict.operation() == "stash", panel._notice.text()
    assert not conflict._abort_btn.isVisible() and not conflict._continue_btn.isVisible()
    assert not panel._stash.isEnabled() and not win._action_undo.isEnabled()
    panel._refresh.click()
    _wait(qtbot, vm)
    assert vm.can_resume
    vm.open_conflict(file.name)
    _wait(qtbot, vm)
    editor = panel._conflict_editor
    assert editor.isVisible() and editor.viewmodel.snapshot.theirs == b"stashed\n"
    editor.set_result_text("resolved stash\n")
    editor._on_mark_resolved()
    _wait(qtbot, vm)
    assert vm.can_write and not vm.conflict_state(), panel._notice.text()
    assert not win._action_undo.isEnabled() and git("rev-parse", "HEAD") == tip
    assert git("rev-parse", "stash") == sha and git("show", ":story.txt") == "resolved stash"
    assert "Staged" in vm.groups and not git("ls-files", "-u")
