"""Repository tab bar widget — tabs for each open repository + a ``+`` button.

The native tab bar owns selection, scrolling and drag order. Its left
button displays the repository and current branch, its right button
closes the active or hovered tab.

Right-click on a local tab opens a context menu with five actions:

* **Show repo folder** — open the repo root in the OS file explorer.
* **Copy repo path** — copy the repo root to the clipboard.
* **Close repo tab** — remove the clicked tab.
* **Close other tabs** — keep only the clicked tab.
* **Close tabs to the right** — remove everything to its right.

The two "close" actions are greyed out when they would not change
state (only one tab, or clicked tab is already rightmost). SSH tabs
offer Reconnect and Copy SSH path in place of the local path actions.
"""
from __future__ import annotations

from html import escape
from pathlib import PurePosixPath

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSignalBlocker,
    QSize,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QHBoxLayout,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionTab,
    QTabBar,
    QWidget,
)

from src.ui.icons import spinner_angle, spinner_icon, spinner_timer
from src.utils.theme import Theme, current_theme, watch_theme
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab, RepoTabViewModel


def globe_icon(*, offline: bool = False) -> QIcon:
    """Return the themed globe at tab and clone-result sizes (16 and 40 px)."""
    icon = QIcon(_globe_pixmap(16, offline=offline))
    icon.addPixmap(_globe_pixmap(40, offline=offline))
    return icon


def _globe_pixmap(size: int, angle: float | None = None, *, offline: bool = False) -> QPixmap:
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 16, size / 16)
    theme = current_theme()
    color = QColor(theme.stash_text)
    if offline:
        gray = QColor(theme.text_dim).lightness()
        color = QColor(gray, gray, gray)
    painter.setPen(QPen(color, 1.25))
    if angle is not None:
        painter.drawArc(QRectF(1, 1, 14, 14), round(angle * 16), 250 * 16)
        painter.translate(2.4, 2.4)
        painter.scale(0.7, 0.7)
    painter.drawEllipse(QRectF(1.5, 1.5, 13, 13))
    painter.drawEllipse(QRectF(5.2, 1.5, 5.6, 13))
    painter.drawLine(2, 8, 14, 8)
    if offline:
        # Clear a gap around the slash so it stands out on any tab background.
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        painter.setPen(QPen(color, 3.5))
        painter.drawLine(2, 2, 14, 14)
        painter.restore()
        painter.drawLine(2, 2, 14, 14)
    painter.end()
    return pixmap


def _chevron_icon() -> QIcon:
    pixmap = QPixmap(28, 28)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(current_theme().text_dim), 1.5))
    painter.drawPolyline([QPointF(3, 5), QPointF(7, 9), QPointF(11, 5)])
    painter.end()
    return QIcon(pixmap)


def _draw_folder(painter: QPainter, color: QColor) -> None:
    pen = QPen(color, 1.3)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    path = QPainterPath(QPointF(1.5, 3))
    path.lineTo(6, 3)
    path.lineTo(8, 5)
    path.lineTo(14.5, 5)
    path.lineTo(14.5, 13)
    path.lineTo(1.5, 13)
    path.closeSubpath()
    painter.drawPath(path)
    painter.drawLine(QPointF(1.5, 7), QPointF(14.5, 7))


def _draw_branch(painter: QPainter) -> None:
    painter.drawLine(3, 4, 3, 9)
    path = QPainterPath(QPointF(3, 9))
    path.cubicTo(3, 6, 10, 8, 10, 4)
    painter.drawPath(path)
    for x, y in ((3, 2.5), (10, 2.5), (3, 10.5)):
        painter.drawEllipse(QPointF(x, y), 1.55, 1.55)


def _mix(start: QColor, end: QColor, progress: float) -> QColor:
    if progress <= 0:
        return start
    if progress >= 1:
        return end
    return QColor.fromRgbF(*(
        a + (b - a) * progress for a, b in zip(start.getRgbF(), end.getRgbF(), strict=True)
    ))


class _TabMotion:
    """Keep the two fades with the stable tab button, even when its label changes."""

    def __init__(self, owner: QWidget, tabs: QTabBar) -> None:
        self.hover = QVariantAnimation(owner)
        self.selection = QVariantAnimation(owner)
        for animation, duration in ((self.hover, 150), (self.selection, 200)):
            animation.setDuration(duration)
            animation.setStartValue(0.0)
            animation.setEndValue(1.0)
            animation.setEasingCurve(QEasingCurve.Type.InOutQuad)
            animation.valueChanged.connect(tabs.update)

    def set_state(self, selected: bool, hovered: bool, *, animate: bool) -> None:
        for fade, on in ((self.selection, selected), (self.hover, hovered)):
            target = fade.duration() if on else 0
            if not animate:
                fade.stop()
                fade.setCurrentTime(target)
                continue
            direction = QAbstractAnimation.Direction
            fade.setDirection(direction.Forward if on else direction.Backward)
            if fade.currentTime() != target and fade.state() == QAbstractAnimation.State.Stopped:
                fade.start()


class RepoTabLabelWidget(QWidget):
    """Draw the same repository label in the tab strip and the settings preview."""

    def __init__(
        self, tab: RepoTab, branch: str, parent: QWidget, *, stacked: bool = False,
        motion: _TabMotion | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.motion = motion
        self.icon = QIcon()
        self.offline = False
        self.branch = branch
        self._name = (PurePosixPath(tab.path).name or tab.path) if tab.target else tab.label
        self._host = f" · {tab.target.host}" if tab.target else ""
        self._name_font = self.font()
        self._name_font.setPixelSize(13)
        self._name_font.setWeight(QFont.Weight.DemiBold)
        self._detail_font = self.font()
        self._detail_font.setPixelSize(12)
        self.configure(stacked)

    def configure(self, stacked: bool, *, preview_theme: Theme | None = None) -> None:
        """Use the full text column for the branch when it has its own row."""
        self.stacked = stacked
        self._preview_theme = preview_theme
        detail = QFontMetrics(self._detail_font)
        host_width = min(78, detail.horizontalAdvance(self._host))
        name_width = QFontMetrics(self._name_font).horizontalAdvance(self._name) + 2
        branch_width = detail.horizontalAdvance(self.branch)
        if stacked:
            # Keep short tabs equally wide. Leave space for the icon tile and ×.
            name_width = min(name_width, 235 - host_width)
            column = min(235, max(110, name_width + host_width, branch_width + 19))
            self._name_rect = QRect(44, 1 if self.branch else 10, name_width, 18)
            self._branch_rect = QRect(44, 19, column, 18)
            self.setFixedSize(44 + column, 38)
        else:
            badge = min(124, branch_width + 28) if self.branch else 0
            extra = host_width + (8 + badge if badge else 0)
            name_width = min(140, 250 - extra, name_width)
            self._name_rect = QRect(34, 0, name_width, 24)
            self._branch_rect = QRect(42 + name_width + host_width, 2, badge, 20)
            self.setFixedSize(34 + name_width + extra, 24)
        self._host_rect = self._name_rect.translated(name_width, 0)
        self._host_rect.setWidth(host_width)
        self.update()

    def _draw_icon(self, painter: QPainter, theme: Theme, highlight: float) -> None:
        painter.save()
        if self.stacked:
            tile = theme.stash_hover if self._host else theme.bg_info
            painter.setBrush(QColor(theme.bg_elevated if self.offline else tile))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(8, 5, 28, 28), 6, 6)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.translate(14, 11)
        else:
            painter.translate(11, 4)
        if self.icon.isNull():
            color = _mix(QColor(theme.text_dim), QColor(theme.link), highlight)
            _draw_folder(painter, QColor(theme.link) if self.stacked else color)
        else:
            self.icon.paint(painter, QRect(0, 0, 16, 16))
        painter.restore()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        theme = self._preview_theme or current_theme()
        # The static settings preview always depicts the selected tab.
        selected = self.motion.selection.currentValue() if self.motion else 1.0
        hover = self.motion.hover.currentValue() if self.motion else 0.0
        highlight = max(selected, hover)
        muted = QColor(theme.text_dim if theme.name == "light" else theme.text)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._draw_icon(painter, theme, highlight)
        font = QFont(self._name_font)
        if selected < 0.5:
            font.setWeight(QFont.Weight.Medium)
        painter.setFont(font)
        painter.setPen(_mix(muted, QColor(theme.text), highlight))
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        elide = Qt.TextElideMode.ElideMiddle
        name = painter.fontMetrics().elidedText(self._name, elide, self._name_rect.width())
        painter.drawText(self._name_rect, align, name)
        painter.setFont(self._detail_font)
        if self._host:
            painter.setPen(QColor(theme.text_dim if self.offline else theme.stash_text))
            host = painter.fontMetrics().elidedText(self._host, elide, self._host_rect.width())
            painter.drawText(self._host_rect, align, host)
        if self.branch:
            row = self._branch_rect
            if not self.stacked:
                # Composite the two fills separately so the translucent idle
                # badge cannot turn into a dark opaque patch halfway through.
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setOpacity(18 / 255)
                painter.setBrush(QColor(theme.text))
                painter.drawRoundedRect(row, 5, 5)
                painter.setOpacity(selected)
                painter.setBrush(QColor(theme.bg_info))
                painter.drawRoundedRect(row, 5, 5)
                painter.setOpacity(1)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                row = row.adjusted(6, 0, -6, 0)
            painter.setPen(QPen(_mix(muted, QColor(theme.link), selected), 1.2))
            painter.save()
            painter.translate(row.x(), row.y() + (row.height() - 13) / 2)
            _draw_branch(painter)
            painter.restore()
            text_rect = row.adjusted(16, 0, 0, 0)
            text = painter.fontMetrics().elidedText(self.branch, elide, text_rect.width())
            painter.drawText(text_rect, align, text)
        painter.end()


class _RepoTabsWidget(QTabBar):
    """Keep long SSH paths from squeezing neighbouring names down to '…'."""

    # A nonempty QTabBar forces a current tab. Restored SSH tabs can be
    # dormant until an explicit selection, even if Qt internally picked #0.
    _dormant = False
    _drawing_bar = False

    @property
    def stacked(self) -> bool:
        return bool(self.property("stacked"))

    def set_dormant(self, dormant: bool) -> None:
        if self._dormant != dormant:
            self._dormant = dormant
            self.update()

    def currentIndex(self) -> int:  # noqa: N802
        return -1 if self._dormant else super().currentIndex()

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        if self._dormant and 0 <= index < self.count():
            self.set_dormant(False)
            if super().currentIndex() == index:
                self.currentChanged.emit(index)
                return
        super().setCurrentIndex(index)

    def initStyleOption(self, option: QStyleOptionTab, index: int) -> None:  # noqa: N802
        super().initStyleOption(option, index)
        # Preserve the full native label and icon for accessibility. Qt moves
        # the two tab buttons together when dragging or scrolling a tab.
        option.text = ""
        option.icon = QIcon()
        # Qt also requests this option outside paintEvent to build the opaque
        # floating tab during a drag. Preserve its native selected appearance.
        if self._dormant or self._drawing_bar:
            option.state &= ~QStyle.StateFlag.State_Selected

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._dormant and event.button() == Qt.MouseButton.LeftButton:
            self.setCurrentIndex(self.tabAt(event.position().toPoint()))
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if self._dormant and event.key() in (
            Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Space, Qt.Key.Key_Return,
        ):
            self.setCurrentIndex(self.count() - 1 if event.key() == Qt.Key.Key_Left else 0)
            return
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            step = 1 if event.key() == Qt.Key.Key_Right else -1
            index = self.currentIndex() + step
            if 0 <= index < self.count() and not self.isTabVisible(index):
                self.setCurrentIndex(index)
                return
        super().keyPressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        self._drawing_bar = True
        try:
            super().paintEvent(event)
        finally:
            self._drawing_bar = False
        theme = current_theme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        previous = 0.0
        for index in range(self.count()):
            if not self.isTabVisible(index):
                continue
            button = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if button is None:
                continue
            hover = button.motion.hover.currentValue()
            selected = button.motion.selection.currentValue()
            rect = self.tabRect(index)
            if not self.stacked and rect.left() > 0:
                painter.setOpacity(1 - max(previous, selected, hover))
                painter.setPen(QColor(theme.border))
                painter.drawLine(rect.left(), 10, rect.left(), 26)
            previous = max(hover, selected)
            if hover or selected:
                # tabRect is the destination. The buttons track the actual
                # location while Qt slides the tabs into their new positions.
                label = self.tabButton(index, QTabBar.ButtonPosition.LeftSide)
                if label is not None:
                    rect.moveLeft(label.x())
                self._paint_feedback(painter, theme, rect, hover, selected)
        painter.end()

    def _paint_feedback(
        self, painter: QPainter, theme: Theme, rect: QRect, hover: float, selected: float,
    ) -> None:
        # Inline tabs join the toolbar below. The lower corners are clipped
        # by the tab bar. Stacked tabs have all four corners visible.
        box = QRectF(rect).adjusted(
            0.5, 0.5, -5.5 if self.stacked else -2.5, -0.5 if self.stacked else 8,
        )
        accent = QColor(theme.link)
        if selected:
            painter.setOpacity(selected)
            painter.setBrush(QColor(theme.bg if self.stacked else theme.bg_panel))
            painter.setPen(QPen(accent if self.stacked else QColor(theme.border), 1))
            painter.drawRoundedRect(box, 8, 8)
        if hover:
            fill = QColor(accent)
            fill.setAlphaF(0.14)
            edge = QColor(accent)
            edge.setAlphaF(0.4)
            painter.setOpacity(hover * (1 - 0.72 * selected))
            painter.setBrush(fill)
            painter.setPen(QPen(edge, 1))
            painter.drawRoundedRect(box, 8, 8)
        if selected and not self.stacked:
            # Reveal the accent from the centre without changing any hit area.
            inset = 7 + (1 - selected) * (box.width() - 14) * 0.4
            painter.setOpacity(selected)
            painter.setPen(QPen(accent, 2))
            painter.drawLine(QPointF(box.left() + inset, 1), QPointF(box.right() - inset, 1))

    def tabSizeHint(self, index: int) -> QSize:  # noqa: N802
        label = self.tabButton(index, QTabBar.ButtonPosition.LeftSide)
        width = label.width() if label else 60
        return QSize(width + 36, 48) if self.stacked else QSize(width + 31, 37)

    def minimumTabSizeHint(self, index: int) -> QSize:  # noqa: N802
        return self.tabSizeHint(index)


class _CloseTabButton(QWidget):
    """A minimal widget that paints a ``×`` on the selected or hovered tab.

    Because it is a plain ``QWidget`` (not ``QPushButton``), no
    style‑sheet or platform‑style padding is added — the tab bar
    sees exactly the size we report.

    The :attr:`clicked_signal` carries the click position in the parent
    tab bar's coordinates. The slot resolves the current tab via
    :meth:`QTabBar.tabAt`, without caching its index on the button.
    """

    clicked_signal = Signal(QPoint)

    def __init__(self, parent: QTabBar) -> None:
        super().__init__(parent)
        self.motion = _TabMotion(self, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(26, 20)
        self.setAccessibleName("Close repository tab")

    # -- Qt overrides --------------------------------------------------

    def sizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return self.size()

    def minimumSizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return self.size()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            # Mouse events are local to this button; tabAt needs coordinates
            # in its parent QTabBar, including the tab's current offset.
            self.clicked_signal.emit(self.mapToParent(event.position().toPoint()))

    def paintEvent(self, _event: object) -> None:  # noqa: N802
        opacity = max(self.motion.hover.currentValue(), self.motion.selection.currentValue())
        if not opacity:
            return
        theme = current_theme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(opacity)
        if self.underMouse():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.bg_selected_inactive))
            painter.drawRoundedRect(QRect(0, 0, 20, 20), 5, 5)
        color = theme.text if self.underMouse() else theme.text_dim
        pen = QPen(QColor(color), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(6, 6, 14, 14)
        painter.drawLine(6, 14, 14, 6)
        painter.end()


class RepoBarWidget(QWidget):
    """Horizontal bar: ``[Tab1] [Tab2] [+]``.

    Local tabs show the folder and branch. SSH tabs also show the host.
    Full paths are available in tooltips and in the tab picker.
    """

    add_requested = Signal()
    show_folder_requested = Signal(str)   # repo root path
    copy_path_requested = Signal(str)     # local path or SSH address with path
    reconnect_requested = Signal(str)     # SSH session key

    def __init__(self, view_model: RepoTabViewModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._vm = view_model
        self._updating_tab_bar: bool = False
        self._hovered_tab: int = -1
        self._branches: dict[str, BranchPanelViewModel] = {}

        self.setObjectName("repo-bar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(42)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(7, 0, 7, 0)
        layout.setSpacing(4)

        self._tab_bar = _RepoTabsWidget(self)
        self._tab_bar.setDocumentMode(True)
        self._tab_bar.setTabsClosable(False)
        self._tab_bar.setMovable(True)
        self._tab_bar.setExpanding(False)
        self._tab_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._tab_bar.setUsesScrollButtons(True)
        self._tab_bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self._tab_bar.setIconSize(QSize(16, 16))
        # The toolbar's action padding would clip both 16 px scroll arrows.
        self._tab_bar.setStyleSheet(
            "QTabBar > QToolButton { margin: 0px; padding: 0px; border: 0px; }"
        )
        self._tab_bar.setDrawBase(False)
        self._tab_bar.setMouseTracking(True)
        self._tab_bar.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._tab_bar.installEventFilter(self)
        self._tab_bar.currentChanged.connect(self._on_tab_selected)
        self._tab_bar.tabMoved.connect(self._on_tab_moved)
        self._tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tab_bar.customContextMenuRequested.connect(self._on_tab_context_menu)
        layout.addWidget(self._tab_bar, alignment=Qt.AlignmentFlag.AlignBottom)

        self._add_btn = QPushButton("+", self)
        self._add_btn.setObjectName("repo-add-btn")
        self._add_btn.setFixedSize(28, 28)
        self._add_btn.setFlat(True)
        self._add_btn.setAccessibleName("Add repository")
        shortcut = QKeySequence(QKeySequence.StandardKey.Open).toString(
            QKeySequence.SequenceFormat.NativeText,
        )
        self._add_tip = f"Open local ({shortcut}), open remote or clone a repository"
        self._add_btn.clicked.connect(self._on_add_clicked)
        layout.addWidget(self._add_btn)
        layout.addStretch()
        self._more_btn = QPushButton(self)
        self._more_btn.setObjectName("repo-more-btn")
        self._more_btn.setFixedSize(56, 28)
        self._more_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self._more_btn.setIconSize(QSize(14, 14))
        self._more_btn.setAccessibleName("Hidden repository tabs")
        self._more_btn.setToolTip("Hidden repository tabs")
        self._more_btn.clicked.connect(self._show_tabs_menu)
        layout.addWidget(self._more_btn)

        self._busy_sessions: set[str] = set()
        self._offline_sessions: set[str] = set()
        self._clone_sources: set[str | None] = set()
        self._spin_timer = spinner_timer(self, self._spin)
        watch_theme(self._refresh_icons)

        self._vm.tabs_changed.connect(self._rebuild_tabs)
        self._vm.active_tab_changed.connect(self._on_active_tab_changed)

        self._rebuild_tabs()

    def set_tab_layout(self, layout: str) -> None:
        """Change the label layout without reselecting or reopening any session."""
        stacked = layout == "stacked"
        tabs = self._tab_bar
        if stacked == tabs.stacked:
            return
        tabs.setProperty("stacked", stacked)
        tabs.style().unpolish(tabs)
        tabs.style().polish(tabs)
        self.setFixedHeight(60 if stacked else 42)
        self.layout().setAlignment(
            tabs, Qt.AlignmentFlag.AlignVCenter if stacked else Qt.AlignmentFlag.AlignBottom,
        )
        self._refresh_branches()

    def bind_branches(self, tab: RepoTab, branches: BranchPanelViewModel) -> None:
        """Only activated sessions supply a snapshot. Never open a repo for a label."""
        self._branches[tab.key] = branches
        branches.references_changed.connect(self._refresh_branches)
        self._refresh_branches()

    def _refresh_branches(self) -> None:
        changed = False
        for index, tab in enumerate(self._vm.entries):
            branches = self._branches.get(tab.key)
            branch = (branches.current_branch_name() or "") if branches else ""
            label = self._tab_bar.tabButton(index, QTabBar.ButtonPosition.LeftSide)
            if (label is not None and label.branch == branch
                    and label.stacked == self._tab_bar.stacked):
                continue
            if label is not None:
                label.deleteLater()
            changed = True
            button = self._tab_bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
            label = RepoTabLabelWidget(
                tab, branch, self._tab_bar, stacked=self._tab_bar.stacked, motion=button.motion,
            )
            label.icon = self._tab_bar.tabIcon(index)
            self._tab_bar.setTabButton(index, QTabBar.ButtonPosition.LeftSide, label)
            label.setVisible(self._tab_bar.isTabVisible(index))
            self._update_tab_description(index, tab, label)
        if changed and not self._updating_tab_bar:
            self._fit_tabs()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_tabs()

    def _fit_tabs(self) -> None:
        """Show whole tabs in their original order, always including the active one."""
        tabs = self._tab_bar
        widths = [tabs.tabSizeHint(i).width() for i in range(tabs.count())]
        layout = self.layout()
        available = self.contentsRect().marginsRemoved(layout.contentsMargins()).width()
        available -= self._add_btn.width() + layout.spacing()
        start, stop = 0, len(widths)
        # Reserve the picker only if the tabs cannot fit without it.
        if len(widths) > 1 and sum(widths) > available:
            available -= self._more_btn.width() + layout.spacing()
            start = max(0, min(self._vm.active_index, len(widths) - 1))
            stop = start + 1
            available -= widths[start]
            while start and widths[start - 1] <= available:
                start -= 1
                available -= widths[start]
            while stop < len(widths) and widths[stop] <= available:
                available -= widths[stop]
                stop += 1
        hidden = len(widths) - (stop - start)
        self._more_btn.setText(f"+{hidden}" if hidden else "")
        self._more_btn.setVisible(hidden > 0)
        # Hiding the old current tab would otherwise activate an arbitrary
        # neighbour, potentially opening a dormant SSH session.
        with QSignalBlocker(tabs):
            for index in range(len(widths)):
                visible = start <= index < stop
                if tabs.isTabVisible(index) != visible:
                    tabs.setTabVisible(index, visible)
            tabs.updateGeometry()

    def set_session_busy(self, key: str, busy: bool) -> None:
        """Animate one tab without changing selection or blocking its neighbours."""
        if busy == self.session_busy(key):
            return
        if busy:
            self._busy_sessions.add(key)
        else:
            self._busy_sessions.discard(key)
        self._refresh_icons()

    def session_busy(self, key: str) -> bool:
        return key in self._busy_sessions

    def set_session_offline(self, key: str, offline: bool) -> None:
        """Keep the disconnected marker until a refresh succeeds or the tab closes."""
        if offline == self.session_offline(key):
            return
        if offline:
            self._offline_sessions.add(key)
        else:
            self._offline_sessions.discard(key)
        self._refresh_icons()

    def session_offline(self, key: str) -> bool:
        return key in self._offline_sessions

    def set_clone_busy(self, busy: bool, source_key: str | None = None) -> None:
        """Animate a clone source or +. False alone clears only clone indicators."""
        if busy:
            if source_key in self._clone_sources:
                return
            self._clone_sources.add(source_key)
        else:
            if not self._clone_sources:
                return
            if source_key is None:
                self._clone_sources.clear()
            else:
                self._clone_sources.discard(source_key)
        self._refresh_icons()

    def _spin(self) -> None:
        if self.isVisible():
            self._refresh_icons(animate=True)

    def _refresh_icons(self, *, animate: bool = False) -> None:
        tabs = self._vm.entries
        if not animate:
            # A closed session never migrates to + or a newly opened tab.
            self._busy_sessions.intersection_update(tab.key for tab in tabs)
            self._offline_sessions.intersection_update(tab.key for tab in tabs if tab.target)
            if self._busy_sessions or self._clone_sources:
                if not self._spin_timer.isActive():
                    self._spin_timer.start()
            else:
                self._spin_timer.stop()
        pending = self._clone_sources.copy()
        angle = spinner_angle()
        globe = disconnected = remote_spinner = local_spinner = None
        for index, tab in enumerate(tabs):
            key = tab.key
            cloning = key in pending
            if cloning or self.session_busy(key):
                pending.discard(key)
                if animate and not self._tab_bar.isTabVisible(index):
                    continue
                if tab.target:
                    if remote_spinner is None:
                        frame = _globe_pixmap(16, angle)
                        remote_spinner = QIcon(frame)
                        remote_spinner.addPixmap(frame, QIcon.Mode.Disabled)
                    self._tab_bar.setTabIcon(index, remote_spinner)
                else:
                    if local_spinner is None:
                        local_spinner = spinner_icon(angle)
                    self._tab_bar.setTabIcon(index, local_spinner)
            elif not animate and self.session_offline(key):
                if disconnected is None:
                    disconnected = globe_icon(offline=True)
                self._tab_bar.setTabIcon(index, disconnected)
            elif not animate:
                if tab.target and globe is None:
                    globe = globe_icon()
                self._tab_bar.setTabIcon(index, globe if tab.target else QIcon())
            else:
                continue
            label = self._tab_bar.tabButton(index, QTabBar.ButtonPosition.LeftSide)
            label.icon = self._tab_bar.tabIcon(index)
            if not animate:
                self._update_tab_description(index, tab, label)
            label.update()
        if pending:
            self._add_btn.setIcon(local_spinner or spinner_icon(angle))
        elif not animate:
            self._add_btn.setIcon(QIcon())
        if not animate:
            self._add_btn.setText("" if pending else "+")
            self._add_btn.setToolTip("Cloning repository…" if pending else self._add_tip)
            self._more_btn.setIcon(_chevron_icon())

    def _update_tab_description(
        self, index: int, tab: RepoTab, label: RepoTabLabelWidget,
    ) -> None:
        label.offline = self.session_offline(tab.key)
        name = f"{tab.label} · {label.branch}" if label.branch else tab.label
        tooltip = tab.path
        if tab.target:
            kind = "SSH config" if tab.target.from_config else "SSH"
            tooltip = f"{kind} · {tab.label}"
        if label.branch:
            tooltip += f" · {label.branch}"
        if tab.key in self._clone_sources:
            tooltip += " · Cloning repository…"
        elif label.offline:
            status = "Reconnecting…" if self.session_busy(tab.key) else "Offline"
            name += f" · {status}"
            tooltip += f" · {status}"
            if not self.session_busy(tab.key):
                tooltip += " · Right-click to reconnect"
        elif self.session_busy(tab.key):
            tooltip += " · Working…"
        # POSIX repository names can include tags that Qt would render as HTML.
        if "<" in tooltip:
            tooltip = f"<qt>{escape(tooltip)}</qt>"
        self._tab_bar.setAccessibleTabName(index, name)
        self._tab_bar.setTabToolTip(index, tooltip)

    # ----- event filter -------------------------------------------------

    def eventFilter(  # noqa: N802
        self,
        obj: QWidget,
        event: QEvent,
    ) -> bool:
        if obj is self._tab_bar:
            kind = event.type()
            if kind in (QEvent.Type.HoverMove, QEvent.Type.HoverEnter) and obj.isEnabled():
                tab_idx = self._tab_bar.tabAt(event.position().toPoint())
                if tab_idx != self._hovered_tab:
                    self._set_hovered_tab(tab_idx)
            elif kind == QEvent.Type.HoverLeave:
                self._set_hovered_tab(-1)
            elif kind == QEvent.Type.Hide or (kind == QEvent.Type.EnabledChange
                                              and not obj.isEnabled()):
                self._set_hovered_tab(-1, animate=False)
        elif isinstance(obj, _CloseTabButton):
            if event.type() == QEvent.Type.Enter:
                obj.update()
                # Resolve the hovered tab from the button's screen
                # position in the tab bar (H16 — no cached index).
                local_pos = obj.mapTo(self._tab_bar, QPoint(0, 0))
                self._set_hovered_tab(self._tab_bar.tabAt(local_pos))
            elif event.type() == QEvent.Type.Leave:
                obj.update()
        return super().eventFilter(obj, event)

    # ----- hover management ---------------------------------------------

    def _set_hovered_tab(self, index: int, *, animate: bool = True) -> None:
        self._hovered_tab = index
        tabs = self._tab_bar
        current = tabs.currentIndex()
        hint = QStyle.StyleHint.SH_Widget_Animation_Duration
        animate = animate and tabs.isVisible() and bool(tabs.style().styleHint(hint, None, tabs))
        for idx in range(tabs.count()):
            btn = tabs.tabButton(idx, QTabBar.ButtonPosition.RightSide)
            if btn is not None:
                btn.motion.set_state(
                    idx == current, idx == index, animate=animate and tabs.isTabVisible(idx),
                )

    # ----- internals ----------------------------------------------------

    def _rebuild_tabs(self) -> None:
        if self._updating_tab_bar:
            return
        self._hovered_tab = -1
        keys = {tab.key for tab in self._vm.entries}
        self._branches = {k: vm for k, vm in self._branches.items() if k in keys}
        self._tab_bar.setVisible(bool(keys))
        self._updating_tab_bar = True
        self._tab_bar.blockSignals(True)
        while self._tab_bar.count() > 0:
            self._tab_bar.removeTab(0)
        for tab in self._vm.entries:
            idx = self._tab_bar.addTab(tab.label.replace("&", "&&"))
            self._tab_bar.setTabData(idx, tab if tab.target else tab.path)
            self._install_close_button(idx)
        self._refresh_branches()
        self._refresh_icons()
        self._tab_bar.blockSignals(False)
        self._updating_tab_bar = False
        self._fit_tabs()
        self._sync_tab_bar_index(self._vm.active_index, animate=False)

    def _install_close_button(self, index: int) -> None:
        btn = _CloseTabButton(self._tab_bar)
        # H16: tab index is no longer cached on the button — the slot
        # resolves it via ``tabAt`` on every click.
        btn.clicked_signal.connect(self._on_tab_close_requested)
        btn.installEventFilter(self)
        self._tab_bar.setTabButton(
            index, QTabBar.ButtonPosition.RightSide, btn,
        )

    def _sync_tab_bar_index(self, index: int, *, animate: bool = True) -> None:
        # A click on a visible tab can start a drag. Keep the same tabs
        # under the pointer until the user actually selects a hidden entry.
        if index >= 0 and not self._tab_bar.isTabVisible(index) and not self._updating_tab_bar:
            self._fit_tabs()
        self._tab_bar.set_dormant(index < 0 and self._tab_bar.count() > 0)
        if 0 <= index < self._tab_bar.count() and self._tab_bar.currentIndex() != index:
            self._tab_bar.setCurrentIndex(index)
        self._set_hovered_tab(self._hovered_tab, animate=animate)

    def _on_tab_selected(self, index: int) -> None:
        if self._updating_tab_bar or self._tab_bar.currentIndex() < 0:
            return
        if self._vm.locked:
            with QSignalBlocker(self._tab_bar):
                self._sync_tab_bar_index(self._vm.active_index)
            return
        if 0 <= index < self._tab_bar.count():
            self._vm.set_active_tab(index)

    def _on_tab_moved(self, source: int, destination: int) -> None:
        # Qt has already moved the tabs and their buttons. Update the model
        # without rebuilding widgets while Qt is handling the drag.
        if self._vm.locked:
            with QSignalBlocker(self._tab_bar):
                self._tab_bar.moveTab(destination, source)
                self._sync_tab_bar_index(self._vm.active_index)
            return
        self._updating_tab_bar = True
        try:
            self._vm.move_tab(source, destination)
        finally:
            self._updating_tab_bar = False
        self._set_hovered_tab(-1)

    def _on_tab_close_requested(self, local_pos: QPoint) -> None:
        """Resolve the clicked tab via :meth:`QTabBar.tabAt` (H16).

        The button maps its local mouse position to tab-bar coordinates.
        Tab order is synchronised with the ViewModel after a drag, so the
        hit index identifies the same repository in the widget and model.
        A click outside the tabs is ignored.
        """
        index = self._tab_bar.tabAt(local_pos)
        if index < 0 or index >= self._tab_bar.count():
            return
        self._vm.remove_tab(index)

    def _on_active_tab_changed(self, index: int) -> None:
        self._sync_tab_bar_index(index)

    def _on_add_clicked(self) -> None:
        self.add_requested.emit()

    def _show_tabs_menu(self) -> None:
        if self._more_btn.isHidden():
            return
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        for index, tab in enumerate(self._vm.entries):
            if self._tab_bar.isTabVisible(index):
                continue
            label = self._tab_bar.tabButton(index, QTabBar.ButtonPosition.LeftSide)
            title = self._tab_bar.accessibleTabName(index) if tab.target else tab.path
            if not tab.target and label.branch:
                title += f" · {label.branch}"
            action = menu.addAction(title.replace("&", "&&"))
            action.triggered.connect(lambda checked=False, t=tab: self._select_entry(t))
        pos = QPoint(self._more_btn.width() - menu.sizeHint().width(), self._more_btn.height())
        menu.popup(self._more_btn.mapToGlobal(pos))

    def _select_entry(self, tab: RepoTab) -> None:
        for index, entry in enumerate(self._vm.entries):
            if entry is tab:
                self._vm.set_active_tab(index)
                return

    # ----- right-click context menu -------------------------------------

    def _on_tab_context_menu(self, pos: QPoint) -> None:
        """Build and show the right-click menu for the tab at *pos*.

        No-op when the right click missed every tab — e.g. landed on
        the area between the rightmost tab and the ``+`` button. A
        ``tab_at`` of ``-1`` would otherwise build a menu that
        operates on an undefined index.
        """
        index = self._tab_bar.tabAt(pos)
        if index < 0 or index >= self._tab_bar.count():
            return
        path = self._tab_bar.tabData(index)
        if not isinstance(path, str | RepoTab) or not path:
            return
        actions = self._build_tab_context_menu_actions(
            index, path, self._tab_bar.count(),
        )
        menu = QMenu(self)
        for action in actions:
            action.setParent(menu)
            menu.addAction(action)
        menu.exec(self._tab_bar.mapToGlobal(pos))
        menu.deleteLater()

    def _build_tab_context_menu_actions(
        self,
        index: int,
        path: str | RepoTab,
        tab_count: int,
    ) -> list[QAction]:
        """Return the :class:`QAction` list for a right click on *index*.

        Exposed (single underscore) so tests can inspect the actions
        synchronously the way :meth:`_build_branch_menu_actions` is
        consumed in ``test_graph_widget.py``. Splitting the builder
        from the ``QMenu.exec`` keeps tests free of the
        event-loop-blocking modal.

        Disabled-state rules:

        * **Close other tabs** — only enabled when ``tab_count > 1``.
        * **Close tabs to the right** — only enabled when ``index``
          is not already the rightmost tab (``index < tab_count - 1``).
        * Reconnect is only available for idle SSH sessions.

        Resolve the clicked entry at trigger time: a background clone can
        finish while the menu's event loop is still running.
        """
        entries = self._vm.entries
        if not 0 <= index < len(entries):
            return []
        tab = entries[index]

        def current_index() -> int:
            return next((i for i, t in enumerate(self._vm.entries) if t is tab), -1)

        actions: list[QAction] = []

        if tab.target:
            def can_reconnect() -> bool:
                return (not self._vm.locked and current_index() >= 0
                        and not self.session_busy(tab.key) and tab.key not in self._clone_sources)

            def reconnect() -> None:
                if can_reconnect():
                    self.reconnect_requested.emit(tab.key)

            def copy_path() -> None:
                if current_index() >= 0:
                    self.copy_path_requested.emit(tab.label)

            retry = QAction("Reconnect", self)
            retry.setEnabled(can_reconnect())
            retry.triggered.connect(reconnect)
            actions.append(retry)

            copy = QAction("Copy SSH path", self)
            copy.triggered.connect(copy_path)
            actions.append(copy)
            actions.append(self._make_separator())
        elif isinstance(path, str):
            def show_folder() -> None:
                if current_index() >= 0:
                    self.show_folder_requested.emit(path)

            def copy_local_path() -> None:
                if current_index() >= 0:
                    self.copy_path_requested.emit(path)

            show = QAction("Show repo folder", self)
            show.triggered.connect(show_folder)
            actions.append(show)

            copy = QAction("Copy repo path", self)
            copy.triggered.connect(copy_local_path)
            actions.append(copy)

            actions.append(self._make_separator())

        close_self = QAction("Close repo tab", self)
        close_self.triggered.connect(lambda: self._vm.remove_tab(current_index()))
        actions.append(close_self)

        close_others = QAction("Close other tabs", self)
        close_others.setEnabled(tab_count > 1)
        close_others.triggered.connect(lambda: self._vm.close_others(current_index()))
        actions.append(close_others)

        close_right = QAction("Close tabs to the right", self)
        close_right.setEnabled(index < tab_count - 1)
        close_right.triggered.connect(lambda: self._vm.close_to_right(current_index()))
        actions.append(close_right)

        return actions

    @staticmethod
    def _make_separator() -> QAction:
        """Return a disabled separator :class:`QAction`.

        ``QMenu.addSeparator()`` cannot be reused outside a real menu
        instance; building separators ahead of time gives the test
        builders a homogeneous list of actions.
        """
        sep = QAction("", None)
        sep.setSeparator(True)
        return sep


__all__ = ["RepoBarWidget", "RepoTabLabelWidget", "globe_icon"]
