"""Exercise review, cancellation and atomic persistence through SettingsDialog."""
from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFileDialog, QMessageBox
from src.core.graph_v2 import BRANCH_PALETTE
from src.ui.dialogs.settings_dialog import SettingsDialog, SettingsPreviewDialog
from src.utils.config import load_config, save_config
from src.utils.settings_transfer import HOTKEY_ACTIONS, SETTINGS_KEYS, import_settings

_Button = QDialogButtonBox.StandardButton


@pytest.fixture
def settings(qtbot, tmp_path, monkeypatch):
    local = tmp_path / "config.json"
    shared = tmp_path / "общие настройки.json"
    save_config(local, {
        "author_name": "Private Name", "author_email": "private@example.org",
        "use_default_git_credentials": False, "ssh_private_key": str(tmp_path / "private.key"),
        "ai": {"api_key": "private-token", "extension": {"private": True}},
        "recent_repos": ["private-repository"], "active_repo": "private-repository",
        "future": {"private": [1]}, "window_size": [1234, 567],
        "hotkeys": {"future": "private", "push": "Alt+F9"}, "graph_font_size": 12,
        "diff_font_size": 13, "image_diff_mode": "swipe",
    })
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(shared), ""))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a: (str(shared), ""))
    warning = Mock(return_value=QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", warning)
    dialog = SettingsDialog(str(local))
    qtbot.addWidget(dialog)
    saved = []
    dialog.settings_saved.connect(saved.append)
    dialog.show()
    qtbot.waitUntil(dialog.isVisible)
    return dialog, local, shared, saved, warning


def _edit(dialog, key, value):
    field = dialog._appearance._fields[key]
    field.setCurrentIndex(field.findData(value))
    assert field.currentData() == value


def _review(dialog, *, accept):
    """Operate the actual modal dialog inside its nested event loop."""
    rows = []

    def answer():
        preview = QApplication.activeModalWidget()
        if not isinstance(preview, SettingsPreviewDialog):
            if isinstance(preview, QDialog):
                preview.reject()
            return
        try:
            tree = preview._changes
            for i in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(i)
                rows.append(tuple(item.text(column) for column in range(3)))
            buttons = preview.findChild(QDialogButtonBox)
            cancel = buttons.button(_Button.Cancel)
            assert cancel.isDefault()
            (preview._apply if accept else cancel).click()
        finally:
            if preview.isVisible():
                preview.reject()

    timer = QTimer(dialog)
    timer.setSingleShot(True)
    timer.timeout.connect(answer)
    timer.start(0)
    dialog._import.click()
    timer.stop()
    return rows


def test_cancel_review_and_cancel_settings_are_independent(settings):
    dialog, local, shared, saved, warning = settings
    before = local.read_bytes()
    _edit(dialog, "diff_font_size", 18)
    draft = dialog._draft()
    save_config(shared, {"version": 1, "settings": {
        "theme": "light", "diff_font_size": 16, "hotkeys": {"undo": "Ctrl+E, D"},
    }})
    rows = _review(dialog, accept=False)
    assert set(rows) == {
        ("Theme", "Dark", "Light"), ("Diff & conflict text", "18 pt", "16 pt"),
        ("Undo", "Ctrl+Z", "Ctrl+E, D"),
    }
    assert dialog._draft() == draft and dialog.isVisible()
    assert local.read_bytes() == before and not saved
    assert _review(dialog, accept=True) == rows
    assert dialog._appearance.values()["theme"] == "light"
    assert dialog._shortcuts.values()["undo"] == "Ctrl+E, D"
    assert local.read_bytes() == before and not saved
    dialog._button_box.button(_Button.Cancel).click()
    assert dialog.result() == QDialog.DialogCode.Rejected
    assert local.read_bytes() == before and not saved
    warning.assert_not_called()


def test_partial_import_merges_with_draft_and_latest_extension_keys(settings):
    dialog, local, shared, saved, warning = settings
    dialog._author_name_edit.setText("Edited Name")
    _edit(dialog, "graph_font_size", 21)
    colors = [*BRANCH_PALETTE[:-1], "#AABBCC"]
    save_config(shared, {"version": 1, "settings": {
        "theme": "light", "branch_colors": colors, "diff_split": True,
        "branch_view_mode": "flat", "hotkeys": {"undo": "Ctrl+E, D"},
    }})
    rows = _review(dialog, accept=True)
    assert any(row[2] == "#AABBCC" for row in rows)
    assert ("Text layout", "Unified", "Split") in rows
    assert ("Local branches", "By folder", "Flat list") in rows
    assert all("private" not in str(row).lower() for row in rows)
    assert dialog._tabs.currentWidget() is dialog._appearance
    assert dialog._author_name_edit.text() == "Edited Name"
    latest = load_config(local)
    latest["future"] = {"updated": "elsewhere"}
    latest["hotkeys"]["extra"] = "custom"
    save_config(local, latest)
    dialog._button_box.button(_Button.Ok).click()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert len(saved) == 1 and set(saved[0]) == set(SETTINGS_KEYS)
    current = load_config(local)
    assert current["author_name"] == "Edited Name"
    assert current["theme"] == "light" and current["branch_colors"] == colors
    assert current["diff_split"] is True and current["graph_font_size"] == 21
    assert current["branch_view_mode"] == saved[0]["branch_view_mode"] == "flat"
    assert current["hotkeys"] == {**latest["hotkeys"], "undo": "Ctrl+E, D"}
    for key in ("diff_font_size", "image_diff_mode", "author_email", "ssh_private_key",
                "window_size", "recent_repos", "active_repo", "ai", "future"):
        assert current[key] == latest[key]
    warning.assert_not_called()


def test_branch_selector_fits_beside_tab_preview_and_survives_reopen(settings, qtbot):
    dialog, local, _, saved, warning = settings
    panel = dialog._appearance
    dialog._tabs.setCurrentWidget(panel)
    mode = panel._fields["branch_view_mode"]
    assert mode.currentData() == "folders"
    assert mode.accessibleName() == "Local branches"
    for layout in ("inline", "stacked"):
        _edit(dialog, "repo_tab_layout", layout)
        QApplication.processEvents()
        assert mode.isVisible()
        tabs = panel._fields["repo_tab_layout"]
        preview = panel._tab_frame.geometry()
        assert panel.rect().contains(preview)
        assert not preview.intersects(tabs.geometry())
        assert not preview.intersects(mode.geometry())
        assert not mode.geometry().intersects(tabs.geometry())
    _edit(dialog, "branch_view_mode", "flat")
    assert load_config(local)["branch_view_mode"] == "folders"
    dialog._button_box.button(_Button.Ok).click()
    assert saved[0]["branch_view_mode"] == "flat"
    reopened = SettingsDialog(str(local))
    qtbot.addWidget(reopened)
    assert reopened._appearance._fields["branch_view_mode"].currentText() == "Flat list"
    warning.assert_not_called()


def test_export_contains_only_valid_draft_preferences(settings):
    dialog, local, shared, saved, warning = settings
    before = local.read_bytes()
    _edit(dialog, "theme", "light")
    _edit(dialog, "image_diff_mode", "onion_skin")
    dialog._shortcuts._editors["undo"].setKeySequence(QKeySequence("Meta+F8"))
    dialog._export.click()
    text = shared.read_text(encoding="utf-8")
    payload = json.loads(text)
    assert "private" not in text.lower()
    assert payload == {"version": 1, "settings": dialog._draft()}
    assert set(payload["settings"]) == set(SETTINGS_KEYS)
    assert set(payload["settings"]["hotkeys"]) == set(HOTKEY_ACTIONS)
    checked = import_settings(shared, {})
    assert checked["theme"] == "light" and checked["image_diff_mode"] == "onion_skin"
    assert checked["hotkeys"]["undo"] == "Meta+F8"
    assert local.read_bytes() == before and not saved
    warning.assert_not_called()


def test_picker_cancel_and_unchanged_import_preserve_unsaved_edits(settings, monkeypatch):
    dialog, local, shared, saved, warning = settings
    before = local.read_bytes()
    _edit(dialog, "graph_font_size", 17)
    draft = dialog._draft()
    with monkeypatch.context() as context:
        context.setattr(QFileDialog, "getOpenFileName", lambda *a: ("", ""))
        context.setattr(QFileDialog, "getSaveFileName", lambda *a: ("", ""))
        dialog._import.click()
        dialog._export.click()
    assert not shared.exists()
    save_config(shared, {"version": 1, "settings": {"graph_font_size": 17}})
    assert not _review(dialog, accept=False)
    assert dialog._notice.text() and dialog._draft() == draft
    assert dialog.isVisible() and local.read_bytes() == before and not saved
    warning.assert_not_called()


@pytest.mark.parametrize("alias", [False, True])
def test_export_refuses_to_replace_the_live_configuration(settings, monkeypatch, alias):
    dialog, local, _, saved, warning = settings
    before = local.read_bytes()
    target = local
    if alias:
        folder = local.parent / "other"
        folder.mkdir()
        target = folder / ".." / local.name
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a: (str(target), ""))
    dialog._export.click()
    warning.assert_called_once()
    assert dialog.isVisible() and local.read_bytes() == before and not saved


@pytest.mark.parametrize("payload", [
    b"bad JSON", b'{"version":2,"settings":{"theme":"light"}}',
    b'{"version":1,"settings":{"theme":"light","ai":{"api_key":"secret"}}}',
    b'{"version":1,"settings":{"hotkeys":{"undo":"Alt+F9, K"}}}',
])
def test_import_errors_leave_the_draft_and_files_untouched(settings, payload):
    dialog, local, shared, saved, warning = settings
    _edit(dialog, "graph_font_size", 17)
    draft = dialog._draft()
    before = local.read_bytes()
    shared.write_bytes(payload)
    assert not _review(dialog, accept=False)
    warning.assert_called_once()
    assert "secret" not in str(warning.call_args)
    assert dialog._draft() == draft and dialog.isVisible()
    assert local.read_bytes() == before and shared.read_bytes() == payload and not saved


@pytest.mark.parametrize("export", [False, True])
def test_failed_replace_can_be_retried_without_losing_the_draft(settings, monkeypatch, export):
    dialog, local, shared, saved, warning = settings
    save_config(shared, {"version": 1, "settings": {"theme": "light"}})
    assert _review(dialog, accept=True)
    _edit(dialog, "graph_font_size", 14)
    before = local.read_bytes(), shared.read_bytes()
    button = dialog._export if export else dialog._button_box.button(_Button.Ok)

    def deny(*args):
        raise PermissionError("test")

    with monkeypatch.context() as context:
        context.setattr("src.utils.config.os.replace", deny)
        button.click()
    warning.assert_called_once()
    assert dialog.isVisible() and not saved
    assert (local.read_bytes(), shared.read_bytes()) == before
    assert not list(local.parent.glob("*.tmp"))
    button.click()
    if export:
        current = import_settings(shared, {})
        assert local.read_bytes() == before[0] and not saved
    else:
        current = load_config(local)
        assert len(saved) == 1 and not dialog.isVisible()
    assert current["theme"] == "light" and current["graph_font_size"] == 14


def test_shortcut_editor_blocks_conflicts_and_restores_defaults(settings):
    dialog, local, _, saved, warning = settings
    shortcuts = dialog._shortcuts
    dialog._tabs.setCurrentWidget(shortcuts)
    before = local.read_bytes()
    ok = dialog._button_box.button(_Button.Ok)
    for invalid in ("Ctrl+Y", "Ctrl+K, F", "Ctrl+O", "A"):
        shortcuts._editors["undo"].setKeySequence(QKeySequence(invalid))
        assert shortcuts._error.text()
        assert not any(b.isEnabled() for b in (ok, dialog._import, dialog._export))
        ok.click()
        assert local.read_bytes() == before and not saved
    shortcuts._reset.click()
    assert not shortcuts._error.text()
    assert all(b.isEnabled() for b in (ok, dialog._import, dialog._export))
    ok.click()
    current = load_config(local)
    assert current["hotkeys"]["push"] == "Ctrl+Shift+U"
    assert current["hotkeys"]["future"] == "private"
    warning.assert_not_called()


def test_real_keystroke_revalidates_before_saving(settings, qtbot):
    dialog, local, _, saved, warning = settings
    dialog._tabs.setCurrentWidget(dialog._shortcuts)
    undo = dialog._shortcuts._editors["undo"]
    ok = dialog._button_box.button(_Button.Ok)
    undo.setFocus()
    with qtbot.waitSignal(undo.editingFinished, timeout=3000):
        qtbot.keyClick(undo, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    assert not ok.isEnabled() and "conflict" in dialog._shortcuts._error.text().lower()
    assert not saved and load_config(local)["hotkeys"]["undo"] == "Ctrl+Z"
    with qtbot.waitSignal(undo.editingFinished, timeout=3000):
        qtbot.keyClick(undo, Qt.Key.Key_F7, Qt.KeyboardModifier.AltModifier)
    assert ok.isEnabled()
    ok.click()
    assert load_config(local)["hotkeys"]["undo"] == "Alt+F7"
    warning.assert_not_called()
