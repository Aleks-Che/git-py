"""Dialogs and system integration are owned by the active repository page."""
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from src.ui.main_window import MainWindow


@pytest.mark.parametrize("answer", ["Yes", "No", "default"])
def test_published_rewrite_requires_explicit_confirmation(
    qtbot, tmp_path, monkeypatch, answer,
):
    window = MainWindow(config_path=tmp_path / "settings.json")
    qtbot.addWidget(window)
    monkeypatch.setattr(window.main_view_model(), "is_commit_pushed", lambda _sha: True)
    buttons = QMessageBox.StandardButton
    observed = []

    def respond():
        dialog = QApplication.activeModalWidget()
        if not isinstance(dialog, QMessageBox):
            return
        default = dialog.standardButton(dialog.defaultButton())
        observed.append((dialog.standardButtons(), default))
        if answer == "default":
            dialog.defaultButton().click()
        else:
            dialog.button(getattr(buttons, answer)).click()

    QTimer.singleShot(0, respond)
    approved = window.active_page._confirm_history_rewrite("a" * 40, "Drop commit")
    assert observed == [(buttons.Yes | buttons.No, buttons.No)]
    assert approved is (answer == "Yes")


def test_page_writes_clipboard_requests_from_its_session(qtbot, tmp_path):
    window = MainWindow(config_path=tmp_path / "settings.json")
    qtbot.addWidget(window)
    window.main_view_model().copy_repo_path(str(tmp_path))
    assert QApplication.clipboard().text() == str(tmp_path)
    window.main_view_model().copy_repo_path("")
    assert QApplication.clipboard().text() == str(tmp_path)
