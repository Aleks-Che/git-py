"""Review the fetched upstream and choose how to integrate its commits."""
from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from src.core.operations import PullPreview


def _label(text: str, *, role: str = "", bold: bool = False) -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    if role:
        label.setProperty("role", role)
    if bold:
        font = label.font()
        font.setBold(True)
        label.setFont(font)
    return label


def _field(title: str, text: str) -> QLineEdit:
    # Keep paths and refs selectable without interpreting HTML or forcing the
    # entire dialog to be as wide as the longest branch name.
    field = QLineEdit(text)
    field.setAccessibleName(title)
    field.setReadOnly(True)
    field.setCursorPosition(0)
    return field


def _revision(sha: str) -> QLabel:
    label = _label(sha[:12])
    label.setWordWrap(False)
    label.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setToolTip(sha)
    label.setAccessibleName(sha)
    return label


class PullDialog(QDialog):
    """Collect a strategy for this preview only. No Git operations run here."""

    def __init__(self, preview: PullPreview, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Pull from upstream")
        self.setModal(True)
        incoming = preview.behind > 0
        diverged = incoming and preview.ahead > 0
        if diverged:
            title = "Branches have diverged"
        elif incoming:
            title = "Fast-forward available"
        elif preview.ahead:
            title = "No incoming commits"
        else:
            title = "Already up to date"

        # Keep the action row on screen even with large fonts or a small display.
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(12)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(12)
        scroll.setWidget(body)
        layout.addWidget(scroll)
        header = QHBoxLayout()
        self._title = _label(title, role="warning" if diverged else "success", bold=True)
        font = self._title.font()
        if font.pointSize() > 0:
            font.setPointSize(font.pointSize() + 2)
        self._title.setFont(font)
        header.addWidget(self._title, 1)
        self._counts = _label(f"{preview.ahead} ahead   ·   {preview.behind} behind", bold=True)
        self._counts.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self._counts)
        content.addLayout(header)

        details = QGridLayout()
        details.setHorizontalSpacing(10)
        details.setVerticalSpacing(6)
        details.setColumnStretch(1, 1)
        details.addWidget(QLabel("Repository"), 0, 0)
        self._repository = _field("Repository", preview.repository)
        details.addWidget(self._repository, 0, 1, 1, 2)
        self._source = _field("Fetched from", f"{preview.remote}/{preview.upstream}")
        self._target = _field("Into local branch", preview.branch)
        self._fetched = _revision(preview.fetched)
        self._head = _revision(preview.head)
        for row, (field, revision) in enumerate((
            (self._source, self._fetched), (self._target, self._head),
        ), start=1):
            details.addWidget(QLabel(field.accessibleName()), row, 0)
            details.addWidget(field, row, 1)
            details.addWidget(revision, row, 2)
        content.addLayout(details)

        choices = QWidget()
        choices.setStyleSheet(
            "QRadioButton { spacing: 6px; padding: 3px 0; }"
            "QRadioButton::indicator { width: 10px; height: 10px; border-radius: 6px;"
            " border: 1px solid palette(text); }"
            "QRadioButton::indicator:checked { background: palette(link);"
            " border-color: palette(link); }"
            "QRadioButton:checked, QRadioButton:hover:enabled { color: palette(link); }"
            "QRadioButton:disabled { color: palette(placeholder-text); }"
            "QRadioButton::indicator:disabled { border-color: palette(placeholder-text); }"
        )
        content.addWidget(choices)
        choices.setVisible(incoming)
        grid = QGridLayout(choices)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(1, 1)
        grid.addWidget(_label("Choose a pull strategy", bold=True), 0, 0, 1, 2)
        self._ff_only = QRadioButton("Fast-forward only")
        self._merge = QRadioButton("Merge")
        self._rebase = QRadioButton("Rebase")
        self._ff_only.setEnabled(incoming and not diverged)
        self._merge.setEnabled(incoming)
        self._rebase.setEnabled(incoming and not preview.rebase_error)
        self._options = {
            "ff-only": self._ff_only, "merge": self._merge, "rebase": self._rebase,
        }
        if diverged:
            ff = "Unavailable because both branches have new commits."
            merge = "Add one merge commit and keep all existing commit IDs."
            rebase = "Replay local commits on the fetched tip. Their IDs will change."
        else:
            ff = "Advance only if the local branch has no unique commits."
            merge = "Fast-forward this time. No merge commit is needed."
            rebase = "Fast-forward this time. No local commits need replaying."
        for row, (option, description) in enumerate((
            (self._ff_only, ff), (self._merge, merge),
            (self._rebase, preview.rebase_error or rebase),
        ), start=1):
            option.setAccessibleDescription(description)
            role = "hint" if option is self._ff_only and diverged else ""
            if option is self._rebase and preview.rebase_error:
                role = "warning"
            grid.addWidget(option, row, 0, Qt.AlignmentFlag.AlignLeft)
            grid.addWidget(_label(description, role=role), row, 1)

        if incoming:
            note = "Cancel keeps the fetch result and leaves your local branch unchanged."
        elif preview.ahead:
            note = "Your local branch already contains every fetched commit. Nothing to pull."
        else:
            note = "Your local branch and its upstream point to the same commit."
        content.addWidget(_label(note, role="hint"))
        content.addStretch(1)

        standard = QDialogButtonBox.StandardButton
        buttons = QDialogButtonBox(standard.Cancel if incoming else standard.Close)
        self._cancel = buttons.button(standard.Cancel if incoming else standard.Close)
        self._confirm = buttons.addButton("Pull", QDialogButtonBox.ButtonRole.AcceptRole)
        self._confirm.setAutoDefault(False)
        self._confirm.setVisible(incoming)
        self._cancel.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._cancel.setFocus()
        for option in self._options.values():
            option.toggled.connect(self._selection_changed)
        self._merge.setChecked(incoming and not diverged)
        self._selection_changed()

        self.ensurePolished()
        available = self.screen().availableGeometry()
        width = min(570, available.width() - 36)
        height = content.heightForWidth(width - 32) + buttons.sizeHint().height() + 46
        self.resize(width, min(height, available.height() - 60))

    def strategy(self) -> str:
        """Return the selected strategy, or an empty string until one is available."""
        for key, option in self._options.items():
            if option.isEnabled() and option.isChecked():
                return key
        return ""

    def _selection_changed(self) -> None:
        self._confirm.setEnabled(bool(self.strategy()))

    def accept(self) -> None:
        if self.strategy():
            super().accept()
