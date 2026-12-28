"""Two synchronized projections of one immutable diff alignment."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLabel, QSplitter, QVBoxLayout, QWidget

from src.core.diff_alignment import DiffAlignment


class SplitDiffWidget(QSplitter):
    line_action_requested = Signal(object)

    def __init__(self, parent=None):
        from src.ui.widgets.diff_view_widget import _DiffEditor

        super().__init__(Qt.Orientation.Horizontal, parent)
        self.left = _DiffEditor()
        self.right = _DiffEditor()
        self.setChildrenCollapsible(False)
        self._syncing = False
        for label, editor, peer in (
            ("Before", self.left, self.right), ("After", self.right, self.left),
        ):
            pane = QWidget()
            layout = QVBoxLayout(pane)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            heading = QLabel(label)
            heading.setObjectName("diffColumnHeader")
            heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(heading)
            layout.addWidget(editor, 1)
            editor.setAccessibleName(label)
            # Keep both viewports the same height when only one side has long lines.
            editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            editor.line_action_requested.connect(self.line_action_requested)
            editor.verticalScrollBar().valueChanged.connect(
                lambda value, target=peer: self._sync(target.verticalScrollBar(), value),
            )
            editor.horizontalScrollBar().valueChanged.connect(
                lambda value, target=peer: self._sync(target.horizontalScrollBar(), value),
            )
            self.addWidget(pane)

    def _sync(self, target, value: int) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            target.setValue(value)
        finally:
            self._syncing = False

    def set_alignment(self, alignment: DiffAlignment) -> None:
        self.left.set_cells(tuple(row.left for row in alignment.rows))
        self.right.set_cells(tuple(row.right for row in alignment.rows))

    def set_line_action_mode(self, mode) -> None:
        self.left.set_line_action_mode(mode)
        self.right.set_line_action_mode(mode)
