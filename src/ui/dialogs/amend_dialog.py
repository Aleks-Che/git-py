"""Final review of the message, target and staged contents before rewriting HEAD."""
from __future__ import annotations

from PySide6.QtCore import QStringListModel, Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListView,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.viewmodels.commit_panel_viewmodel import AmendRequest


class AmendDialog(QDialog):
    """Display a fixed preview. A fresh confirmation is required after index changes."""

    def __init__(
        self, request: AmendRequest, parent: QWidget | None = None, *, hooks: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Amend last commit")
        self.resize(540, 430)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        def label(text: str) -> QLabel:
            item = QLabel(text)
            item.setTextFormat(Qt.TextFormat.PlainText)
            item.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            item.setWordWrap(True)
            layout.addWidget(item)
            return item

        preview = request.preview
        branch = preview.branch or "Detached HEAD"
        title = label(f"Replace {preview.sha[:10]}  ·  {branch}")
        title.setToolTip(preview.sha)
        title.setStyleSheet("font-size: 15px; font-weight: 600;")
        label(f"Keep author   {preview.author_name} <{preview.author_email}>")
        if preview.published:
            refs = ", ".join(preview.published_refs[:3])
            if len(preview.published_refs) > 3:
                refs += " …"
            warning = label(
                f"Published history · {refs}\n"
                "Amending rewrites a commit reachable from a remote-tracking branch. "
                "Coordinate with collaborators before pushing.",
            )
            warning.setProperty("role", "caution")
        layout.addWidget(QLabel("New commit message"))
        message = QPlainTextEdit()
        message.setPlainText(request.message)
        message.setReadOnly(True)
        message.setAccessibleName("New commit message")
        layout.addWidget(message, 1)

        if preview.staged_paths:
            label(f"Include all staged changes  ·  {len(preview.staged_paths)}")
            files = QListView()
            files.setObjectName("amendFiles")
            files.setAccessibleName("Staged paths")
            files.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
            files.setUniformItemSizes(True)
            files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
            files.setModel(QStringListModel(list(preview.staged_paths), files))
            layout.addWidget(files, 1)
        else:
            label("Message only · No staged changes")
        if hooks:
            label(
                "Git hooks are enabled. They can change the message, stage other files "
                "or reject this amend.",
            ).setProperty("role", "caution")
        else:
            label("Unstaged changes stay in your working folder. Nothing will be pushed.")
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._confirm = buttons.addButton("Amend commit", QDialogButtonBox.ButtonRole.AcceptRole)
        self._confirm.setAutoDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setDefault(True)
        cancel.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
