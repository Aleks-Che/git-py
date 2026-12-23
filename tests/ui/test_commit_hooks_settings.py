"""Commit and amend permissions in Settings, isolated from portable preferences."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QDialogButtonBox, QFileDialog, QLabel, QMessageBox
from src.ui.dialogs.settings_dialog import SettingsDialog
from src.utils.config import (
    COMMIT_HOOK_SETTINGS_KEYS,
    commit_hooks_enabled,
    load_config,
    normalize_config,
    save_config,
    set_commit_hooks_enabled,
)
from src.utils.settings_transfer import SETTINGS_KEYS

_Button = QDialogButtonBox.StandardButton


@pytest.fixture
def open_settings(qtbot):
    def show(path, root=None, **options):
        dialog = SettingsDialog(
            str(path) if path else None, repo_path=str(root) if root else None, **options,
        )
        qtbot.addWidget(dialog)
        dialog._tabs.setCurrentWidget(dialog._hooks)
        dialog.show()
        qtbot.waitUntil(dialog.isVisible)
        return dialog

    return show


def test_hooks_tab_requires_explicit_permission_and_cancel_discards_it(tmp_path, open_settings):
    path = tmp_path / "settings.json"
    dialog = open_settings(path, tmp_path)
    assert dialog._tabs.tabText(dialog._tabs.count() - 1) == "Git hooks"
    page = dialog._hooks
    assert page._path.isReadOnly() and Path(page._path.text()) == tmp_path.resolve()
    assert page._enabled.isEnabled() and not page._enabled.isChecked()
    assert (page._timeout.minimum(), page._timeout.value(), page._timeout.maximum()) == (
        1, 120, 3600,
    )
    warning = " ".join(label.text() for label in page.findChildren(QLabel))
    for phrase in ("arbitrary code", "core.hooksPath", "files", "stage"):
        assert phrase in warning
    saved = []
    dialog.commit_hooks_saved.connect(saved.append)
    page._enabled.click()
    page._timeout.setValue(25)
    assert not path.exists()
    dialog._button_box.button(_Button.Cancel).click()
    assert not path.exists() and not saved


def test_linked_worktrees_are_separately_trusted_and_revoked(
    tmp_path, open_settings, committed_repo, linked_worktree,
):
    path = tmp_path / "settings.json"
    primary = committed_repo.storage.workdir
    linked = linked_worktree.storage.workdir
    save_config(path, {"future": {"option": True}, "hotkeys": {"extra": "Alt+X"}})
    dialog = open_settings(path, primary)
    hooks, interface = [], []
    dialog.commit_hooks_saved.connect(hooks.append)
    dialog.settings_saved.connect(interface.append)
    dialog._hooks._enabled.click()
    dialog._hooks._timeout.setValue(35)
    dialog._button_box.button(_Button.Ok).click()
    assert len(hooks) == 1 and set(hooks[0]) == set(COMMIT_HOOK_SETTINGS_KEYS)
    assert commit_hooks_enabled(hooks[0], primary) and not commit_hooks_enabled(hooks[0], linked)
    assert hooks[0]["commit_hook_timeout_seconds"] == 35
    assert len(interface) == 1 and set(interface[0]) == set(SETTINGS_KEYS)

    other = open_settings(path, linked)
    assert not other._hooks._enabled.isChecked() and other._hooks._timeout.value() == 35
    other._hooks._enabled.click()
    other._button_box.button(_Button.Ok).click()
    assert commit_hooks_enabled(load_config(path), primary)
    assert commit_hooks_enabled(load_config(path), linked)
    reopened = open_settings(path, primary)
    assert reopened._hooks._enabled.isChecked()
    reopened._hooks._enabled.click()
    reopened._button_box.button(_Button.Ok).click()
    saved = load_config(path)
    assert not commit_hooks_enabled(saved, primary) and commit_hooks_enabled(saved, linked)
    assert saved["future"] == {"option": True} and saved["hotkeys"]["extra"] == "Alt+X"


def test_no_active_repository_cannot_authorize_the_last_open_path(tmp_path, open_settings):
    path = tmp_path / "settings.json"
    save_config(path, {"active_repo": str(tmp_path), "recent_repos": [str(tmp_path)]})
    dialog = open_settings(path)
    assert not dialog._hooks._enabled.isEnabled()
    assert not dialog._hooks._path.text() and dialog._hooks._path.placeholderText()
    dialog._hooks._enabled.setChecked(True)
    dialog._hooks._timeout.setValue(90)
    dialog._button_box.button(_Button.Ok).click()
    config = load_config(path)
    assert not commit_hooks_enabled(config, str(tmp_path))
    assert config["commit_hook_timeout_seconds"] == 90


def test_session_settings_round_trip_without_config_file(tmp_path, open_settings, monkeypatch):
    write = Mock()
    monkeypatch.setattr("src.ui.dialogs.settings_dialog.save_config", write)
    dialog = open_settings(None, tmp_path)
    saved = []
    dialog.commit_hooks_saved.connect(saved.append)
    dialog._hooks._enabled.click()
    dialog._hooks._timeout.setValue(10)
    dialog._button_box.button(_Button.Ok).click()
    restored = open_settings(None, tmp_path, hook_settings=saved[0])
    assert restored._hooks._enabled.isChecked() and restored._hooks._timeout.value() == 10
    restored._hooks._enabled.click()
    restored._button_box.button(_Button.Cancel).click()
    assert commit_hooks_enabled(saved[0], str(tmp_path))
    fresh = open_settings(None, tmp_path, interface=saved[0])
    assert not fresh._hooks._enabled.isChecked() and fresh._hooks._timeout.value() == 120
    write.assert_not_called()


def test_save_merges_with_external_revocation(tmp_path, open_settings):
    path = tmp_path / "config.json"
    root = str(tmp_path)
    config = normalize_config({})
    set_commit_hooks_enabled(config, root, True)
    save_config(path, config)
    dialog = open_settings(path, root)
    assert dialog._hooks._enabled.isChecked()
    set_commit_hooks_enabled(config, root, False)
    config.update(commit_hook_timeout_seconds=45, extension="changed")
    save_config(path, config)
    dialog._author_name_edit.setText("Later edit")
    dialog._button_box.button(_Button.Ok).click()
    saved = load_config(path)
    assert saved["extension"] == "changed" and saved["author_name"] == "Later edit"
    assert not commit_hooks_enabled(saved, root) and saved["commit_hook_timeout_seconds"] == 45


def test_missing_worktree_or_failed_save_never_activates_grant(
    tmp_path, open_settings, monkeypatch,
):
    path = tmp_path / "config.json"
    worktree = tmp_path / "folder"
    worktree.mkdir()
    warning = Mock(return_value=QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", warning)
    dialog = open_settings(path, worktree)
    saved = []
    dialog.commit_hooks_saved.connect(saved.append)
    dialog._hooks._enabled.click()
    with monkeypatch.context() as context:
        context.setattr("src.ui.dialogs.settings_dialog.save_config",
                        Mock(side_effect=PermissionError("read only")))
        dialog._button_box.button(_Button.Ok).click()
    assert warning.call_count == 1 and not path.exists() and not saved
    worktree.rmdir()
    dialog._button_box.button(_Button.Ok).click()
    assert warning.call_count == 2 and dialog.isVisible() and not path.exists() and not saved


def test_interface_file_cannot_read_or_change_local_hook_settings(
    tmp_path, open_settings, monkeypatch,
):
    local = tmp_path / "local.json"
    shared = tmp_path / "share.json"
    dialog = open_settings(local, tmp_path)
    dialog._hooks._enabled.click()
    dialog._hooks._timeout.setValue(67)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a: (str(shared), ""))
    dialog._export.click()
    assert "commit_hook" not in shared.read_text(encoding="utf-8") and not local.exists()
    save_config(shared, {"version": 1, "settings": {
        "commit_hooks_trusted_paths": [], "commit_hook_timeout_seconds": 1,
    }})
    warning = Mock(return_value=QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(shared), ""))
    monkeypatch.setattr(QMessageBox, "warning", warning)
    dialog._import.click()
    warning.assert_called_once()
    dialog._button_box.button(_Button.Ok).click()
    saved = load_config(local)
    assert commit_hooks_enabled(saved, str(tmp_path))
    assert saved["commit_hook_timeout_seconds"] == 67
