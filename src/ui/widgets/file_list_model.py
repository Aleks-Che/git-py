"""Model and delegate for working tree and commit file lists.

Replaces ``QListWidget`` + per-row ``QWidget`` with a pure data model
and QPainter-based delegate so the view only pays for visible rows.
"""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import (
    QAbstractAnimation,
    QAbstractListModel,
    QModelIndex,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QListView, QStyle, QStyledItemDelegate, QStyleOptionViewItem

from src.core.models import FileChange, FileStatus
from src.ui.widgets.button_motion import make_animation, transition
from src.utils.theme import DARK_THEME, current_theme

# ---------------------------------------------------------------------------
# Custom model roles
# ---------------------------------------------------------------------------

FileChangeRole = Qt.ItemDataRole.UserRole + 1
FileStatusRole = Qt.ItemDataRole.UserRole + 2
FileLineStatsRole = Qt.ItemDataRole.UserRole + 3


def line_column_digits(counts: Iterable[tuple[int, int] | None]) -> tuple[int, int]:
    """Reserve matching sign and unit positions for every visible file group."""
    added = removed = 0
    for pair in counts:
        if pair is not None:
            added = max(added, pair[0])
            removed = max(removed, pair[1])
    return max(2, len(str(added))), max(2, len(str(removed)))


# ---------------------------------------------------------------------------
# Status badge + path-text colours — single source of truth shared with
# :class:`CommitDetailPanel` so the WIP panel and the commit-detail
# view use identical visual language.
# ---------------------------------------------------------------------------

STATUS_BADGE: dict[FileStatus, tuple[str, str]] = {
    FileStatus.NEW: ("A", "#3FB950"),
    FileStatus.MODIFIED: ("M", "#F5B947"),
    FileStatus.DELETED: ("D", "#E8685A"),
    FileStatus.RENAMED: ("R", "#5B8FF9"),
    FileStatus.COPIED: ("C", "#A371F7"),
    FileStatus.UNTRACKED: ("U", "#3FB950"),
    FileStatus.TYPE_CHANGED: ("T", "#F0883E"),
    FileStatus.CONFLICTED: ("!", "#FF6B6B"),
    FileStatus.IGNORED: ("I", "#8B8B8B"),
}

# Per-status tooltip text shown when the user hovers a row in a file
# list. Shared with :class:`CommitDetailPanel` so the vocabulary stays
# consistent between the WIP panel and the commit-detail view. Empty
# strings mean "no tooltip" — callers fall back to the row's plain text.
STATUS_TOOLTIP: dict[FileStatus, str] = {
    FileStatus.NEW: "Added (new file)",
    FileStatus.MODIFIED: "Modified",
    FileStatus.DELETED: "Deleted",
    FileStatus.RENAMED: "Renamed",
    FileStatus.COPIED: "Copied",
    FileStatus.UNTRACKED: "Untracked",
    FileStatus.TYPE_CHANGED: "Type changed",
    FileStatus.CONFLICTED: "Conflicted",
    FileStatus.IGNORED: "Ignored",
}

# File path text colour by status. Green = file is being added to the
# next commit (NEW = freshly staged, UNTRACKED = will be added on
# ``git add``); red = file is being deleted; everything else keeps
# the neutral default. Brighter than the badge palette so the path
# stays readable on the row's dark backgrounds.
PATH_TEXT_COLOR: dict[FileStatus, str] = {
    FileStatus.NEW: DARK_THEME.path_added,
    FileStatus.UNTRACKED: DARK_THEME.path_added,
    FileStatus.DELETED: DARK_THEME.path_removed,
}
DEFAULT_PATH_TEXT_COLOR = DARK_THEME.text

# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


class FileListModel(QAbstractListModel):
    """Thin list model holding :class:`FileChange` items.

    The model is intentionally lightweight — no QObject per row, no
    widget allocation.  ``set_changes()`` resets the entire list via
    ``beginResetModel`` / ``endResetModel`` so the view reacts once.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._changes: list[FileChange] = []
        self._stats: dict[str, tuple[int, int] | None] = {}

    # -- QAbstractListModel interface -------------------------------------

    def rowCount(self, parent: QModelIndex | None = None) -> int:  # noqa: N802
        if parent is not None and parent.isValid():
            return 0
        return len(self._changes)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.row() >= len(self._changes):
            return None
        change = self._changes[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return change.path
        if role == FileChangeRole:
            return change
        if role == FileStatusRole:
            return change.status
        if role == FileLineStatsRole:
            return self._stats.get(change.path)
        if role == Qt.ItemDataRole.ToolTipRole:
            return STATUS_TOOLTIP.get(change.status, "")
        return None

    # -- Public helpers ---------------------------------------------------

    def set_changes(self, changes: list[FileChange]) -> None:
        self.beginResetModel()
        self._changes = list(changes)
        self.endResetModel()

    def change_at(self, row: int) -> FileChange | None:
        if 0 <= row < len(self._changes):
            return self._changes[row]
        return None

    def set_line_stats(self, by_path: dict[str, tuple[int, int] | None]) -> None:
        """A new snapshot must not reset selection, scrolling or the open diff."""
        self._stats = by_path
        if self._changes:
            self.dataChanged.emit(
                self.index(0), self.index(len(self._changes) - 1), [FileLineStatsRole],
            )

    def count(self) -> int:
        return len(self._changes)


# ---------------------------------------------------------------------------
# Delegate
# ---------------------------------------------------------------------------


class FileListDelegate(QStyledItemDelegate):
    """Paint badge, filename, optional line counts and action without per-row widgets."""

    ROW_HEIGHT = 32
    BADGE_SIZE = 18
    BUTTON_SIZE = 28
    MARGIN = 10

    def __init__(self, staged: bool | None, parent=None) -> None:
        super().__init__(parent)
        # A committed revision has neither a stage nor an unstage action.
        self._staged = staged
        self._button_row: int | None = None
        self._hovered_index = QModelIndex()
        self._column_widths: tuple[int, int] | None = None
        self._numbers = QFont("Consolas")
        self._numbers.setStyleHint(QFont.StyleHint.Monospace)
        self._numbers.setPixelSize(12)
        self.staging_enabled = staged is not None
        self.pressed_row: int | None = None
        self._view = parent if isinstance(parent, QListView) else None
        if self._view is not None and staged is not None:
            # One pair for the whole list. A hover only invalidates the action rect.
            self._hover = make_animation(self, 150, self._update_button)
            self._press = make_animation(self, 75, self._update_button)
            self._press.finished.connect(self._release)

    def set_column_digits(self, digits: tuple[int, int]) -> None:
        fm = QFontMetrics(self._numbers)
        self._column_widths = (
            fm.horizontalAdvance("+" + "0" * digits[0]) + 1,
            fm.horizontalAdvance("−" + "0" * digits[1]) + 1,
        )

    def button_rect(self, rect: QRect) -> QRect:
        right = rect.right() - self.MARGIN
        if self._view is not None:
            # Both WIP lists reserve the same gutter, even if only one scrolls.
            gutter = max(self.MARGIN, self._view.verticalScrollBar().sizeHint().width())
            right = min(rect.right(), self._view.width() - 1 - gutter)
        size = self.BUTTON_SIZE if self._staged is not None else 0
        return QRect(right - size, rect.top() + (self.ROW_HEIGHT - size) // 2, size, size)

    def _update_button(self) -> None:
        if self._button_row is not None:
            index = self._view.model().index(self._button_row, 0)
            if index.isValid():
                self._view.viewport().update(self.button_rect(self._view.visualRect(index)))

    def set_hovered_index(self, index: QModelIndex) -> None:
        """The SSH tree forwards its hover state while painting each item."""
        self._hovered_index = index

    def set_button_row(self, row: int | None) -> None:
        if self._staged is None:
            return
        if self._view is None:
            self._button_row = row if self._hovered_index.isValid() else None
            return
        if row is not None and row != self._button_row:
            self.reset_feedback()
            self._button_row = row
        transition(self._view, self._hover, row is not None)

    def set_pressed_row(self, row: int | None) -> None:
        if self._staged is None:
            return
        if row is not None:
            self.set_button_row(row)
            self.pressed_row = row
            transition(self._view, self._press, True)
        else:
            self.pressed_row = None
            self._release()

    def _release(self) -> None:
        if self.pressed_row is None and self._press.state() == QAbstractAnimation.State.Stopped:
            transition(self._view, self._press, False)

    def reset_feedback(self) -> None:
        if self._staged is None:
            return
        for animation in (self._hover, self._press):
            animation.stop()
            animation.setCurrentTime(0)
        self._button_row = self.pressed_row = None

    @staticmethod
    def path_text_color(status: FileStatus) -> str:
        """Return the file-path text colour for the given *status*.

        ``NEW`` and ``UNTRACKED`` files paint green (file is being
        added to the next commit); ``DELETED`` paints red; every
        other status falls back to the neutral default.
        """
        theme = current_theme()
        if status in (FileStatus.NEW, FileStatus.UNTRACKED):
            return theme.path_added
        return theme.path_removed if status == FileStatus.DELETED else theme.text

    # -- QStyledItemDelegate interface ------------------------------------

    def sizeHint(  # noqa: N802
        self, option: QStyleOptionViewItem, index: QModelIndex,
    ) -> QSize:
        # In list mode Qt stretches a narrow item to the current viewport width.
        # Caching an old viewport width would introduce horizontal scrolling.
        return QSize(1, self.ROW_HEIGHT)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex,
    ) -> None:
        change = index.data(FileChangeRole)
        if not change:
            return

        painter.save()
        rect = option.rect
        theme = current_theme()
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect, QColor(theme.graph_selected))
            painter.fillRect(rect.left(), rect.top(), 3, rect.height(), QColor(theme.accent_hover))
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(rect, QColor(theme.bg_hover))
        else:
            painter.fillRect(rect, QColor(theme.bg))

        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        compact = self._view is not None and self._view.width() < 260
        margin = 5 if compact else self.MARGIN
        badge = QRect(
            rect.left() + margin + 5, rect.top() + (rect.height() - self.BADGE_SIZE) // 2,
            self.BADGE_SIZE, self.BADGE_SIZE,
        )
        self._draw_badge(painter, badge, change.status)
        button = self.button_rect(rect)
        path_rect = QRect(rect)
        path_rect.setLeft(badge.right() + margin)
        path_rect.setRight(button.left() - margin)
        if self._column_widths is not None:
            self._draw_counts(painter, path_rect, index.data(FileLineStatsRole))
        self._draw_path(painter, path_rect, change)
        if self._staged is not None:
            self._draw_button(painter, button, index.row())
        painter.restore()

    def _draw_badge(self, painter: QPainter, rect: QRect, status: FileStatus) -> None:
        theme = current_theme()
        letter, color = STATUS_BADGE.get(status, ("?", theme.text_dim))
        if status in (FileStatus.NEW, FileStatus.UNTRACKED, FileStatus.DELETED):
            color = self.path_text_color(status)
        elif status == FileStatus.MODIFIED:
            color = theme.warning
        elif theme.name == "light":
            color = QColor(color).darker(165)
        tint = QColor(color)
        tint.setAlpha(30)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(tint)
        painter.drawRoundedRect(rect, 4, 4)
        painter.setPen(QColor(color))
        painter.setFont(self._numbers)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, letter)

    def _draw_counts(
        self, painter: QPainter, remaining: QRect, counts: tuple[int, int] | None,
    ) -> None:
        """Reserve both columns from the right, with fixed signs and aligned units."""
        theme = current_theme()
        painter.setFont(self._numbers)
        fm = painter.fontMetrics()
        gap = 10 if remaining.width() >= 240 else 6
        for n, sign, color in ((1, "−", theme.path_removed), (0, "+", theme.path_added)):
            cell = QRect(remaining)
            cell.setLeft(cell.right() - self._column_widths[n] + 1)
            remaining.setRight(cell.left() - gap)
            if counts is None:
                painter.setPen(QColor(theme.text_dim))
                painter.drawText(cell, Qt.AlignmentFlag.AlignCenter, "—")
            else:
                painter.setPen(QColor(color))
                painter.drawText(cell, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                                 sign)
                cell.setLeft(cell.left() + fm.horizontalAdvance(sign))
                painter.drawText(cell, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                 str(counts[n]))

    def _draw_path(self, painter: QPainter, rect: QRect, change: FileChange) -> None:
        if rect.isEmpty():
            return
        folder, _, name = change.path.rpartition("/")
        font = QFont("Segoe UI")
        font.setPixelSize(13)
        painter.setFont(font)
        painter.setPen(QColor(self.path_text_color(change.status)))
        fm = painter.fontMetrics()
        align = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
        short = fm.elidedText(name, Qt.TextElideMode.ElideMiddle, rect.width())
        painter.drawText(rect, align, short)
        if folder and rect.width() >= 200:
            rect.setLeft(rect.left() + fm.horizontalAdvance(name) + self.MARGIN)
            if rect.width() >= 35:
                font.setPixelSize(12)
                painter.setFont(font)
                painter.setPen(QColor(current_theme().text_dim))
                short = painter.fontMetrics().elidedText(
                    folder, Qt.TextElideMode.ElideLeft, rect.width(),
                )
                painter.drawText(rect, align, short)

    def _draw_button(self, painter: QPainter, rect: QRect, row: int) -> None:
        theme = current_theme()
        text = theme.text if self.staging_enabled else theme.text_disabled
        press = 0.0
        if self.staging_enabled and self._button_row == row:
            hover = self._hover.currentValue() if self._view is not None else 1.0
            press = self._press.currentValue() if self._view is not None else 0.0
            opacity = 1 - (1 - hover) * (1 - press)
            inset = 0.5 + 2 * (1 - opacity) + 1.5 * press
            fill = QColor(theme.accent)
            fill.setAlphaF(opacity)
            painter.setBrush(fill)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(rect).adjusted(inset, inset, -inset, -inset), 5, 5)
            if opacity >= 0.5:
                text = theme.text_on_accent

        center = QRectF(rect).center()
        painter.translate(center.x(), center.y() + press)
        pen = QPen(QColor(text), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        radius = 4.5 * (1 - 0.05 * press)
        painter.drawLine(QPointF(-radius, 0), QPointF(radius, 0))
        if not self._staged:
            painter.drawLine(QPointF(0, -radius), QPointF(0, radius))
