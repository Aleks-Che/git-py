"""Pinned branch controls and an inline editor for creating a branch from HEAD."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QVBoxLayout, QWidget

from src.ui.icons import toolbar_icon
from src.ui.widgets.commit_controls import panel_button
from src.utils.theme import Theme, current_theme, watch_theme


class BranchesBarWidget(QWidget):
    fold_requested = Signal()
    create_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("changesBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 8, 8)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(4)
        self._icon = QLabel()
        title = QLabel("Branches")
        title.setObjectName("changesTitle")
        self.fold = panel_button("Collapse groups")
        self.fold.clicked.connect(self.fold_requested)
        self.add = panel_button("New branch")
        self.add.setCheckable(True)
        self.add.toggled.connect(self._set_editing)
        header.addWidget(self._icon)
        header.addSpacing(4)
        header.addWidget(title, 1)
        header.addWidget(self.fold)
        header.addWidget(self.add)
        layout.addLayout(header)

        self._form = QWidget()
        row = QHBoxLayout(self._form)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.editor = QLineEdit()
        self.editor.setAccessibleName("New branch name")
        self.editor.setFixedHeight(28)
        self._confirm = panel_button("Create branch")
        self._confirm.setEnabled(False)
        self._cancel = panel_button("Cancel")
        row.addWidget(self.editor, 1)
        row.addWidget(self._confirm)
        row.addWidget(self._cancel)
        layout.addWidget(self._form)
        self._form.hide()
        self.editor.textChanged.connect(self._name_changed)
        self.editor.returnPressed.connect(self._submit)
        self._confirm.clicked.connect(self._submit)
        self._cancel.clicked.connect(self._stop_editing)
        escape = QShortcut(QKeySequence("Esc"), self._form)
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        escape.activated.connect(self._stop_editing)

        self._folded = False
        self._branch: str | None = None
        self.set_context("", False)
        self._apply_theme(current_theme())
        watch_theme(self._apply_theme)

    def set_context(self, branch: str, enabled: bool) -> None:
        """Keep a draft during a busy refresh unless its starting branch changed."""
        if branch != self._branch:
            self._branch = branch
            self.add.setChecked(False)
            prompt = f"New branch from {branch or 'HEAD'}"
            self.add.setToolTip(prompt)
            self.add.setAccessibleName(prompt)
            self.editor.setPlaceholderText(prompt)
        self.add.setEnabled(enabled)
        self._form.setEnabled(enabled)

    def set_folded(self, folded: bool) -> None:
        self._folded = folded
        label = "Expand groups" if folded else "Collapse groups"
        self.fold.setToolTip(label)
        self.fold.setAccessibleName(label)
        glyph = "unfold_groups" if folded else "fold_groups"
        self.fold.setIcon(toolbar_icon(glyph, color=current_theme().text_dim))

    def _apply_theme(self, theme: Theme) -> None:
        self._icon.setPixmap(toolbar_icon("branch", color=theme.link).pixmap(18, 18))
        self.set_folded(self._folded)
        self.add.setIcon(toolbar_icon("plus", color=theme.link))
        self._confirm.setIcon(toolbar_icon("check", color=theme.link))
        self._cancel.setIcon(toolbar_icon("cancel", color=theme.text_dim))

    def _set_editing(self, editing: bool) -> None:
        self._form.setVisible(editing)
        if editing:
            self.editor.setFocus()
        else:
            self.editor.clear()

    def _stop_editing(self) -> None:
        self.add.setChecked(False)
        self.add.setFocus()

    def _name_changed(self, text: str) -> None:
        self._confirm.setEnabled(bool(text.strip()))

    def _submit(self) -> None:
        name = self.editor.text().strip()
        if name and self.editor.isEnabled() and self.add.isChecked():
            self._stop_editing()
            self.create_requested.emit(name)
