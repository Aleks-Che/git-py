"""Display SSH file groups using the local file badges and per-row actions."""
from __future__ import annotations

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtWidgets import QHeaderView, QStyle, QStyledItemDelegate, QTreeWidget

from src.ui.widgets.file_list_model import FileChangeRole, FileListDelegate


class _GroupedFilesDelegate(QStyledItemDelegate):
    def __init__(self, tree):
        super().__init__(tree)
        self._tree = tree
        self._files = {staged: FileListDelegate(staged, tree) for staged in (True, False)}

    def sizeHint(self, option, index):  # noqa: N802
        return QSize(1, max(FileListDelegate.ROW_HEIGHT, option.fontMetrics.height() + 6))

    def paint(self, painter, option, index):
        data = index.data(Qt.ItemDataRole.UserRole)
        if not data:
            super().paint(painter, option, index)
            return
        delegate = self._files[data[1]]
        delegate.staging_enabled = self._tree.staging_enabled
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        delegate.set_hovered_index(index if hover else QModelIndex())
        delegate.set_button_row(index.row() if self._tree.hovered == index else None)
        delegate.paint(painter, option, index)


class RemoteFilesWidget(QTreeWidget):
    """Only matching left press and release on a row action can change the index."""

    stage_requested = Signal(str, bool)

    def __init__(self):
        super().__init__()
        self.staging_enabled = False
        self.hovered = self._pressed = QPersistentModelIndex()
        self.setMouseTracking(True)
        self.setHeaderHidden(True)
        self.header().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.setUniformRowHeights(True)
        self.setIndentation(14)
        self.setItemDelegate(_GroupedFilesDelegate(self))

    def _button_at(self, pos):
        index = self.indexAt(pos)
        if self.staging_enabled and index.data(FileChangeRole):
            rect = self.visualRect(index)
            size = FileListDelegate.BUTTON_SIZE
            button = QRect(rect.right() - FileListDelegate.MARGIN - size,
                           rect.top() + (FileListDelegate.ROW_HEIGHT - size) // 2, size, size)
            if button.contains(pos):
                return QPersistentModelIndex(index)
        return QPersistentModelIndex()

    def mouseMoveEvent(self, event):  # noqa: N802
        hovered = self._button_at(event.pos())
        if self.hovered != hovered:
            self.hovered = hovered
            self.viewport().update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = self._button_at(event.pos())
            if self._pressed.isValid():
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._pressed.isValid():
            pressed, self._pressed = self._pressed, QPersistentModelIndex()
            if pressed == self._button_at(event.pos()):
                path, staged = pressed.data(Qt.ItemDataRole.UserRole)
                self.stage_requested.emit(path, not staged)
            return
        super().mouseReleaseEvent(event)
