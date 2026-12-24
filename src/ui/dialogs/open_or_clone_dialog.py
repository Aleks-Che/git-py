"""Dialog offering to open or clone a repository.

Shown when the user clicks the ``+`` tab in the repo bar.
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class OpenOrCloneDialog(QDialog):
    """Pick a local folder, an existing checkout over SSH, or a fresh clone."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Repository")
        self.resize(420, 240)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        label = QLabel("Choose how to add a repository")
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        layout.addWidget(label)

        self._open_btn = QPushButton("Open local…")
        self._open_btn.clicked.connect(lambda: self.done(1))

        self._remote_btn = QPushButton("Open remote…")
        self._remote_btn.setToolTip("Open an existing repository on an SSH server")
        self._remote_btn.clicked.connect(lambda: self.done(3))

        self._clone_btn = QPushButton("Clone…")
        self._clone_btn.setToolTip("Clone to this computer or to an SSH server")
        self._clone_btn.clicked.connect(lambda: self.done(2))
        for button in (self._open_btn, self._remote_btn, self._clone_btn):
            button.setMinimumHeight(40)
            layout.addWidget(button)

        layout.addStretch()

        self._cancel_btn = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._cancel_btn.rejected.connect(self.reject)
        layout.addWidget(self._cancel_btn)

    def choice(self) -> str | None:
        """Return a short action name, or None after cancellation."""
        return {1: "open", 2: "clone", 3: "remote"}.get(self.exec())


__all__ = ["OpenOrCloneDialog"]
