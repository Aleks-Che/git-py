"""CloneDialog switches destinations without starting a transport or exposing secrets."""
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QLineEdit
from src.core.remote.target import SshTarget
from src.ui.dialogs.clone_dialog import CloneDialog
from src.utils.theme import get_theme, stylesheet_for_theme

_SOURCE = "git@example.org:team/project.git"
_DEST = "~/code/Final folder"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    folder = tmp_path / ".ssh"
    folder.mkdir()
    return folder / "config"


def _show(qtbot, **kwargs):
    dialog = CloneDialog(**kwargs)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    return dialog


def _remote(dialog):
    dialog._tabs.setCurrentIndex(1)
    dialog._remote_url_edit.setText(_SOURCE)
    dialog._remote_path_edit.setText(_DEST)
    return dialog._button_box.button(QDialogButtonBox.StandardButton.Ok)


def test_alias_discovery_on_first_visit_and_remote_signal_only(qtbot, config):
    dialog = _show(qtbot)
    assert [dialog._tabs.tabText(i) for i in range(2)] == ["Local", "Remote"]
    assert dialog._tabs.currentIndex() == 0
    config.write_text("""
        Include servers.d/*
        Host build
            ProxyJump gateway
            HostName builder.example.org
            IdentityFile "~/.ssh/private key"
            User engineer
            Port 2222
        Host other
        Host *
    """, encoding="utf-8")
    (config.parent / "servers.d").mkdir()
    (config.parent / "servers.d" / "hidden").write_text("Host hidden", encoding="utf-8")
    clone = _remote(dialog)
    assert dialog._use_config.isChecked() and dialog._use_config.isEnabled()
    assert dialog._server_combo.isVisible() and not dialog._host_edit.isVisible()
    assert dialog._server_combo.count() == 2
    assert "Include" in dialog._remote_notice.text() and dialog._remote_notice.isVisible()
    assert "engineer@builder.example.org:2222" in dialog._server_combo.currentText()
    assert "private key" not in dialog._server_combo.currentText()
    dialog.accepted.connect(lambda *args: pytest.fail("unexpected local clone"))
    with qtbot.waitSignal(dialog.remote_clone_requested) as emitted:
        qtbot.mouseClick(clone, Qt.MouseButton.LeftButton)
    assert emitted.args == [
        SshTarget("build", "engineer", 2222, "~/.ssh/private key", from_config=True),
        _DEST, _SOURCE,
    ]
    assert dialog.result() == QDialog.DialogCode.Accepted


@pytest.mark.parametrize("configured", [True, False])
def test_manual_server_does_not_inherit_config(qtbot, config, configured):
    if configured:
        config.write_text("Host dev\n User someone\n Port 443\n", encoding="utf-8")
    dialog = _show(qtbot)
    _remote(dialog)
    if configured:
        qtbot.mouseClick(dialog._use_config, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
    else:
        assert not dialog._use_config.isEnabled()
        assert "No ~/.ssh/config" in dialog._remote_notice.text()
    assert dialog._host_edit.isVisible() and not dialog._server_combo.isVisible()
    assert dialog._port_edit.text() == "22" and not dialog._user_edit.text()
    dialog._host_edit.setText("test.example.org")
    dialog._user_edit.setText("runner")
    dialog._port_edit.setText("2201")
    dialog._remote_path_edit.setText("/srv/project with spaces")
    dialog._remote_url_edit.setText("https://example.org/project.git")
    if configured:
        dialog._use_config.setChecked(True)
        assert not dialog._host_edit.isVisible()
        dialog._use_config.setChecked(False)
    dialog._remote_path_edit.setFocus()
    with qtbot.waitSignal(dialog.remote_clone_requested, timeout=1000) as emitted:
        qtbot.keyClick(dialog._remote_path_edit, Qt.Key.Key_Return)
    assert emitted.args == [
        SshTarget("test.example.org", "runner", 2201),
        "/srv/project with spaces", "https://example.org/project.git",
    ]


def test_switching_back_preserves_local_draft_and_local_api(qtbot, config):
    config.write_text("Host ci\nHost selected\n", encoding="utf-8")
    dialog = _show(qtbot, default_path="local/path")
    dialog.set_provider("GitHub")
    dialog.set_url("https://example.org/local.git")
    clone = _remote(dialog)
    dialog._server_combo.setCurrentIndex(1)
    dialog._tabs.setCurrentIndex(0)
    config.write_text("Host changed\n", encoding="utf-8")
    dialog._tabs.setCurrentIndex(1)
    assert dialog._server_combo.currentData().host == "selected"
    assert dialog._remote_url_edit.text() == _SOURCE
    assert dialog._remote_path_edit.text() == _DEST
    dialog._tabs.setCurrentIndex(0)
    assert dialog.provider() == "GitHub"
    assert dialog.url() == "https://example.org/local.git"
    assert dialog.local_path() == "local/path"
    dialog.remote_clone_requested.connect(lambda *args: pytest.fail("unexpected remote clone"))
    with qtbot.waitSignal(dialog.accepted) as emitted:
        clone.click()
    assert emitted.args == [dialog.url(), str(Path("local/path/local"))]

    reopened = _show(qtbot)
    _remote(reopened)
    assert reopened._server_combo.count() == 1
    assert reopened._server_combo.currentData().host == "changed"


@pytest.mark.parametrize("data", [b"", b"Include hosts\nHost *", b"Host bad\n Port -1"])
def test_present_config_with_no_named_hosts_has_manual_fallback(qtbot, config, data):
    config.write_bytes(data)
    dialog = _show(qtbot)
    clone = _remote(dialog)
    assert dialog._use_config.isChecked()
    assert not clone.isEnabled()
    assert "No named hosts" in dialog._remote_notice.text()
    dialog._use_config.setChecked(False)
    assert clone.isEnabled() and dialog._host_edit.isVisible()
    assert not dialog._remote_notice.isVisible()
    dialog._host_edit.setText("manual")
    with qtbot.waitSignal(dialog.remote_clone_requested) as emitted:
        clone.click()
    assert emitted.args[0] == SshTarget("manual")


def test_unreadable_config_offers_manual_fields_and_never_echoes_it(qtbot, config):
    config.write_bytes(b"Host secret\xff")
    dialog = _show(qtbot)
    clone = _remote(dialog)
    assert dialog._host_edit.isVisible() and not dialog._use_config.isChecked()
    assert clone.isEnabled()
    assert "Cannot read" in dialog._remote_notice.text()
    assert "secret" not in dialog._remote_notice.text()


@pytest.mark.parametrize(("field", "value"), [
    ("host", ""), ("host", "-V"), ("user", "bad user"), ("port", "0"),
    ("port", "65536"), ("port", ""), ("port", "22x"), ("remote_path", ""),
    ("remote_path", r"C:\projects\repo"), ("remote_url", "file:///local/repo"),
])
def test_invalid_target_or_clone_stays_open(qtbot, config, field, value):
    dialog = _show(qtbot)
    clone = _remote(dialog)
    dialog._host_edit.setText("host")
    getattr(dialog, f"_{field}_edit").setText(value)
    dialog.remote_clone_requested.connect(lambda *args: pytest.fail("unexpected remote clone"))
    clone.click()
    assert dialog.isVisible() and dialog._remote_error.isVisible()
    assert dialog._remote_error.text() and dialog._remote_path_edit.isEnabled()
    dialog.reject()


@pytest.mark.parametrize("url", [
    "https://user:secret@example.org/project.git", "https://secret@example.org/project.git",
    "ssh://git:secret@example.org/project.git", "https://example.org/project?token=secret",
    "git:secret@example.org:project.git", "https://example.org/project#secret",
])
def test_credentials_not_displayed_on_paste_or_error(qtbot, config, url):
    config.write_text("Host bad:secret@host\nHost valid\n", encoding="utf-8")
    dialog = _show(qtbot)
    clone = _remote(dialog)
    assert dialog._server_combo.count() == 1
    dialog._remote_url_edit.setText(url)
    assert "secret" not in dialog._remote_url_edit.displayText()
    clone.click()
    assert dialog.isVisible() and dialog._remote_error.isVisible()
    assert all("secret" not in label.text() for label in dialog.findChildren(QLabel))
    dialog._remote_url_edit.setText("ssh://git@example.org/project.git")
    assert dialog._remote_url_edit.echoMode() == QLineEdit.EchoMode.Normal
    assert not dialog._remote_error.isVisible()
    dialog.reject()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_compact_layout_keeps_clone_and_validation_visible(qtbot, config, theme):
    config.write_text(f"Include other.conf\nHost {'h' * 180}\n", encoding="utf-8")
    dialog = _show(qtbot)
    dialog.setStyleSheet(stylesheet_for_theme(get_theme(theme)))
    dialog.resize(460, 360)
    clone = _remote(dialog)
    assert dialog.width() <= 460
    dialog._use_config.setChecked(False)
    dialog._remote_url_edit.clear()
    clone.click()
    qtbot.waitUntil(dialog._remote_error.isVisible)
    assert dialog.width() <= 460
    for field in (dialog._host_edit, dialog._user_edit, dialog._port_edit,
                  dialog._remote_error, dialog._remote_path_edit, clone):
        assert field.isVisible()
        assert dialog.rect().contains(field.mapTo(dialog, field.rect().bottomRight()))
    assert dialog._remote_error.height() >= dialog._remote_error.heightForWidth(
        dialog._remote_error.width(),
    )
    assert dialog._port_edit.x() > dialog._host_edit.geometry().right()
    dialog.reject()
