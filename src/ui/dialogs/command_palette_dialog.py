"""Keyboard access to existing window actions, with their live shortcuts."""
from __future__ import annotations

import re

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QDialog,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)


class CommandPaletteDialog(QDialog):
    """Choose a command. Its owner triggers it after the dialog closes."""

    def __init__(self, commands: list[tuple[QAction, str]], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Command palette")
        self.resize(540, 414)
        layout = QVBoxLayout(self)
        self._query = QLineEdit()
        self._query.setPlaceholderText("Find a command…")
        self._query.setClearButtonEnabled(True)
        self._query.installEventFilter(self)
        layout.addWidget(self._query)
        self._list = QTreeWidget()
        self._list.setObjectName("commandList")
        self._list.setColumnCount(2)
        self._list.setHeaderHidden(True)
        self._list.setRootIsDecorated(False)
        self._list.header().setStretchLastSection(False)
        self._list.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._list.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(self._list)
        self._hint = QLabel()
        layout.addWidget(self._hint)
        self._actions = []
        self.chosen: QAction | None = None
        for action, reason in commands:
            title = re.sub(r"&(.)", r"\1", action.text())  # Remove mnemonics, preserve &&.
            shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            item = QTreeWidgetItem([title, shortcut if action.isEnabled() else reason])
            item.setSizeHint(0, QSize(0, self._list.fontMetrics().height() + 10))
            self._list.addTopLevelItem(item)
            item.setDisabled(not action.isEnabled())
            item.setToolTip(0, title if action.isEnabled() else reason)
            # A change in the destination of a remote action invalidates this choice.
            self._actions.append((action, action.text(), action.data()))
        self._list.itemActivated.connect(self._choose)
        self._query.textChanged.connect(self._filter)
        self._query.returnPressed.connect(self._choose)
        self._filter("")

    def _filter(self, text: str) -> None:
        terms = text.casefold().split()
        first = None
        found = False
        for row in range(self._list.topLevelItemCount()):
            item = self._list.topLevelItem(row)
            matches = all(term in item.text(0).casefold() for term in terms)
            item.setHidden(not matches)
            if matches:
                found = True
                if first is None and not item.isDisabled():
                    first = item
        self._list.setCurrentItem(first)
        self._hint.setText("↑ ↓  Select     Enter  Run     Esc  Close" if found else "No commands")

    def eventFilter(self, source, event):  # noqa: N802 - Qt override
        if source is self._query and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                self._list.keyPressEvent(event)
                return True
        return super().eventFilter(source, event)

    def _choose(self) -> None:
        item = self._list.currentItem()
        if item is None or item.isHidden() or item.isDisabled():
            return
        action, title, data = self._actions[self._list.indexOfTopLevelItem(item)]
        if not action.isEnabled() or action.text() != title or action.data() != data:
            self._hint.setText("Command changed. Reopen the palette to review it.")
            return
        self.chosen = action
        self.accept()
