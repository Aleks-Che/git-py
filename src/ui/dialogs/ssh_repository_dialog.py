"""Server selection and validation shared by opening and cloning over SSH."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.core.exceptions import GitError
from src.core.remote.clone import looks_like_remote_url
from src.core.remote.ssh_config import read_ssh_config
from src.core.remote.target import SshTarget


class SshRepositoryDialog(QDialog):
    """Provide one SSH address form without connecting to any server."""

    def __init__(
        self, parent: QWidget | None, *, ssh_config_path: str | Path | None,
    ) -> None:
        super().__init__(parent)
        self._ssh_config_path = ssh_config_path
        self._config_loaded = False

    @staticmethod
    def _note(text: str = "", role: str = "hint") -> QLabel:
        note = QLabel(text)
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setProperty("role", role)
        note.setWordWrap(True)
        note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return note

    def _add_remote_fields(self, form: QFormLayout, *, path_hint: str) -> None:
        self._remote_form = form
        form.setVerticalSpacing(9)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._use_config = QCheckBox("Choose a server from ~/.ssh/config")
        form.addRow(self._use_config)
        self._remote_notice = self._note()
        form.addRow(self._remote_notice)
        self._server_combo = QComboBox()
        self._server_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._server_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self._server_combo.setMinimumContentsLength(12)
        self._server_combo.currentTextChanged.connect(self._server_combo.setToolTip)
        form.addRow("S&erver", self._server_combo)

        self._host_edit = QLineEdit()
        self._host_edit.setPlaceholderText("server.example.org")
        self._user_edit = QLineEdit()
        self._user_edit.setPlaceholderText("Optional, defaults to your local username")
        self._port_edit = QLineEdit("22")
        self._port_edit.setInputMethodHints(Qt.InputMethodHint.ImhDigitsOnly)
        self._port_edit.setMaximumWidth(80)
        self._host_row = QHBoxLayout()
        self._host_row.setSpacing(8)
        self._host_row.addWidget(self._host_edit, 1)
        port_label = QLabel("&Port")
        port_label.setBuddy(self._port_edit)
        self._host_row.addWidget(port_label)
        self._host_row.addWidget(self._port_edit)
        form.addRow("&Host", self._host_row)
        form.labelForField(self._host_row).setBuddy(self._host_edit)
        form.addRow("&User", self._user_edit)
        self._manual_note = self._note(
            "Manual mode uses your SSH agent or default keys without ~/.ssh/config.",
        )
        form.addRow(self._manual_note)
        self._remote_path_edit = QLineEdit()
        self._remote_path_edit.setPlaceholderText("~/projects/project")
        form.addRow("Remote &folder", self._remote_path_edit)
        form.addRow(self._note(path_hint))
        self._remote_error = self._note(role="danger")
        form.addRow(self._remote_error)
        self._remote_error.hide()
        self._use_config.toggled.connect(self._show_server_fields)
        for field in (self._host_edit, self._user_edit, self._port_edit, self._remote_path_edit):
            field.textChanged.connect(self._remote_error.hide)
            # A pasted URL may include a password or access token.
            field.textChanged.connect(lambda text, edit=field: edit.setEchoMode(
                QLineEdit.EchoMode.Password if looks_like_remote_url(text.strip())
                else QLineEdit.EchoMode.Normal,
            ))
        self._server_combo.currentIndexChanged.connect(self._remote_error.hide)

    def _add_actions(
        self, layout: QVBoxLayout, text: str, submit: Callable[[], None],
    ) -> None:
        self._button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        )
        self._button_box.accepted.connect(submit)
        self._button_box.rejected.connect(self.reject)
        ok_btn = self._button_box.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText(text)
            ok_btn.setProperty("role", "primary")
            ok_btn.setDefault(True)
        layout.addWidget(self._button_box)

    def _activate_server_fields(self) -> None:
        if not self._config_loaded:
            self._load_servers()
        self._show_server_fields()

    def _show_validation_error(self, error: GitError) -> None:
        self._remote_error.setText(str(error))
        self._remote_error.show()
        self._fit_page()

    def _fit_page(self) -> None:
        self.layout().activate()
        height = max(self.minimumSizeHint().height(), self.heightForWidth(self.width()))
        self.resize(self.width(), height)
        screen = self.screen().availableGeometry()
        frame = self.frameGeometry()
        if self.isVisible() and frame.bottom() > screen.bottom():
            self.move(self.x(), max(screen.top(), screen.bottom() - frame.height() + 1))

    def _load_servers(self) -> None:
        self._config_loaded = True
        notices = []
        try:
            config = read_ssh_config(self._ssh_config_path)
        except GitError as exc:
            config = None
            notices.append(str(exc))
        if config is not None:
            skipped = config.incomplete
            for entry in config.hosts:
                try:
                    # Preserve the alias for SSH so ProxyJump, multiple keys
                    # and other OpenSSH options still apply on connection.
                    target = SshTarget(
                        host=entry.name, user=entry.user, port=entry.port,
                        identity_file=entry.identity_file, from_config=True,
                    )
                    address = SshTarget(
                        host=entry.host_name.replace("%h", entry.name),
                        user=entry.user, port=entry.port,
                    )
                except GitError:
                    skipped = True
                    continue
                label = target.host
                if label != address.label:
                    label += f"  ·  {address.label}"
                self._server_combo.addItem(label, target)
            if not config.found:
                notices.append("No ~/.ssh/config found. Enter the server details below.")
            if config.has_include:
                notices.append("Include files are omitted from this list. SSH still reads them.")
            if skipped:
                notices.append("Some SSH entries could not be listed.")
            if config.found and not self._server_combo.count():
                notices.append("No named hosts found. Uncheck the box to enter a server manually.")
        self._remote_notice.setText(" ".join(notices))
        found = config is not None and config.found
        self._use_config.setEnabled(found)
        with QSignalBlocker(self._use_config):
            self._use_config.setChecked(found)

    def _show_server_fields(self) -> None:
        configured = self._use_config.isChecked()
        self._remote_notice.setVisible(
            bool(self._remote_notice.text()) and (configured or not self._use_config.isEnabled()),
        )
        self._remote_form.setRowVisible(self._server_combo, configured)
        for field in (self._host_row, self._user_edit, self._manual_note):
            self._remote_form.setRowVisible(field, not configured)
        self._remote_error.hide()
        self._button_box.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            not configured or self._server_combo.count() > 0,
        )
        self._fit_page()

    def _selected_server(self) -> SshTarget:
        if self._use_config.isChecked():
            target = self._server_combo.currentData()
            if not target:
                raise GitError("Choose a server or enter its address manually.")
            return target
        port = self._port_edit.text().strip()
        if not port.isascii() or not port.isdecimal() or len(port) > 5:
            raise GitError("Enter a port between 1 and 65535.")
        return SshTarget(
            host=self._host_edit.text().strip(), user=self._user_edit.text().strip(),
            port=int(port),
        )
