"""Destination of a successful SSH clone, kept separate from all local panels."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFormLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from src.ui.widgets.repo_bar_widget import globe_icon
from src.utils.theme import Theme, current_theme, watch_theme
from src.viewmodels.repo_tabs_viewmodel import RepoTab


class RemoteClonePanel(QWidget):
    """Show the actual checkout location. No local Git or terminal actions here."""

    copy_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        details = QWidget()
        details.setMaximumWidth(560)
        content = QVBoxLayout(details)
        content.setSpacing(14)
        self._icon = QLabel()
        content.addWidget(self._icon, alignment=Qt.AlignmentFlag.AlignHCenter)
        title = QLabel("Repository cloned on server")
        font = title.font()
        font.setBold(True)
        font.setPointSizeF(max(14, font.pointSizeF() * 1.4))
        title.setFont(font)
        content.addWidget(title, alignment=Qt.AlignmentFlag.AlignHCenter)
        form = QFormLayout()
        self._server = QLineEdit(readOnly=True)
        self._directory = QLineEdit(readOnly=True)
        form.addRow("SSH server", self._server)
        form.addRow("Directory", self._directory)
        content.addLayout(form)
        hint = QLabel(
            "The working copy is on the server. History and file changes "
            "are not available in remote tabs yet.",
        )
        hint.setWordWrap(True)
        content.addWidget(hint)
        copy = QPushButton("Copy directory path")
        copy.clicked.connect(lambda: self.copy_requested.emit(self._directory.text()))
        content.addWidget(copy, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(details)
        self._refresh_icon(current_theme())
        watch_theme(self._refresh_icon)

    def _refresh_icon(self, _theme: Theme) -> None:
        self._icon.setPixmap(globe_icon().pixmap(40, 40))

    def set_tab(self, tab: RepoTab) -> None:
        self._server.setText(tab.target.label)
        self._directory.setText(tab.path)
        self._directory.setCursorPosition(0)
