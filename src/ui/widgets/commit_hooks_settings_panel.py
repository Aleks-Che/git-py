"""Local commit-hook permissions for the active working copy."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from src.utils.config import MAX_COMMIT_HOOK_TIMEOUT_SECONDS


def _label(text: str, *, role: str = "", bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    if role:
        label.setProperty("role", role)
    if bold:
        font = label.font()
        font.setBold(True)
        label.setFont(font)
    return label


class CommitHooksSettingsPanel(QWidget):
    """Edit a draft permission and timeout without running or discovering hooks."""

    def __init__(
        self, working_copy: str | None, enabled: bool, timeout_seconds: int,
        *, temporary: bool = False,
    ) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(_label("Working copy", bold=True))
        self._path = QLineEdit(working_copy or "")
        self._path.setAccessibleName("Active working copy")
        self._path.setReadOnly(True)
        self._path.setPlaceholderText("Open a repository to allow Git hooks.")
        self._path.setCursorPosition(0)
        layout.addWidget(self._path)
        layout.addWidget(_label(
            "Git hooks run arbitrary code under your account. They can modify files, stage "
            "changes, rewrite commit messages or reject a commit. Git can also load scripts "
            "from outside this working copy through core.hooksPath.",
            role="caution",
        ))
        self._enabled = QCheckBox("I trust this working copy to run Git hooks on commit and amend")
        self._enabled.setEnabled(bool(working_copy))
        self._enabled.setChecked(bool(working_copy) and enabled)
        layout.addWidget(self._enabled)
        layout.addWidget(_label(
            "New or replaced hooks at this path will also run. "
            "Each linked working copy needs its own permission.",
            role="hint",
        ))
        layout.addSpacing(8)
        layout.addWidget(_label("Timeout for all trusted working copies", bold=True))
        self._timeout = QSpinBox()
        self._timeout.setRange(1, MAX_COMMIT_HOOK_TIMEOUT_SECONDS)
        self._timeout.setSuffix(" s")
        self._timeout.setValue(timeout_seconds)
        self._timeout.setAccessibleName("Commit hook timeout in seconds")
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        form.addRow("Commit or amend", self._timeout)
        layout.addLayout(form)
        layout.addWidget(_label(
            "The limit covers Git and all its hooks. If it expires, check the latest commit "
            "and local changes before retrying.",
            role="hint",
        ))
        layout.addStretch(1)
        scope = "These settings apply to this session only." if temporary else (
            "These settings stay on this computer."
        )
        layout.addWidget(_label(scope + " Interface exports exclude them.", role="hint"))

    def allows_hooks(self) -> bool:
        return self._enabled.isEnabled() and self._enabled.isChecked()

    def timeout_seconds(self) -> int:
        return self._timeout.value()
