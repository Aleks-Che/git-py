"""Selection details and paging controls shared by the local and SSH history tables."""
from __future__ import annotations

from datetime import date, datetime
from html import escape

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QLabel, QMenu, QWidget

from src.ui.icons import toolbar_icon
from src.ui.widgets.commit_controls import panel_button
from src.utils.theme import Theme


def history_date(timestamp: int | None, today: date, *, detailed: bool = False) -> str:
    """Format local author time. Bad timestamps must not break a paint event."""
    if not timestamp:
        return ""
    try:
        dt = datetime.fromtimestamp(timestamp)
    except (ValueError, TypeError, OSError, OverflowError):
        return ""
    days = (today - dt.date()).days
    if days == 0:
        return dt.strftime("Today %H:%M" if detailed else "%H:%M")
    if days == 1:
        return dt.strftime("Yesterday %H:%M" if detailed else "Yesterday")
    if detailed:
        return dt.strftime("%b %d, %Y %H:%M")
    return dt.strftime("%b %d" if dt.year == today.year else "%d.%m.%y")


class GraphFooterWidget(QWidget):
    """Fixed controls outside the scrollable graph, with no widgets per history row."""

    jump_requested = Signal(str)
    page_requested = Signal(int)
    clear_trace_requested = Signal()

    def __init__(self, parent: QWidget, theme: Theme) -> None:
        super().__init__(parent)
        self._summary = ""
        self._metadata = ""
        self._short_sha = ""
        self._parents: list[str] = []
        self._base = False
        self._glyph = "commit"
        self._detail_height = 0
        self._head_sha = ""
        self._range = ""
        self._trace = ""
        self.load_more = QLabel(self)
        self.load_more.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.load_more.hide()
        self.head = panel_button("Jump to HEAD", text="HEAD")
        self.head.clicked.connect(lambda: self.jump_requested.emit(self._head_sha))
        self.newer = panel_button("Newer commits")
        self.newer.clicked.connect(lambda: self.page_requested.emit(-1))
        self.older = panel_button("Older commits")
        self.older.clicked.connect(lambda: self.page_requested.emit(1))
        self.clear = panel_button("Clear branch highlight (Esc)", text="Clear")
        self.clear.clicked.connect(self.clear_trace_requested)
        self.parent_buttons = [
            panel_button("Jump to parent", text="Parent") for _ in range(2)
        ]
        for index, button in enumerate(self.parent_buttons):
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            button.clicked.connect(lambda checked=False, i=index: self._jump_parent(i))
        for button in (self.head, self.newer, self.older, self.clear, *self.parent_buttons):
            button.setParent(self)
            button.setIconSize(QSize(14, 14))
        self.apply_theme(theme, parent.font())

    def apply_theme(self, theme: Theme, font: QFont) -> None:
        self._theme = theme
        self._small = QFont(font)
        self._small.setPointSize(min(12, max(8, font.pointSize() - 1)))
        self._mono = QFont("Consolas", self._small.pointSize())
        self._fm = QFontMetrics(self._small)
        self._sha_width = QFontMetrics(self._mono).horizontalAdvance("0000000") + 16
        self._line_height = max(36, self._fm.height() + 14)
        self._summary_height = max(44, self._fm.height() * 2 + 10)
        self.load_more.setFont(self._small)
        self.load_more.setText(f'<a href="load-more" style="color: {theme.link};">Load more</a>')
        for button in self.parent_buttons:
            button.setFont(self._mono)
        for button, glyph in ((self.head, "commit"), (self.newer, "back"),
                              (self.older, "collapsed"), (self.clear, "cancel")):
            button.setFont(self._small)
            button.setIcon(toolbar_icon(glyph, color=theme.text_dim))
        self._layout()
        self.update()

    def fit(self, width: int, height: int, fixed_height: int, row_height: int) -> int:
        """Drop details first, then the pager if it would cover the last visible row."""
        available = height - fixed_height
        # Keep Load more reachable even in a short splitter with a single row.
        pager = self._line_height if available >= row_height + self._line_height else 0
        show_details = available >= 3 * row_height + pager + self._summary_height
        details = self._summary_height if show_details else 0
        self._detail_height = details
        self.setVisible(bool(pager))
        self.setGeometry(0, height - pager - details, width, pager + details)
        self._layout()
        return pager + details

    def set_selection(
        self, sha: str, subject: str, metadata: str, parents: list[str], *, kind: str = "commit",
    ) -> None:
        self._glyph = {"wip": "edit", "stash": "archive"}.get(kind, "commit")
        self._short_sha = "WIP" if kind == "wip" else sha[:7]
        self._summary = subject
        self._metadata = metadata
        self._parents = parents
        self._base = kind != "commit"
        detail = " · ".join(filter(None, (sha, subject, metadata)))
        self.setToolTip(f"<qt>{escape(detail)}</qt>")
        self.setAccessibleName(detail)
        self._layout()
        self.update()

    def set_navigation(
        self, caption: str, head_sha: str, *, newer: bool, older: bool,
    ) -> None:
        self._head_sha = head_sha
        self.head.setEnabled(bool(head_sha))
        self.newer.setEnabled(newer)
        self.older.setEnabled(older)
        if caption != self._range:
            self._range = caption
            self.update()

    def set_trace(self, branch: str) -> None:
        self._trace = branch
        self.clear.setToolTip(f"<qt>Clear highlight for {escape(branch)} (Esc)</qt>")
        self._layout()
        self.update()

    def _jump_parent(self, index: int) -> None:
        if index >= len(self._parents):
            return
        if index < self._overflow_index:
            self.jump_requested.emit(self._parents[index])
            return
        menu = QMenu(self)
        for sha in self._parents[index:]:
            menu.addAction(sha[:12], lambda checked=False, s=sha: self.jump_requested.emit(s))
        button = self.parent_buttons[index]
        menu.exec(button.mapToGlobal(button.rect().bottomLeft()))
        menu.deleteLater()

    def _layout(self) -> None:
        w = self.width()
        y = self._detail_height + (self._line_height - 28) // 2
        self.older.move(w - 34, y)
        self.newer.move(w - 64, y)
        head_w = self._fm.horizontalAdvance("HEAD") + 40
        compact = w < 470
        self.head.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonIconOnly if compact
            else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        x = w - 68 - (28 if compact else head_w)
        self.head.setGeometry(x, y, w - 68 - x, 28)
        self.clear.setVisible(bool(self._trace))
        if self._trace:
            width = max(28, min(x - 192, self._fm.horizontalAdvance(self._trace) + 40, 170))
            self.clear.setText(self._fm.elidedText(
                self._trace, Qt.TextElideMode.ElideMiddle, max(0, width - 36),
            ))
            self.clear.setToolButtonStyle(
                Qt.ToolButtonStyle.ToolButtonIconOnly if width < 60
                else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
            )
            x -= width + 4
            self.clear.setGeometry(x, y, width, 28)
        if not self.load_more.isHidden():
            link_w = self.load_more.sizeHint().width()
            x -= link_w + 6
            self.load_more.setGeometry(x, y, link_w, 28)
        self._range_width = max(0, x - 16)

        self._summary_right = w - 10
        self._parent_label = ""
        available = w - self._sha_width - 124
        parent_w = self._fm.horizontalAdvance("↑2") + 16 if compact else self._sha_width
        count = min(2, len(self._parents), max(1, available // (parent_w + 4)))
        if not self._detail_height or w < 220:
            count = 0
        self._overflow_index = count - 1 if count < len(self._parents) else count
        if count:
            self._summary_right -= count * (parent_w + 4)
            if not compact and available > count * (parent_w + 4) + 60:
                self._parent_label = ("Base" if self._base else
                                      "Parent" if len(self._parents) == 1 else "Parents")
        for i, button in enumerate(self.parent_buttons):
            button.setVisible(i < count)
            if i >= count:
                continue
            overflow = i == self._overflow_index
            title = f"↑{i + 1}" if compact else self._parents[i][:7]
            button.setText(f"+{len(self._parents) - i}" if overflow else title)
            tip = "Show parents" if overflow else f"Jump to {self._parents[i]}"
            button.setAccessibleName(tip)
            button.setToolTip(tip)
            button.setGeometry(
                self._summary_right + 4 + i * (parent_w + 4),
                (self._detail_height - 28) // 2, parent_w, 28,
            )

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self._theme.bg_panel))
        h = self._detail_height
        painter.setFont(self._small)
        painter.setPen(QColor(self._theme.border))
        painter.drawLine(0, 0, self.width(), 0)
        if h:
            painter.drawLine(0, h, self.width(), h)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            for button in self.parent_buttons:
                if button.isVisible():
                    painter.drawRoundedRect(button.geometry().adjusted(0, 2, -1, -3), 4, 4)
        center = Qt.AlignmentFlag.AlignVCenter
        painter.setPen(QColor(self._theme.text_dim))
        painter.drawText(
            QRect(12, h, self._range_width, self._line_height), center,
            self._fm.elidedText(self._range, Qt.TextElideMode.ElideRight, self._range_width),
        )
        if not h:
            return
        right = self._summary_right
        if self._parent_label:
            width = self._fm.horizontalAdvance(self._parent_label)
            right -= width + 8
            painter.drawText(QRect(right, 0, width, h), center, self._parent_label)
        x = 12
        if self._short_sha:
            icon = toolbar_icon(self._glyph, color=self._theme.link)
            icon.paint(painter, QRect(12, h // 2 - 8, 16, 16))
            painter.setFont(self._mono)
            painter.setPen(QColor(self._theme.link))
            painter.drawText(QRect(32, 0, self._sha_width, h), center, self._short_sha)
            x = 32 + self._sha_width
        painter.setFont(self._small)
        width = max(0, right - x - 8)
        text_h = h // 2 if self._metadata else h
        painter.setPen(QColor(self._theme.text))
        painter.drawText(
            QRect(x, 2, width, text_h), center,
            self._fm.elidedText(self._summary, Qt.TextElideMode.ElideRight, width),
        )
        painter.setPen(QColor(self._theme.text_dim))
        painter.drawText(
            QRect(x, text_h - 2, width, text_h), center,
            self._fm.elidedText(self._metadata, Qt.TextElideMode.ElideRight, width),
        )
