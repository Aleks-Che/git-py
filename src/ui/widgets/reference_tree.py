"""Rendering and pointer feedback for the local repository references tree."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import (
    QAbstractAnimation,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QRect,
    QSize,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QToolTip, QTreeWidget

from src.core.models import BranchInfo
from src.ui.icons import toolbar_icon
from src.ui.widgets.branch_drag import LOCAL_BRANCH, REMOTE_BRANCH
from src.ui.widgets.button_motion import make_animation, transition
from src.utils.theme import Theme, current_theme
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel

_ROLE_NAME = Qt.ItemDataRole.UserRole
_ROLE_KIND = Qt.ItemDataRole.UserRole + 1
_ROLE_IS_GROUP = Qt.ItemDataRole.UserRole + 2
_ROLE_FOLDER = Qt.ItemDataRole.UserRole + 3
_ROLE_COUNT = Qt.ItemDataRole.UserRole + 4
_ROLE_BRANCH = Qt.ItemDataRole.UserRole + 5

_GROUP_BRANCHES = "Branches"
_GROUP_LOCAL = "Local"
_GROUP_REMOTE = "Remote"
_GROUP_TAGS = "Tags"
_GROUP_STASH = "Stash"
_GROUP_WORKTREES = "Worktrees"
_GROUP_SUBMODULES = "Submodules"

_GROUP_GLYPHS = {
    _GROUP_LOCAL: ("branch", "link"),
    _GROUP_REMOTE: ("cloud", "link"),
    _GROUP_TAGS: ("tag", "path_added"),
    _GROUP_STASH: ("archive", "warning"),
    _GROUP_WORKTREES: ("folder", "text_dim"),
    _GROUP_SUBMODULES: ("layers", "stash_text"),
}


def _icon(painter: QPainter, rect: QRect, x: int, glyph: str, color: str, size=16) -> None:
    y = rect.top() + (rect.height() - size) // 2
    toolbar_icon(glyph, color=color).paint(painter, QRect(x, y, size, size))


def _label(painter: QPainter, rect: QRect, text: str, color: str) -> int:
    if rect.width() <= 0:
        return rect.left()
    metrics = painter.fontMetrics()
    mode = Qt.TextElideMode.ElideMiddle if "/" in text else Qt.TextElideMode.ElideRight
    text = metrics.elidedText(text, mode, rect.width())
    painter.setPen(QColor(color))
    painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
    return rect.left() + metrics.horizontalAdvance(text)


def _badge(painter: QPainter, row: QRect, x: int, text: str, color: str, fill: str) -> None:
    width = max(19, painter.fontMetrics().horizontalAdvance(text) + 10)
    rect = QRect(x, row.center().y() - 8, width, 18)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(fill))
    painter.drawRoundedRect(rect, 4, 4)
    painter.setPen(QColor(color))
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)


class ReferenceDelegate(QStyledItemDelegate):
    """Use one set of animations regardless of the number of refs in the repository."""

    def __init__(self, tree: QTreeWidget, vm: BranchPanelViewModel) -> None:
        super().__init__(tree)
        self._tree = tree
        self._vm = vm
        self._row = QPersistentModelIndex()
        self._pressed = QPersistentModelIndex()
        self._hover = make_animation(self, 150, self._redraw)
        self._highlight = make_animation(self, 150, self._redraw)
        self._press = make_animation(self, 75, self._redraw)
        self._press.finished.connect(self._release)
        tree.viewport().installEventFilter(self)
        tree.verticalScrollBar().valueChanged.connect(self.reset_feedback)
        vm.favorites_changed.connect(tree.viewport().update)

    def _redraw(self) -> None:
        if self._row.isValid():
            self._tree.update(QModelIndex(self._row))

    def reset_feedback(self) -> None:
        for animation in (self._hover, self._highlight, self._press):
            animation.stop()
            animation.setCurrentTime(0)
        self._row = self._pressed = QPersistentModelIndex()
        self._tree.viewport().unsetCursor()

    def _release(self) -> None:
        if not self._pressed.isValid() and self._press.state() == QAbstractAnimation.State.Stopped:
            transition(self._tree, self._press, False)

    @staticmethod
    def star_rect(row: QRect) -> QRect:
        return QRect(row.right() - 34, row.top() + (row.height() - 28) // 2, 28, 28)

    def _point_at(self, index: QModelIndex, star: bool) -> None:
        if index.isValid() and index != self._row:
            self.reset_feedback()
            self._row = QPersistentModelIndex(index)
        transition(self._tree, self._hover, index.isValid())
        transition(self._tree, self._highlight, star)
        if star:
            self._tree.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self._tree.viewport().unsetCursor()

    def eventFilter(self, viewport, event) -> bool:  # noqa: N802
        kind = event.type()
        if kind == QEvent.Type.Hide:
            self.reset_feedback()
        elif kind == QEvent.Type.Leave:
            self._point_at(QModelIndex(), False)
        elif kind in (
            QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
            QEvent.Type.MouseButtonRelease, QEvent.Type.ToolTip,
        ):
            pos = event.pos() if kind == QEvent.Type.ToolTip else event.position().toPoint()
            index = self._tree.indexAt(pos)
            target = self.star_rect(self._tree.visualRect(index))
            star = index.data(_ROLE_KIND) == LOCAL_BRANCH and target.contains(pos)
            if kind == QEvent.Type.ToolTip:
                if star:
                    name = index.data(_ROLE_NAME)
                    added = self._vm.is_favorite(name)
                    tip = "Remove from favorites" if added else "Add to favorites"
                    QToolTip.showText(
                        event.globalPos(), f"{tip} · {escape(name)}", viewport, target,
                    )
                    return True
            elif kind == QEvent.Type.MouseMove:
                if self._pressed.isValid():
                    transition(self._tree, self._highlight, star and index == self._pressed)
                    return True
                self._point_at(index, star)
            elif event.button() == Qt.MouseButton.LeftButton:
                if kind == QEvent.Type.MouseButtonRelease:
                    if self._pressed.isValid():
                        activate = star and index == self._pressed
                        self._pressed = QPersistentModelIndex()
                        self._release()
                        self._point_at(index, star)
                        if activate:
                            self._vm.toggle_favorite(index.data(_ROLE_NAME))
                        return True
                elif star:
                    self._point_at(index, True)
                    self._pressed = self._row
                    transition(self._tree, self._press, True)
                    return True
        return False

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        if index.data(_ROLE_IS_GROUP) and not index.data(_ROLE_FOLDER):
            # The Branches title and buttons live in the sticky tree header.
            return QSize(1, 0 if index.data() == _GROUP_BRANCHES else 35)
        return QSize(1, 32)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        theme = current_theme()
        row = option.rect
        branch = index.data(_ROLE_BRANCH)
        local = index.data(_ROLE_KIND) == LOCAL_BRANCH
        head = local and branch.name == self._vm.current_branch_name()
        selected = option.state & QStyle.StateFlag.State_Selected
        painter.save()
        painter.setClipRect(row, Qt.ClipOperation.IntersectClip)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        focus = option.state & QStyle.StateFlag.State_HasFocus
        if selected or (head and not self._tree.selectionModel().hasSelection()):
            painter.fillRect(row, QColor(theme.graph_selected))
            painter.fillRect(row.left(), row.top(), 3, row.height(), QColor(theme.accent_hover))
        else:
            painter.fillRect(row, QColor(theme.bg))
            if focus:
                painter.fillRect(row, QColor(theme.bg_hover))
        if self._row == index:
            painter.setOpacity(self._hover.currentValue() * (0.25 if selected or head else 1))
            painter.fillRect(row, QColor(theme.bg_hover))
            painter.setOpacity(1)
        font = QFont(option.font)
        font.setPixelSize(13)
        painter.setFont(font)
        if index.data(_ROLE_IS_GROUP):
            self._paint_group(painter, row, index, theme)
        elif branch:
            grouped = bool(index.parent().data(_ROLE_FOLDER))
            self._paint_branch(painter, row, branch, local, head, grouped, theme)
        else:
            kind = index.data(_ROLE_KIND)
            glyph = {"tag": "tag", "stash": "archive", "submodule": "layers"}.get(kind, "folder")
            if kind:
                _icon(painter, row, row.left() + 30, glyph, theme.text_dim)
            if index.data(Qt.ItemDataRole.FontRole):
                painter.setFont(index.data(Qt.ItemDataRole.FontRole))
            _label(painter, row.adjusted(54 if kind else 12, 0, -8, 0), index.data(), theme.text)
        painter.restore()

    @staticmethod
    def _indent(row: QRect, depth: int) -> int:
        indent = min(depth, 1) * 20 + max(0, depth - 1) * 12
        return min(indent, max(0, (row.width() - 140) // 2))

    def _paint_group(self, p: QPainter, row: QRect, index: QModelIndex, theme: Theme) -> None:
        title = index.data()
        folder = index.data(_ROLE_FOLDER)
        count = str(index.data(_ROLE_COUNT) or 0)
        if (not folder and title in (_GROUP_WORKTREES, _GROUP_SUBMODULES)
                and count == "0" and not self._tree.isExpanded(index)):
            # A collapsed catalog is lazy. Avoid promising that it is empty.
            count = "–"
        if folder:
            depth = folder.count("/") + 1
            server = folder.startswith(REMOTE_BRANCH + ":") and depth == 1
            glyph, color = ("cloud", theme.link) if server else ("folder", theme.text_dim)
            inset = self._indent(row, depth)
        else:
            if title == _GROUP_BRANCHES:
                return
            glyph, token = _GROUP_GLYPHS[title]
            color = getattr(theme, token)
            inset = 0
            title = "Remotes" if title == _GROUP_REMOTE else title
            p.fillRect(row.left(), row.top(), row.width(), 1, QColor(theme.border))
            font = p.font()
            font.setWeight(QFont.Weight.DemiBold)
            p.setFont(font)
        x = row.left() + inset
        chevron = "expand" if self._tree.isExpanded(index) else "collapsed"
        _icon(p, row, x + 10, chevron, theme.text_dim, 15)
        _icon(p, row, x + 30, glyph, color)
        end = _label(p, row.adjusted(inset + 54, 0, -32 - 7 * len(count), 0), title, theme.text)
        font = p.font()
        font.setPixelSize(11)
        font.setWeight(QFont.Weight.Normal)
        p.setFont(font)
        if folder:
            _label(p, row.adjusted(end - row.left() + 12, 0, 0, 0), count, theme.text_dim)
        else:
            _badge(p, row, end + 8, count, theme.text, theme.bg_elevated)

    def _paint_branch(
        self, p: QPainter, row: QRect, branch: BranchInfo, local: bool, head: bool,
        grouped: bool, theme: Theme,
    ) -> None:
        inset = self._indent(row, branch.name.count("/")) if grouped else 0
        compact = row.width() < 240
        start = 16 if compact else 30
        if inset:
            guide = row.left() + inset + start - 13
            p.fillRect(guide, row.top(), 1, row.height(), QColor(theme.border))
        _icon(p, row, row.left() + inset + start, "check" if head else "branch",
              theme.path_added if head else theme.link)
        label = row.adjusted(inset + start + 24, 0, -8, 0)
        if local:
            button = self.star_rect(row)
            self._paint_star(p, button, branch.name, theme)
            label.setRight(self._paint_tracking(p, row, button.left(), branch, theme) - 4)
        badge = head and label.width() >= 70
        if badge:
            label.adjust(0, 0, -42, 0)
        name = branch.name.rsplit("/", 1)[-1] if grouped else branch.name
        end = _label(p, label, name, theme.text)
        if badge:
            font = p.font()
            font.setPixelSize(9)
            font.setWeight(QFont.Weight.DemiBold)
            p.setFont(font)
            _badge(p, row, end + 7, "HEAD", theme.path_added, theme.bg_added)

    @staticmethod
    def _paint_tracking(p: QPainter, row: QRect, x: int, branch: BranchInfo, theme: Theme) -> int:
        if not branch.upstream and not (branch.ahead or branch.behind):
            _icon(p, row, x - 27, "cloud_off", theme.text_dim, 15)
            return x - 27
        p.save()
        font = QFont("Consolas")
        font.setPixelSize(12)
        p.setFont(font)
        width = 34 if row.width() >= 240 else 28
        left = x
        for n, arrow, color in (
            (branch.behind, "arrow_down", theme.link),
            (branch.ahead, "arrow_up", theme.path_added),
        ):
            x -= width
            if n:
                left = x
                _icon(p, row, x, arrow, color, 12)
                text = str(n) if n < 100 else ("99+" if width >= 33 else "9+")
                _label(p, QRect(x + 11, row.top(), width - 10, row.height()), text, color)
        p.restore()
        return left

    def _paint_star(self, p: QPainter, rect: QRect, name: str, theme: Theme) -> None:
        favorite = self._vm.is_favorite(name)
        active = self._row.isValid() and self._row.data(_ROLE_NAME) == name
        hover = self._highlight.currentValue() if active else 0
        press = self._press.currentValue() if active else 0
        if hover or press:
            p.save()
            p.setOpacity(max(hover, press))
            p.setBrush(QColor(theme.bg_elevated))
            p.setPen(QColor(theme.border))
            pad = round(3 - 2 * hover + press)
            p.drawRoundedRect(rect.adjusted(pad, pad, -pad, -pad), 6, 6)
            p.restore()
        size = 14 - 2 * round(press)
        glyph = "star_filled" if favorite else "star"
        color = theme.warning if favorite or hover else theme.text_dim
        _icon(p, rect, rect.left() + (28 - size) // 2, glyph, color, size)
