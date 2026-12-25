"""Use the SSH address form to open an existing repository, without running SSH."""

from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel
from src.core.remote.ssh_config import read_ssh_config
from src.core.remote.target import SshTarget
from src.ui.dialogs.clone_dialog import CloneDialog
from src.ui.dialogs.open_or_clone_dialog import OpenOrCloneDialog
from src.ui.dialogs.open_remote_dialog import OpenRemoteDialog
from src.utils.theme import get_theme, stylesheet_for_theme


@pytest.mark.parametrize(("button", "choice"), [
    ("_open_btn", "open"), ("_remote_btn", "remote"), ("_clone_btn", "clone"), (None, None),
])
def test_add_repository_choice(qtbot, button, choice):
    dialog = OpenOrCloneDialog()
    qtbot.addWidget(dialog)
    assert dialog._remote_btn.text() == "Open remote…"
    QTimer.singleShot(0, getattr(dialog, button).click if button else dialog.reject)
    assert dialog.choice() == choice


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config"
    path.write_text("""
        Include servers.d/*
        Host other
        Host workstation
            HostName example.org
            User developer
            Port 2202
            IdentityFile "~/.ssh/private key"
    """, encoding="utf-8")
    return path


def _show(qtbot, config):
    dialog = OpenRemoteDialog(ssh_config_path=config)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    return dialog, dialog._button_box.button(QDialogButtonBox.StandardButton.Ok)


@pytest.mark.parametrize("path", ["/", "~/", ".", "work/Проект 'A' & B", "/opt/git/my project"])
def test_open_existing_repository_by_alias_on_enter(qtbot, config, path):
    dialog, submit = _show(qtbot, config)
    assert submit.text() == "Open" and submit.isDefault()
    assert not hasattr(dialog, "_remote_url_edit")
    assert dialog._use_config.isChecked() and dialog._server_combo.isVisible()
    assert "Include" in dialog._remote_notice.text()
    assert any(
        "Changes are made on the server" in label.text() for label in dialog.findChildren(QLabel)
    )
    dialog._server_combo.setCurrentIndex(1)
    assert "developer@example.org:2202" in dialog._server_combo.currentText()
    assert "private key" not in dialog._server_combo.toolTip()
    dialog._remote_path_edit.setText(path)
    with qtbot.waitSignal(dialog.remote_open_requested, timeout=1000) as emitted:
        qtbot.keyClick(dialog._remote_path_edit, Qt.Key.Key_Return)
    assert emitted.args == [
        SshTarget("workstation", "developer", 2202, "~/.ssh/private key", from_config=True),
        path,
    ]
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_alias_list_is_read_once_per_open_dialog(qtbot, config, monkeypatch):
    read_config = Mock(wraps=read_ssh_config)
    monkeypatch.setattr("src.ui.dialogs.ssh_repository_dialog.read_ssh_config", read_config)
    dialog, _ = _show(qtbot, config)
    dialog._server_combo.setCurrentIndex(1)
    dialog._use_config.click()
    assert dialog._host_edit.isVisible()
    config.write_text("Host updated\n User alex\n", encoding="utf-8")
    dialog._use_config.click()
    assert dialog._server_combo.isVisible() and dialog._server_combo.count() == 2
    assert dialog._server_combo.currentData().host == "workstation"
    read_config.assert_called_once_with(config)
    dialog.reject()

    reopened, _ = _show(qtbot, config)
    assert read_config.call_count == 2
    assert reopened._use_config.isChecked() and reopened._server_combo.count() == 1
    assert reopened._server_combo.currentData() == SshTarget("updated", "alex", from_config=True)
    assert not reopened._remote_notice.isVisible()


@pytest.mark.parametrize("path", ["/", "~/"])
def test_clone_still_requires_a_destination_below_root_or_home(qtbot, config, path):
    dialog = CloneDialog(ssh_config_path=config)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog._tabs.setCurrentIndex(1)
    dialog._remote_url_edit.setText("https://example.org/repo.git")
    dialog._remote_path_edit.setText(path)
    dialog.remote_clone_requested.connect(lambda *_: pytest.fail("unexpected clone"))
    dialog._button_box.button(QDialogButtonBox.StandardButton.Ok).click()
    assert dialog.isVisible() and dialog._remote_error.isVisible()
    assert "directory" in dialog._remote_error.text()


@pytest.mark.parametrize("mode", ["switch", "missing", "no aliases", "unreadable"])
def test_open_manually_independent_of_config(qtbot, config, mode):
    if mode == "missing":
        config.unlink()
    elif mode == "no aliases":
        config.write_text("Host *\n  User fallback\n", encoding="utf-8")
    elif mode == "unreadable":
        config.write_bytes(b"Host hidden\xff")
    dialog, submit = _show(qtbot, config)
    if mode == "no aliases":
        assert not submit.isEnabled()
    if mode in ("switch", "no aliases"):
        dialog._use_config.setChecked(False)
    else:
        assert not dialog._use_config.isEnabled()
    assert dialog._host_edit.isVisible() and dialog._manual_note.isVisible()
    assert not dialog._server_combo.isVisible() and submit.isEnabled()
    dialog._host_edit.setText("example.com")
    dialog._user_edit.setText("me")
    dialog._port_edit.setText("2201")
    dialog._remote_path_edit.setText("~/dev/repo")
    if mode == "switch":
        dialog._use_config.setChecked(True)
        dialog._use_config.setChecked(False)
    with qtbot.waitSignal(dialog.remote_open_requested) as emitted:
        submit.click()
    assert emitted.args == [SshTarget("example.com", "me", 2201), "~/dev/repo"]


@pytest.mark.parametrize(("field", "value"), [
    ("_host_edit", "-host"), ("_user_edit", "bad user"), ("_port_edit", "65536"),
    ("_remote_path_edit", ""), ("_remote_path_edit", "  "), ("_remote_path_edit", "~bob/p"),
    ("_remote_path_edit", "~//srv"), ("_remote_path_edit", "bad\npath"),
    ("_remote_path_edit", r"C:\repos\office"), ("_remote_path_edit", "git@forge:path"),
    ("_remote_path_edit", "https://user:secret@forge/repo"),
    ("_host_edit", "ssh://user:secret@host"),
])
def test_invalid_input_and_escape_never_request_open(qtbot, config, field, value):
    dialog, submit = _show(qtbot, config)
    dialog.remote_open_requested.connect(lambda *_: pytest.fail("unexpected server request"))
    dialog._use_config.setChecked(False)
    dialog._host_edit.setText("server")
    dialog._remote_path_edit.setText("~/repo")
    edit = getattr(dialog, field)
    edit.setText(value)
    submit.click()
    assert dialog.isVisible() and dialog._remote_error.isVisible()
    assert "secret" not in edit.displayText()
    assert "secret" not in dialog._remote_error.text()
    edit.setText("corrected")
    assert not dialog._remote_error.isVisible()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible() and dialog.result() == QDialog.DialogCode.Rejected


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_narrow_form_with_validation_message(qtbot, config, theme):
    dialog, submit = _show(qtbot, config)
    dialog.setStyleSheet(stylesheet_for_theme(get_theme(theme)))
    dialog.resize(420, 270)
    dialog._use_config.setChecked(False)
    dialog._host_edit.setText("server")
    submit.click()
    qtbot.waitUntil(dialog._remote_error.isVisible)
    assert dialog.width() <= 420
    for field in (dialog._host_edit, dialog._user_edit, dialog._port_edit,
                  dialog._remote_error, dialog._remote_path_edit, submit):
        assert field.isVisible()
        assert dialog.rect().contains(field.mapTo(dialog, field.rect().bottomRight()))
    assert dialog._remote_error.height() >= dialog._remote_error.heightForWidth(
        dialog._remote_error.width(),
    )
