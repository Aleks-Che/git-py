"""Choose one new server branch and optionally remember it as the upstream."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from src.viewmodels.main_viewmodel import PublicationRequest


class PublishBranchDialog(QDialog):
    """Collect intent only. The caller submits the confirmed snapshot to the VM."""

    def __init__(self, request: PublicationRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Publish Branch")
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        def display(text: str = "") -> QLabel:
            label = QLabel(text)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            return label

        source = request.source
        form.addRow("Repository", display(source.path))
        form.addRow("From", display(f"refs/heads/{source.branch} · {source.sha[:12]}"))
        self._remote = QComboBox()
        self._remote.setPlaceholderText("Choose a remote")
        self._remote.addItems(source.remotes)
        self._remote.setCurrentIndex(0 if len(source.remotes) == 1 else -1)
        form.addRow("&Remote", self._remote)
        self._branch = QLineEdit(source.branch)
        self._branch.setClearButtonEnabled(True)
        form.addRow("New &branch", self._branch)
        self._target = display()
        form.addRow("To", self._target)
        self._upstream = QCheckBox("Set the new branch as upstream for future pulls")
        layout.addWidget(self._upstream)
        self._push_note = display()
        layout.addWidget(self._push_note)
        layout.addWidget(display(
            "Publication stops if the branch already exists on the server. "
            "Undo cannot remove a published branch.",
        ))

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        publish = buttons.addButton("Publish Branch", QDialogButtonBox.ButtonRole.AcceptRole)
        publish.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        def preview() -> None:
            remote, branch, track = self.selection()
            error = request.validation_error(remote, branch)
            self._target.setText(error or f"{remote} · refs/heads/{branch}")
            publish.setEnabled(not error)
            override = source.push_override
            different = override and override != remote
            self._push_note.setVisible(bool(not error and track and different))
            if override:
                self._push_note.setText(
                    f"Pull will use {remote}/{branch}. Your separate push remote "
                    f"will remain {override}.",
                )

        self._remote.currentIndexChanged.connect(preview)
        self._branch.textChanged.connect(preview)
        self._upstream.toggled.connect(preview)
        preview()
        if self._remote.currentIndex() < 0:
            self._remote.setFocus()
        else:
            self._branch.setFocus()
            self._branch.selectAll()

    def selection(self) -> tuple[str, str, bool]:
        return self._remote.currentText(), self._branch.text(), self._upstream.isChecked()
