"""Real Settings, Commit, Amend and cancellation through a live Qt event loop."""
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLabel
from src.ui.dialogs.amend_dialog import AmendDialog
from src.ui.dialogs.settings_dialog import SettingsDialog
from src.ui.main_window import MainWindow
from src.utils.config import commit_hooks_enabled, load_config, save_config
from src.viewmodels.graph_viewmodel import WIP_SHA


@pytest.fixture
def checkout(qtbot, tmp_path, committed_repo, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = Path(committed_repo.path)
    path = root / "hello.txt"
    path.write_bytes(b"selected\n")
    committed_repo.stage_file(path.name)
    path.write_bytes(b"selected\nlocal notes\n")
    cfg = tmp_path / "settings.json"
    save_config(cfg, {
        "use_default_git_credentials": False, "author_name": "Reviewer",
        "author_email": "review@example.org",
    })
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    vm = window.main_view_model()
    vm.stop_worktree_refresh()
    vm.set_selected_commit(WIP_SHA)
    panel = window._right_panel._commit_input
    qtbot.waitUntil(lambda: panel._hooks.isEnabled() and panel.isVisible())
    panel._summary.setText("Fix checkout")
    panel._description.setPlainText("Keep my notes")
    assert panel._commit_button.isEnabled() and not vm.commit_hooks.enabled
    yield window, vm, panel, root
    if vm.commit_hooks.active:
        vm.commit_hooks.cancel()
        qtbot.waitUntil(lambda: not vm.commit_hooks.active, timeout=10000)


def _hook(root, name, script):
    path = root / ".git/hooks" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(f"#!/bin/sh\nset -eu\n{script}\n".encode())
    path.chmod(0o755)
    return path


def _enable(qtbot, panel, timeout=15):
    def edit():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, SettingsDialog)
        try:
            assert dialog._tabs.currentWidget() == dialog._hooks
            dialog._hooks._enabled.click()
            dialog._hooks._timeout.setValue(timeout)
            dialog._on_accept()
        finally:
            if dialog.isVisible():
                dialog.reject()

    # Window activation can trigger an asynchronous status read after setup.
    qtbot.waitUntil(panel._hooks.isEnabled)
    QTimer.singleShot(0, edit)
    panel._hooks.click()
    assert panel._hooks.text() == "Hooks on"


def _finished(qtbot, vm):
    qtbot.waitUntil(lambda: not vm.is_busy() and not vm.commit_hooks.active, timeout=12000)


def test_commit_rejection_keeps_input_and_success_is_shown(qtbot, checkout, committed_repo):
    window, vm, panel, root = checkout
    tip = committed_repo.head_info()[0]
    _enable(qtbot, panel)
    assert commit_hooks_enabled(load_config(window._config_path), str(root))
    reject = _hook(root, "commit-msg", "echo '<b>missing ID</b>' >&2\nexit 1")
    panel._commit_button.click()
    assert vm.is_busy() and window._busy_spinner.isVisible()
    assert not panel._commit_button.isEnabled() and panel._summary.isReadOnly()
    _finished(qtbot, vm)
    report = window._hook_panel
    assert vm.commit_hooks.report.state == "failed"
    assert window._bottom_tabs.currentWidget() is report and report.isVisible()
    assert "<b>missing ID</b>" in report._output.toPlainText()
    assert not getattr(window, "_toast_label", None)
    assert committed_repo.head_info()[0] == tip and not vm.command_processor().can_undo
    assert panel._summary.text() == "Fix checkout"
    assert panel._description.toPlainText() == "Keep my notes"
    assert panel._commit_button.isEnabled() and not panel._summary.isReadOnly()
    reject.unlink()
    _hook(root, "commit-msg", "echo 'ID-23 checkout' > \"$1\"\necho Validated")
    panel._commit_button.click()
    _finished(qtbot, vm)
    assert committed_repo.head_commit.message.strip() == "ID-23 checkout"
    assert "Validated" in report._output.toPlainText()
    assert vm.selected_commit_sha() == committed_repo.head_info()[0]
    assert vm.commit_hooks.report.state == "success"
    assert vm.command_processor().can_undo
    assert not vm.commit_panel_view_model().has_commit_input()
    assert (root / "hello.txt").read_bytes() == b"selected\nlocal notes\n"
    vm.close_repository()
    assert not vm.commit_hooks.active and vm.commit_hooks.report is None
    assert not report.isVisible() and not report._output.toPlainText()


@pytest.mark.parametrize("after", [False, True])
def test_cancel_waits_for_git_and_preserves_or_records_exactly_once(
    qtbot, checkout, committed_repo, after,
):
    window, vm, panel, root = checkout
    old = committed_repo.head_info()[0]
    _enable(qtbot, panel)
    _hook(root, "post-commit" if after else "pre-commit", """
        echo checking >&2
        echo started >> .git/started
        sleep 30
    """)
    started = root / ".git/started"
    panel._commit_button.click()
    qtbot.waitUntil(started.exists, timeout=8000)
    qtbot.waitUntil(lambda: "checking" in window._hook_panel._output.toPlainText())
    assert vm.is_busy() and not window.close()
    assert window._hook_panel._cancel.isVisible()
    assert window._repo_bar.isEnabled() and not panel._staged_list.isEnabled()
    assert not window.active_page.session.can_close
    vm.commit_changes("duplicate")
    vm.close_repository()
    assert vm.repository_manager() is committed_repo
    window._hook_panel._cancel.click()
    assert not window._hook_panel._cancel.isEnabled()
    _finished(qtbot, vm)
    assert "checking" in window._hook_panel._output.toPlainText()
    assert not window._hook_panel._cancel.isVisible()
    assert vm.command_processor().can_undo == after
    assert vm.commit_panel_view_model().has_commit_input() != after
    assert (committed_repo.head_info()[0] != old) == after
    if after:
        assert vm.commit_hooks.report.state == "warning"
        assert "already exists" in window._hook_panel._title.text()
        new = committed_repo.head_info()[0]
        vm.undo()
        _finished(qtbot, vm)
        assert committed_repo.head_info()[0] == old
        vm.redo()
        _finished(qtbot, vm)
        assert committed_repo.head_info()[0] == new
    else:
        assert "cancel" in window._hook_panel._title.text().lower()
        assert panel._commit_button.isEnabled()
    assert started.read_text().splitlines() == ["started"]


def test_amend_veto_review_retry_and_redo_preserve_both_drafts(
    qtbot, checkout, committed_repo, monkeypatch,
):
    window, vm, panel, root = checkout
    old = committed_repo.repo.head.peel()
    _enable(qtbot, panel)
    panel._amend.click()
    qtbot.waitUntil(lambda: panel._vm.amend_preview is not None, timeout=8000)
    panel._summary.setText("Edited title")
    check = _hook(root, "pre-commit", "echo refused >&2\nexit 1")
    def confirm(dialog):
        labels = " ".join(label.text() for label in dialog.findChildren(QLabel))
        assert "Git hooks are enabled" in labels
        return dialog.DialogCode.Accepted

    monkeypatch.setattr(AmendDialog, "exec", confirm)
    panel._commit_button.click()
    qtbot.waitUntil(lambda: vm.commit_hooks.report is not None, timeout=8000)
    _finished(qtbot, vm)
    assert "refused" in window._hook_panel._output.toPlainText()
    assert panel._summary.text() == "Edited title" and panel._amend.isChecked()
    assert not vm.command_processor().can_undo and committed_repo.repo.head.target == old.id
    check.unlink()
    _hook(root, "commit-msg", "echo 'Validated title' > \"$1\"\necho once >> .git/count")
    panel._commit_button.click()
    qtbot.waitUntil(lambda: vm.command_processor().can_undo, timeout=10000)
    _finished(qtbot, vm)
    amended = committed_repo.repo.head.peel()
    assert amended.author == old.author and amended.parent_ids == old.parent_ids
    assert amended.committer.email == "review@example.org"
    assert amended.message.strip() == "Validated title"
    assert panel._vm.combined_commit_message() == "Fix checkout\n\nKeep my notes"
    vm.undo()
    _finished(qtbot, vm)
    assert committed_repo.repo.head.target == old.id
    vm.redo()
    _finished(qtbot, vm)
    assert committed_repo.repo.head.target == amended.id
    assert (root / ".git/count").read_text().splitlines() == ["once"]
