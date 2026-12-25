"""SSH session preferences live on this machine, outside interface exports."""
from __future__ import annotations

import os
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QDialogButtonBox, QMessageBox
from src.ui.dialogs.settings_dialog import SettingsDialog
from src.utils.config import REMOTE_SETTINGS_KEYS, load_config, save_config
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme

_Button = QDialogButtonBox.StandardButton


@pytest.fixture
def open_settings(qtbot):
    def show(path=None, **options):
        dialog = SettingsDialog(str(path) if path else None, **options)
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.waitUntil(dialog.isVisible)
        return dialog

    return show


@pytest.mark.parametrize("theme", [LIGHT_THEME, DARK_THEME], ids=["light", "dark"])
def test_ssh_settings_visible_and_restored_separately_from_local_push(
    qapp, tmp_path, open_settings, theme,
):
    path = tmp_path / "settings.json"
    previous = current_theme()
    try:
        apply_theme(qapp, theme)
        dialog = open_settings(path)
        general = dialog._tabs.currentWidget()
        assert dialog._tabs.tabText(dialog._tabs.currentIndex()) == "General / SSH"
        for spin, default in (
            (dialog._remote_call_timeout_spin, 30), (dialog._remote_op_timeout_spin, 300),
        ):
            assert (spin.minimum(), spin.value(), spin.maximum()) == (1, default, 86_400)
            assert spin.isVisible() and general.rect().contains(spin.geometry())
        reuse, retry = dialog._remote_control_master_cb, dialog._remote_auto_reconnect_cb
        assert reuse.isVisible() and reuse.isEnabled() == (os.name == "posix")
        assert reuse.isChecked() == (os.name == "posix")
        assert retry.isVisible() and not retry.isChecked()
        assert general.rect().contains(retry.geometry())
        assert "Writes are never repeated" in retry.accessibleDescription()
        remote, interface = [], []
        dialog.remote_settings_saved.connect(remote.append)
        dialog.settings_saved.connect(interface.append)
        dialog._remote_call_timeout_spin.setValue(1)
        dialog._remote_op_timeout_spin.setValue(86_400)
        reuse.click()
        retry.click()
        dialog._button_box.button(_Button.Ok).click()
        assert remote == [{
            "remote_call_timeout_s": 1, "remote_op_timeout_s": 86_400,
            "remote_control_master": False, "remote_auto_reconnect": True,
        }]
        assert not set(REMOTE_SETTINGS_KEYS).intersection(interface[0])
        reopened = open_settings(path)
        assert reopened._remote_call_timeout_spin.value() == 1
        assert reopened._remote_op_timeout_spin.value() == 86_400
        assert not reopened._remote_control_master_cb.isChecked()
        assert reopened._remote_auto_reconnect_cb.isChecked()
        assert reopened._push_timeout_spin.value() == 1800
    finally:
        apply_theme(qapp, previous)


def test_failed_save_and_cancel_never_apply_reconnect(tmp_path, open_settings, monkeypatch):
    path = tmp_path / "settings.json"
    dialog = open_settings(path)
    saved = []
    dialog.remote_settings_saved.connect(saved.append)
    dialog._remote_auto_reconnect_cb.click()
    warning = Mock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    monkeypatch.setattr("src.ui.dialogs.settings_dialog.save_config", Mock(side_effect=OSError))
    dialog._button_box.button(_Button.Ok).click()
    assert warning.called and dialog.isVisible()
    dialog._button_box.button(_Button.Cancel).click()
    assert not saved and not path.exists()


def test_untouched_controls_preserve_a_concurrent_opt_out(tmp_path, open_settings):
    path = tmp_path / "settings.json"
    save_config(path, {"remote_auto_reconnect": True, "remote_control_master": True})
    dialog = open_settings(path)
    saved = []
    dialog.remote_settings_saved.connect(saved.append)
    save_config(path, {"remote_auto_reconnect": False, "remote_control_master": True})
    dialog._remote_call_timeout_spin.setValue(55)
    dialog._button_box.button(_Button.Ok).click()
    assert saved[0]["remote_auto_reconnect"] is False
    assert saved[0]["remote_control_master"] is True
    assert saved[0]["remote_call_timeout_s"] == 55
    assert load_config(path)["remote_auto_reconnect"] is False


def test_session_settings_do_not_leak_into_other_dialogs(open_settings, monkeypatch):
    write = Mock()
    monkeypatch.setattr("src.ui.dialogs.settings_dialog.save_config", write)
    dialog = open_settings()
    saved = []
    dialog.remote_settings_saved.connect(saved.append)
    dialog._remote_auto_reconnect_cb.click()
    dialog._remote_op_timeout_spin.setValue(450)
    dialog._button_box.button(_Button.Ok).click()
    reopened = open_settings(remote_settings=saved[0])
    assert reopened._remote_auto_reconnect_cb.isChecked()
    assert reopened._remote_op_timeout_spin.value() == 450
    separate = open_settings(interface=saved[0])
    assert not separate._remote_auto_reconnect_cb.isChecked()
    assert separate._remote_op_timeout_spin.value() == 300
    write.assert_not_called()
