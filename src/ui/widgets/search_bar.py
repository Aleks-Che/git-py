"""Debounced commit search with inline status and result navigation."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QToolButton

from src.ui.icons import toolbar_icon


class SearchBar(QLineEdit):
    """Debounced commit search input field."""

    search_requested = Signal(str)
    """Emitted after a 300 ms pause; carries the current search text."""
    match_requested = Signal(int)
    """Move one match forward (1) or backward (-1)."""
    filters_requested = Signal()
    more_requested = Signal()
    clear_requested = Signal()

    def __init__(self, parent=None, *, filters: bool = True) -> None:
        super().__init__(parent)
        self._filter_description = ""
        self.setToolTip("Search by SHA, message, author or email. Enter / Shift+Enter to navigate.")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.setSpacing(2)
        layout.addStretch()
        self._counter = QLabel(self)
        layout.addWidget(self._counter)
        self._previous = self._button("↑", "Previous (Shift+Enter)")
        self._next = self._button("↓", "Next (Enter)")
        self._more = self._button("More", "Search older commits")
        self._filters = self._button("Filters", "Search filters and presets")
        self._filters.setVisible(filters)
        self._filters.setIconSize(QSize(14, 14))
        self._filters.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._clear = self._button("×", "Clear (Esc)")
        self._previous.clicked.connect(lambda: self.match_requested.emit(-1))
        self._next.clicked.connect(lambda: self.match_requested.emit(1))
        self._more.clicked.connect(self.more_requested)
        self._filters.clicked.connect(self.filters_requested)
        self._clear.clicked.connect(self._clear_all)
        self.show_status()

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(300)
        self._debounce.timeout.connect(self._emit_search)

        self.textChanged.connect(self._on_text_changed)

    def _on_text_changed(self, text: str) -> None:
        self.show_status()
        self._debounce.stop()
        if text.strip() or self._filter_description:
            self._debounce.start()

    def _emit_search(self) -> None:
        self.search_requested.emit(self.text().strip())

    def _button(self, symbol: str, label: str) -> QToolButton:
        button = QToolButton(self)
        # Text follows the theme foreground, including on dark toolbars where
        # native Windows arrow icons may otherwise be nearly black.
        button.setText(symbol)
        button.setAutoRaise(True)
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.layout().addWidget(button)
        return button

    def _clear_all(self) -> None:
        self.clear()
        self.clear_requested.emit()

    def set_filters(self, description: str = "") -> None:
        self._filter_description = description
        self._filters.setToolTip(
            f"Search filters and presets\n{description}" if description
            else "Search filters and presets",
        )
        self.show_status()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_margins()

    def _update_placeholder(self) -> None:
        hint = "Search commits (SHA, message, author)…"
        # Leave room for the leading search icon and the inline controls.
        available = self.width() - self.textMargins().right() - 38
        if self.fontMetrics().horizontalAdvance(hint) > available:
            hint = "Search commits…"
        self.setPlaceholderText(self._filter_description or hint)

    def refresh_icon(self) -> None:
        self._filters.setIcon(toolbar_icon("filters"))
        self._update_margins()

    def _update_margins(self) -> None:
        # Native tool button padding varies by platform. At compact widths
        # reserve room for the query even with all five actions visible.
        actions = (self._previous, self._next, self._more, self._filters, self._clear)
        visible = [button for button in actions if not button.isHidden()]
        natural = sum(button.sizeHint().width() for button in visible)
        if not self._counter.isHidden():
            natural += self._counter.sizeHint().width()
        natural += len(visible) * self.layout().spacing() + 10
        compact = self.width() - natural < 64
        for button in visible:
            width = button.sizeHint().width()
            if compact and button.toolButtonStyle() != Qt.ToolButtonStyle.ToolButtonTextBesideIcon:
                text = button.fontMetrics().horizontalAdvance(button.text())
                width = min(width, max(22, text + 12))
            button.setMaximumWidth(width)
        self.layout().invalidate()
        self.setTextMargins(0, 0, self.layout().sizeHint().width() + 6, 0)
        self._update_placeholder()

    def show_status(self, text: str = "", *, matches: bool = False, more: bool = False) -> None:
        label = "≡" if matches and more else "Filters"
        self._filters.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextOnly if matches and more
            else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self._filters.setText(label + (" •" if self._filter_description else ""))
        self._counter.setText(text)
        self._counter.setVisible(bool(text))
        self._previous.setVisible(matches)
        self._next.setVisible(matches)
        self._more.setVisible(more)
        self._clear.setVisible(bool(self.text() or self._filter_description))
        self._update_margins()

    def show_position(
        self, current: int, total: int, *, scanned: int = 0, more: bool = False, limit: int = 0,
    ) -> None:
        self._counter.setToolTip(f"{total:,} matches in {scanned:,} commits scanned")
        self._more.setToolTip(f"Scanned {scanned:,} commits. Search the next {limit:,}.")
        if more:
            text = f"{current}/{total}+" if current else f"{total}+ found"
            if not total:
                text = f"0 in {scanned:,}"
            self.show_status(text, matches=total > 0, more=True)
            return
        text = f"{current} of {total}" if current else f"{total} found"
        self.show_status(text if total else "No matches", matches=total > 0)

    def cancel_pending(self) -> None:
        self._debounce.stop()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self._clear_all()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not self._next.isHidden():
                backwards = event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                self.match_requested.emit(-1 if backwards else 1)
            elif not self._more.isHidden():
                self.more_requested.emit()
            elif self.text().strip() or self._filter_description:
                self.cancel_pending()
                self._emit_search()
        else:
            super().keyPressEvent(event)

    def set_search_text(self, text: str) -> None:
        """Set the search text without emitting."""
        self.cancel_pending()
        self.blockSignals(True)
        try:
            self.setText(text)
            self.show_status()
        finally:
            self.blockSignals(False)
