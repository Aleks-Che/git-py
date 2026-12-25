"""Collect an SSH server and an existing checkout without starting any Git operation."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFormLayout, QLabel, QVBoxLayout, QWidget

from src.core.exceptions import GitError
from src.core.remote.clone import validate_remote_path
from src.ui.dialogs.ssh_repository_dialog import SshRepositoryDialog


class OpenRemoteDialog(SshRepositoryDialog):
    """Request a repository session on an SSH server."""

    remote_open_requested = Signal(object, str)  # SshTarget, remote_path

    def __init__(
        self, parent: QWidget | None = None, *, ssh_config_path: str | Path | None = None,
    ) -> None:
        super().__init__(parent, ssh_config_path=ssh_config_path)
        self.setWindowTitle("Open Remote Repository")
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        intro = QLabel("Open an existing Git repository over SSH. Changes are made on the server.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self._add_remote_fields(
            form, path_hint=(
                "Enter the repository folder on the server. "
                "Relative paths start in your home directory."
            ),
        )
        layout.addLayout(form)
        self._add_actions(layout, "Open", self._on_accept)
        self.resize(min(560, self.screen().availableGeometry().width() - 24), 240)
        self._activate_server_fields()
        if self._use_config.isChecked():
            self._remote_path_edit.setFocus()
        else:
            self._host_edit.setFocus()

    def _on_accept(self) -> None:
        path = self._remote_path_edit.text().strip()
        try:
            target = self._selected_server()
            validate_remote_path(path)
        except GitError as exc:
            self._show_validation_error(exc)
            return
        self.remote_open_requested.emit(target, path)
        self.accept()


__all__ = ["OpenRemoteDialog"]
