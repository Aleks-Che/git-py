"""Amend through the WIP panel, including the final confirmation boundary."""
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QListView, QPlainTextEdit
from src.ui.dialogs.amend_dialog import AmendDialog
from src.ui.main_window import MainWindow
from src.utils.config import save_config
from src.viewmodels import commit_panel_viewmodel
from src.viewmodels.graph_viewmodel import WIP_SHA


@pytest.fixture
def amend_window(qtbot, tmp_path, committed_repo):
    config = tmp_path / "amend.json"
    save_config(config, {
        "use_default_git_credentials": False, "author_name": "Reviewer",
        "author_email": "review@example.com",
    })
    window = MainWindow(config)
    window.resize(960, 650)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    window._main_vm.stop_worktree_refresh()
    window._main_vm.set_selected_commit(WIP_SHA)
    return window


def _activate(qtbot, window):
    panel = window._right_panel._commit_input
    qtbot.waitUntil(lambda: panel.isVisible() and panel._amend.isEnabled())
    panel._amend.click()
    qtbot.waitUntil(lambda: panel._vm.amend_preview is not None, timeout=8000)
    assert panel._amend.isChecked()
    assert panel._summary.text() == "greet the world"
    return panel


def test_staged_partial_amend_dialog_preserves_author_worktree_and_draft(
    qtbot, amend_window, committed_repo, monkeypatch,
):
    repo = committed_repo.repo
    head = repo.head.peel()
    repo.references.create("refs/remotes/origin/main", head.id)
    path = Path(repo.workdir) / "hello.txt"
    vm = amend_window._main_vm
    cp = vm.commit_panel_view_model()
    cp.set_commit_summary("For the next commit")
    cp.set_commit_description("Keep this draft.")
    panel = _activate(qtbot, amend_window)
    assert "Published" in panel._amend.text()
    # Stage after entering amend, then make an extra unstaged edit.
    path.write_bytes(b"selected\n")
    vm.stage_file(path.name)
    qtbot.waitUntil(lambda: not vm.is_busy())
    path.write_bytes(b"selected\nnot in this commit\n")
    panel._summary.setText("Reviewed title")
    panel._description.setPlainText("Body")
    shown = []
    original_exec = AmendDialog.exec

    def review(dialog):
        labels = " ".join(label.text() for label in dialog.findChildren(QLabel))
        buttons = dialog.findChild(QDialogButtonBox)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        files = dialog.findChild(QListView)
        shown.append((
            labels, cancel.isDefault(), files.model().stringList(),
            dialog.findChild(QPlainTextEdit).toPlainText(),
        ))
        QTimer.singleShot(0, cancel.click if len(shown) == 1 else dialog._confirm.click)
        return original_exec(dialog)

    monkeypatch.setattr(AmendDialog, "exec", review)
    panel._commit_button.click()
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=8000)
    assert repo.head.target == head.id and not vm.command_processor().can_undo
    assert panel._amend.isChecked() and panel._summary.text() == "Reviewed title"
    labels, safe_default, staged, message = shown[0]
    assert str(head.id)[:10] in labels and "origin/main" in labels and "Published" in labels
    assert "tester@example.com" in labels and "pushed" in labels
    assert safe_default and staged == [path.name] and message == "Reviewed title\n\nBody"
    panel._commit_button.click()
    qtbot.waitUntil(lambda: vm.command_processor().can_undo and not vm.is_busy(), timeout=10000)
    replacement = repo.head.peel()
    assert vm.selected_commit_sha() == str(replacement.id)
    assert replacement.message == message
    assert replacement.parent_ids == head.parent_ids and replacement.author == head.author
    assert replacement.committer.email == "review@example.com"
    assert replacement.tree[path.name].data == b"selected\n"
    assert path.read_bytes() == b"selected\nnot in this commit\n"
    assert cp.amend_preview is None
    assert cp.commit_message() == "For the next commit\n\nKeep this draft."
    assert repo.references["refs/remotes/origin/main"].target == head.id
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=8000)
    assert repo.head.target == head.id and cp.staged_files() == [path.name]
    assert vm.selected_commit_sha() == str(head.id)
    vm.redo()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=8000)
    assert repo.head.target == replacement.id and cp.staged_files() == []
    assert vm.selected_commit_sha() == str(replacement.id)
    assert path.read_bytes() == b"selected\nnot in this commit\n"


def test_message_only_can_cancel_and_restore_normal_input(qtbot, amend_window, monkeypatch):
    vm = amend_window._main_vm
    vm.set_selected_commit(None)
    cp = vm.commit_panel_view_model()
    cp.set_commit_summary("Unfinished")
    panel = amend_window._right_panel._commit_input
    assert not panel.isVisible() and not cp.file_changes()

    def select_amend():
        palette = QApplication.activeModalWidget()
        try:
            palette._query.setText("amend")
            qtbot.keyClick(palette._query, Qt.Key.Key_Return)
        finally:
            if palette.isVisible():
                palette.reject()

    QTimer.singleShot(10, select_amend)
    amend_window._action_palette.trigger()
    qtbot.waitUntil(lambda: cp.amend_preview is not None)
    assert vm.selected_commit_sha() == WIP_SHA and panel.isVisible()
    panel._amend.click()
    assert cp.amend_preview is None and panel._summary.text() == "Unfinished"
    assert not panel._commit_button.isEnabled()
    _activate(qtbot, amend_window)
    panel._summary.setText("Title only")
    assert "message only" in panel._commit_button.text()
    assert panel._commit_button.isEnabled()
    labels = []

    def accept(dialog):
        labels.extend(item.text() for item in dialog.findChildren(QLabel))
        return AmendDialog.DialogCode.Accepted

    monkeypatch.setattr(AmendDialog, "exec", accept)
    panel._commit_button.click()
    qtbot.waitUntil(lambda: vm.command_processor().can_undo, timeout=10000)
    assert any("No staged changes" in label for label in labels)
    assert vm.repository_manager().head_commit.message == "Title only"
    assert cp.commit_summary() == "Unfinished"


@pytest.mark.parametrize("change", ["tip", "index", "draft"])
def test_stale_amend_cannot_rewrite_history(
    qtbot, amend_window, committed_repo, monkeypatch, change,
):
    vm = amend_window._main_vm
    repo = committed_repo.repo
    panel = _activate(qtbot, amend_window)
    panel._summary.setText("Edited")
    errors, prompts = [], []
    vm.error_occurred.connect(errors.append)
    if change == "tip":
        repo.head.set_target(repo.head.peel().parent_ids[0])
    expected = repo.head.target

    def during_confirmation(dialog):
        prompts.append(True)
        if change == "index":
            (Path(repo.workdir) / "hello.txt").write_bytes(b"external\n")
            committed_repo.stage_file("hello.txt")
        else:
            panel._summary.setText("New draft")
        return AmendDialog.DialogCode.Accepted

    monkeypatch.setattr(AmendDialog, "exec", during_confirmation)
    panel._commit_button.click()
    qtbot.waitUntil(lambda: bool(errors), timeout=10000)
    assert bool(prompts) == (change != "tip")
    assert repo.head.target == expected and not vm.command_processor().can_undo
    assert panel._amend.isChecked() and panel._summary.text()
    if change == "index":
        assert repo[repo.index["hello.txt"].id].data == b"external\n"


def test_amend_read_does_not_block_qt_or_follow_a_repository_switch(
    qtbot, amend_window, monkeypatch,
):
    vm = amend_window._main_vm
    cp = vm.commit_panel_view_model()
    panel = amend_window._right_panel._commit_input
    started, release = Event(), Event()
    original = commit_panel_viewmodel._read_amend_preview

    def delayed(path):
        started.set()
        assert release.wait(5)
        return original(path)

    monkeypatch.setattr(commit_panel_viewmodel, "_read_amend_preview", delayed)
    try:
        panel._amend.click()
        qtbot.waitUntil(started.is_set)
        assert not panel._commit_button.isEnabled() and cp.amend_loading
        assert amend_window._busy_spinner.isVisible()
        vm.close_repository()
        release.set()
        qtbot.waitUntil(lambda: not cp._amend_loader._workers, timeout=8000)
        assert cp.amend_preview is None and not cp.amend_loading
        assert not panel._amend.isChecked() and not cp.has_commit_input()
    finally:
        release.set()
