"""Virtual table for committed line attribution."""
from datetime import datetime

from PySide6.QtCore import QAbstractTableModel, Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableView


class _BlameModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.result = None
        self._hunks = []

    def set_result(self, result):
        self.beginResetModel()
        self.result = result
        self._hunks = [h for h in result.hunks for _ in range(h.count)] if result else []
        self.endResetModel()

    def rowCount(self, parent=None):  # noqa: N802
        return 0 if (parent and parent.isValid()) or self.result is None else len(self.result.lines)

    def columnCount(self, parent=None):  # noqa: N802
        return 0 if parent and parent.isValid() else 5

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return ("Line", "Commit", "Author", "Date", "Content")[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self.result is None:
            return None
        row, col = index.row(), index.column()
        hunk = self._hunks[row]
        if role == Qt.ItemDataRole.DisplayRole:
            return (str(row + 1), hunk.sha[:8], hunk.author,
                    datetime.fromtimestamp(hunk.timestamp).strftime("%Y-%m-%d"),
                    self.result.lines[row])[col]
        if role == Qt.ItemDataRole.ToolTipRole:
            original = hunk.original_start + row + 1 - hunk.start
            return (f"{hunk.sha}\n{hunk.author} <{hunk.email}>\n"
                    f"{hunk.path}:{original}\nDouble-click or press Enter to show commit")
        return None


class BlameWidget(QTableView):
    line_activated = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._blame_model = _BlameModel(self)
        self.setModel(self._blame_model)
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setWordWrap(False)
        self.verticalHeader().hide()
        self.horizontalHeader().setStretchLastSection(True)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.activated.connect(lambda index: self.line_activated.emit(index.row() + 1))

    def set_result(self, result):
        self._blame_model.set_result(result)
        if result and result.lines:
            longest = max(result.lines, key=len)
            self.setColumnWidth(4, self.fontMetrics().horizontalAdvance(longest) + 24)

    def activate_selected_line(self):
        if self.currentIndex().isValid():
            self.line_activated.emit(self.currentIndex().row() + 1)
