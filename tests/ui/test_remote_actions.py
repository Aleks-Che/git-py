"""R4 end-to-end actions. Use the actual SSH scripts or an isolated local transport."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QInputDialog, QMenu, QMessageBox
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.main_window import MainWindow
from src.ui.widgets.diff_view_widget import DiffLineActionMode
from src.ui.widgets.remote_repository_panel import _RemoteEditorDialog
from src.utils.config import save_config

_FACTORY = "src.viewmodels.remote_repository_viewmodel.SshTransport"


def _wait(qtbot, vm):
    qtbot.waitUntil(lambda: not vm.busy, timeout=45000)


def _open(qtbot, tmp_path):
    settings = tmp_path / "options.json"
    save_config(settings, {"remote_control_master": False, "auto_fetch_enabled": False})
    win = MainWindow(settings)
    qtbot.addWidget(win)
    win.resize(1250, 770)
    win.show()
    qtbot.waitExposed(win)
    win.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/repo")
    vm, panel = win.main_view_model().remote, win._remote_panel
    _wait(qtbot, vm)
    assert vm.can_write, panel._notice.text()
    return win, vm, panel


def test_commit_shortcut_is_scoped_to_the_ssh_form(qtbot, tmp_path, committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"edited")
    committed_repo.stage_file("hello.txt")
    monkeypatch.setattr(_FACTORY, lambda *a, **k: LocalTransport(root))
    win, vm, panel = _open(qtbot, tmp_path)
    submitted = []
    monkeypatch.setattr(vm, "commit_changes", submitted.append)
    win.activateWindow()
    qtbot.waitUntil(win.isActiveWindow)
    panel._summary.setText("Commit from form")
    assert panel._commit_button.isEnabled()
    for field in (panel._server, panel._description):
        field.setFocus()
        qtbot.waitUntil(field.hasFocus)
        qtbot.keyClick(field, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert submitted == (["Commit from form"] if field is panel._description else [])


def test_server_shell_line_stage_commit_history(qtbot, tmp_path, ssh_shell, committed_repo):
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(path.read_bytes() + b"second line\n")
    win, vm, panel = _open(qtbot, tmp_path)
    tip = vm.snapshot.head
    assert panel._stage_all.isEnabled() and not panel._unstage_all.isEnabled()
    panel._files.itemClicked.emit(panel._files.topLevelItem(0).child(0), 0)
    _wait(qtbot, vm)
    assert panel._stage.isEnabled() and panel._stage.isVisible()
    editor = panel._diff._editor
    assert editor.line_action_mode() == DiffLineActionMode.STAGE
    block = next(i for i in range(editor.blockCount()) if editor.is_actionable_block(i))
    editor.request_line_action(block)
    assert vm.writing and not panel._stage_all.isEnabled()
    _wait(qtbot, vm)
    assert list(vm.groups) == ["Staged"], panel._notice.text()
    assert panel._unstage_all.isEnabled() and win._action_undo.isEnabled()
    panel._files.itemClicked.emit(panel._files.topLevelItem(0).child(0), 0)
    _wait(qtbot, vm)
    assert editor.line_action_mode() == DiffLineActionMode.UNSTAGE
    block = next(i for i in range(editor.blockCount()) if editor.is_actionable_block(i))
    editor.request_line_action(block)
    _wait(qtbot, vm)
    assert list(vm.groups) == ["Unstaged"], panel._notice.text()
    panel._stage_all.click()
    _wait(qtbot, vm)
    panel._summary.setText("Hello from the SSH tab")
    panel._description.setPlainText("Body · запись через stdin")
    assert panel._commit_button.isEnabled()
    panel._commit_button.click()
    _wait(qtbot, vm)
    assert not panel._summary.text() and not panel._description.toPlainText(), panel._notice.text()
    updated = vm.snapshot.head
    assert updated != tip and not vm.groups and not win._action_push.isEnabled()
    assert all("Hello from the SSH tab" not in argv for argv in ssh_shell)
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert vm.snapshot.head == tip and win._action_redo.isEnabled(), panel._notice.text()
    win._action_redo.trigger()
    _wait(qtbot, vm)
    assert updated == vm.snapshot.head, panel._notice.text()
    assert win.close()


def test_editor_uses_worktree_and_stale_discard_keeps_bytes(
    qtbot, tmp_path, committed_repo, monkeypatch,
):
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"\xef\xbb\xbftext\r\n")
    monkeypatch.setattr(_FACTORY, lambda *a, **k: LocalTransport(committed_repo.path))
    win, vm, panel = _open(qtbot, tmp_path)
    vm.open_file(path.name, content=True)
    _wait(qtbot, vm)
    assert panel._file.isReadOnly() and panel._edit.isEnabled()
    panel._edit.click()
    _wait(qtbot, vm)
    dialog = panel.findChild(_RemoteEditorDialog)
    assert dialog and dialog.isVisible(), panel._notice.text()
    assert dialog._editor.toPlainText() == "text\n"
    dialog._editor.setPlainText("replace\n")
    dialog._buttons.button(QDialogButtonBox.StandardButton.Save).click()
    _wait(qtbot, vm)
    assert path.read_bytes() == b"\xef\xbb\xbfreplace\r\n", panel._notice.text()
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert path.read_bytes() == b"\xef\xbb\xbftext\r\n"
    panel._summary.setText("Keep this draft")

    def change_file(dialog):
        assert dialog.defaultButton() == dialog.button(QMessageBox.StandardButton.No)
        path.write_bytes(b"edited elsewhere\n")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "exec", change_file)
    panel._discard.click()
    qtbot.waitUntil(lambda: panel._notice.isVisible(), timeout=30000)
    _wait(qtbot, vm)
    assert path.read_bytes() == b"edited elsewhere\n" and not panel._discard.isEnabled()
    panel._refresh.click()
    _wait(qtbot, vm)
    assert panel._summary.text() == "Keep this draft" and panel._discard.isEnabled()
    monkeypatch.setattr(QMessageBox, "exec", lambda d: QMessageBox.StandardButton.Yes)
    panel._discard.click()
    _wait(qtbot, vm)
    assert not vm.groups and win._action_undo.isEnabled(), panel._notice.text()
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert path.read_bytes() == b"edited elsewhere\n"


def test_ref_actions_and_detached_commit_menu(qtbot, tmp_path, committed_repo, monkeypatch):
    monkeypatch.setattr(_FACTORY, lambda *a, **k: LocalTransport(committed_repo.path))
    win, vm, panel = _open(qtbot, tmp_path)
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("topic", True))
    panel._create.click()
    _wait(qtbot, vm)
    group = panel._refs.topLevelItem(0)
    assert group.childCount() == 2, panel._notice.text()
    item = next(group.child(i) for i in range(2) if group.child(i).text(0) == "topic")
    def choose_checkout():
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        try:
            button = menu.actionGeometry(menu.actions()[0]).center()
            qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=button)
        finally:
            menu.close()

    QTimer.singleShot(20, panel, choose_checkout)
    panel._refs.customContextMenuRequested.emit(panel._refs.visualItemRect(item).center())
    _wait(qtbot, vm)
    assert vm.snapshot.head[1] == "topic", panel._notice.text()
    first = vm.snapshot.rows[-1]["sha"]
    vm.select_commit(first)
    _wait(qtbot, vm)
    assert panel._revision_actions.isVisible() and not panel._form.isVisible()
    monkeypatch.setattr(QMessageBox, "exec", lambda d: QMessageBox.StandardButton.Yes)
    panel._revision_menu.aboutToShow.emit()
    panel._revision_menu.actions()[1].trigger()
    _wait(qtbot, vm)
    assert vm.snapshot.head == (first, "HEAD"), panel._notice.text()
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert vm.snapshot.head[1] == "topic"


def test_writing_tab_can_switch_but_cannot_close_or_repeat(
    qtbot, tmp_path, committed_repo, monkeypatch,
):
    started, release = threading.Event(), threading.Event()

    class SlowTransport(LocalTransport):
        def run_guarded(self, args, **kwargs):
            if "--add" in args:
                started.set()
                assert release.wait(25)
            return super().run_guarded(args, **kwargs)

    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"changes\n")
    monkeypatch.setattr(_FACTORY, lambda *a, **k: SlowTransport(committed_repo.path))
    win, vm, panel = _open(qtbot, tmp_path)
    tabs = win.repo_tabs_view_model()
    main = win.main_view_model()
    errors = []
    main.error_occurred.connect(errors.append)
    panel._stage_all.click()
    try:
        qtbot.waitUntil(started.is_set, timeout=15000)
        assert vm.writing and win._busy_spinner.isVisible()
        assert not panel._refresh.isEnabled() and not win._action_close.isEnabled()
        main.stage_file(path.name)
        assert errors and "progress" in errors[-1]
        tabs.add_remote_tab(SshTarget("other.invalid"), "~/other")
        other = win.main_view_model()
        assert other is not main
        tabs.remove_tab(0)
        assert tabs.count == 2 and not win.close()
    finally:
        release.set()
    _wait(qtbot, vm)
    _wait(qtbot, other.remote)
    assert main.command_processor().can_undo and not other.command_processor().can_undo
    assert win.main_view_model() is other
    tabs.set_active_tab(0)
    assert win.main_view_model() is main and win._action_undo.isEnabled()
    assert "Staged" in vm.groups and win.close()


def test_file_menu_ignore_untrack_and_confirm_delete(
    qtbot, tmp_path, committed_repo, monkeypatch,
):
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"edited\n")
    scratch = root / "draft [1].txt"
    scratch.write_bytes(b"private\n")
    monkeypatch.setattr(_FACTORY, lambda *a, **k: LocalTransport(root))
    win, vm, panel = _open(qtbot, tmp_path)
    monkeypatch.setattr(QMessageBox, "exec", lambda d: QMessageBox.StandardButton.Yes)

    def choose(path, label):
        def activate():
            menu = QApplication.activePopupWidget()
            assert isinstance(menu, QMenu)
            try:
                action = next(a for a in menu.actions() if a.text().startswith(label))
                assert action.isEnabled()
                button = menu.actionGeometry(action).center()
                qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=button)
            finally:
                menu.close()

        tree = panel._files
        group = tree.topLevelItem(0)
        items = [group.child(i) for i in range(group.childCount())]
        item = next(i for i in items if i.text(0).endswith(path))
        QTimer.singleShot(20, panel, activate)
        tree.customContextMenuRequested.emit(tree.visualItemRect(item).center())
        _wait(qtbot, vm)
        assert not panel._notice.isVisible(), panel._notice.text()

    choose(scratch.name, "Delete")
    assert not scratch.exists()
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert scratch.read_bytes() == b"private\n"
    choose("hello.txt", "Ignore")
    assert (root / ".gitignore").read_bytes() == b"/hello.txt\n"
    choose("hello.txt", "Stop tracking")
    assert vm.groups["Staged"][0].path == "hello.txt"
    assert (root / "hello.txt").read_bytes() == b"edited\n"
    win._action_undo.trigger()
    _wait(qtbot, vm)
    assert not vm.groups.get("Staged") and vm.can_write


def test_edit_stays_available_for_copy_when_server_version_changes(
    qtbot, tmp_path, committed_repo, monkeypatch,
):
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"before\n")
    monkeypatch.setattr(_FACTORY, lambda *a, **k: LocalTransport(committed_repo.path))
    win, vm, panel = _open(qtbot, tmp_path)
    vm.review_files("edit", [path.name])
    _wait(qtbot, vm)
    dialog = panel.findChild(_RemoteEditorDialog)
    assert dialog
    dialog._editor.setPlainText("draft\n")
    path.write_bytes(b"changed externally\n")
    dialog._save()
    _wait(qtbot, vm)
    assert dialog.isVisible() and dialog._editor.toPlainText() == "draft\n"
    assert dialog._status.text() and not vm.can_write
    assert path.read_bytes() == b"changed externally\n" and not win._action_undo.isEnabled()
    dialog.reject()
