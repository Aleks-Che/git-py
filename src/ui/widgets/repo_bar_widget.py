"""Repository tab bar widget — tabs for each open repository + a ``+`` button.

Uses ``QTabBar.setTabButton`` with a lightweight ``QWidget`` that
paints its own ``×`` glyph, completely bypassing ``QPushButton`` style
padding.  The glyph is hidden by default and revealed when the
mouse hovers over the parent tab.

Right-click on a local tab opens a context menu with five actions:

* **Show repo folder** — open the repo root in the OS file explorer.
* **Copy repo path** — copy the repo root to the clipboard.
* **Close repo tab** — remove the clicked tab.
* **Close other tabs** — keep only the clicked tab.
* **Close tabs to the right** — remove everything to its right.

The two "close" actions are greyed out when they would not change
state (only one tab, or clicked tab is already rightmost). SSH tabs
only offer the three close actions.
"""
from __future__ import annotations

from html import escape

from PySide6.QtCore import QEvent, QPoint, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QMouseEvent, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QMenu, QPushButton, QTabBar, QWidget

from src.ui.icons import spinner_icon
from src.utils.theme import current_theme, watch_theme
from src.viewmodels.repo_tabs_viewmodel import RepoTab, RepoTabViewModel


def globe_icon() -> QIcon:
    """Return the themed globe at tab and clone-result sizes (16 and 40 px)."""
    icon = QIcon(_globe_pixmap(16))
    icon.addPixmap(_globe_pixmap(40))
    return icon


def _globe_pixmap(size: int, angle: int | None = None) -> QPixmap:
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 16, size / 16)
    painter.setPen(QPen(QColor(current_theme().link), 1.25))
    if angle is not None:
        painter.drawArc(QRectF(1, 1, 14, 14), angle * 16, 250 * 16)
        painter.translate(2.4, 2.4)
        painter.scale(0.7, 0.7)
    painter.drawEllipse(QRectF(1.5, 1.5, 13, 13))
    painter.drawEllipse(QRectF(5.2, 1.5, 5.6, 13))
    painter.drawLine(2, 8, 14, 8)
    painter.end()
    return pixmap


class _RepoTabsWidget(QTabBar):
    """Keep long SSH paths from squeezing neighbouring names down to '…'."""

    def tabSizeHint(self, index: int) -> QSize:  # noqa: N802
        hint = super().tabSizeHint(index)
        hint.setWidth(min(hint.width(), 320))
        return hint

    def minimumTabSizeHint(self, index: int) -> QSize:  # noqa: N802
        hint = self.tabSizeHint(index)
        hint.setWidth(min(hint.width(), 180))
        return hint


class _CloseTabButton(QWidget):
    """A minimal widget that paints a ``×`` when *hovered*.

    Because it is a plain ``QWidget`` (not ``QPushButton``), no
    style‑sheet or platform‑style padding is added — the tab bar
    sees exactly the size we report.

    The :attr:`clicked_signal` carries the click position in the parent
    tab bar's coordinates. The slot resolves the current tab via
    :meth:`QTabBar.tabAt`, without caching its index on the button.
    """

    clicked_signal = Signal(QPoint)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(14, 14)

    # -- hover state ----------------------------------------------------

    def set_hovered(self, hovered: bool) -> None:
        """Show / hide the ``×`` glyph."""
        if self._hovered != hovered:
            self._hovered = hovered
            self.update()

    # -- Qt overrides --------------------------------------------------

    def sizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return QSize(14, 14)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return QSize(14, 14)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            # Mouse events are local to this button; tabAt needs coordinates
            # in its parent QTabBar, including the tab's current offset.
            self.clicked_signal.emit(self.mapToParent(event.position().toPoint()))

    def paintEvent(self, _event: object) -> None:  # noqa: N802
        if not self._hovered:
            return
        painter = QPainter(self)
        painter.setPen(QColor(current_theme().text_dim))
        painter.setFont(QFont("Segoe UI", 11))
        # Shift the glyph upward within the widget so it aligns
        # visually with the tab text (the tab's bottom padding
        # pushes the QTabBar-centering downward).
        r = self.rect().adjusted(0, -2, 0, -2)
        painter.drawText(r, Qt.AlignmentFlag.AlignCenter, "\u00d7")
        painter.end()


class RepoBarWidget(QWidget):
    """Horizontal bar: ``[Tab1] [Tab2] [+]``.

    Local tabs show their folder name, SSH tabs show the target and path.
    A close glyph appears on tab hover.
    """

    add_requested = Signal()
    show_folder_requested = Signal(str)   # repo root path
    copy_path_requested = Signal(str)     # repo root path

    def __init__(self, view_model: RepoTabViewModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._vm = view_model
        self._updating_tab_bar: bool = False
        self._hovered_tab: int = -1
        self._close_buttons: dict[int, _CloseTabButton] = {}

        self.setObjectName("repo-bar")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._tab_bar = _RepoTabsWidget(self)
        self._tab_bar.setDocumentMode(True)
        self._tab_bar.setTabsClosable(False)
        self._tab_bar.setMovable(True)
        self._tab_bar.setExpanding(False)
        self._tab_bar.setUsesScrollButtons(True)
        self._tab_bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self._tab_bar.setIconSize(QSize(16, 16))
        # The toolbar's action padding would clip both 16 px scroll arrows.
        self._tab_bar.setStyleSheet(
            "QTabBar > QToolButton { margin: 0px; padding: 0px; border: 0px; }"
        )
        self._tab_bar.setDrawBase(False)
        self._tab_bar.setMouseTracking(True)
        self._tab_bar.installEventFilter(self)
        self._tab_bar.currentChanged.connect(self._on_tab_selected)
        self._tab_bar.tabMoved.connect(self._on_tab_moved)
        self._tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tab_bar.customContextMenuRequested.connect(self._on_tab_context_menu)
        layout.addWidget(self._tab_bar, stretch=1)

        # Delay hiding so the mouse can move from tab to × without
        # the glyph disappearing.
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(200)
        self._hide_timer.timeout.connect(self._on_hide_timer)

        self._add_btn = QPushButton("+", self)
        self._add_btn.setObjectName("repo-add-btn")
        self._add_btn.setFixedSize(28, 28)
        self._add_btn.setStyleSheet("QPushButton#repo-add-btn { min-width: 20px; }")
        self._add_btn.setFlat(True)
        self._add_btn.setAccessibleName("Add repository")
        self._add_btn.clicked.connect(self._on_add_clicked)
        layout.addWidget(self._add_btn)

        self._busy_sources: set[str | None] = set()
        self._angle = 0
        self._spin_timer = QTimer(self)
        self._spin_timer.setInterval(80)
        self._spin_timer.timeout.connect(self._spin)
        watch_theme(self._refresh_icons)

        self._vm.tabs_changed.connect(self._rebuild_tabs)
        self._vm.active_tab_changed.connect(self._on_active_tab_changed)

        self._rebuild_tabs()

    def set_clone_busy(self, busy: bool, source_key: str | None = None) -> None:
        """Animate the source tab or +. Passing False alone stops all indicators."""
        if busy:
            if source_key in self._busy_sources:
                return
            self._busy_sources.add(source_key)
            self._spin_timer.start()
        else:
            if not self._busy_sources:
                return
            if source_key is None:
                self._busy_sources.clear()
            else:
                self._busy_sources.discard(source_key)
            if not self._busy_sources:
                self._spin_timer.stop()
        self._refresh_icons()

    def _spin(self) -> None:
        self._angle = (self._angle - 30) % 360
        self._refresh_icons(animate=True)

    def _refresh_icons(self, *, animate: bool = False) -> None:
        pending = self._busy_sources.copy()
        globe = None
        for index, tab in enumerate(self._vm.entries):
            if tab.key in pending:
                pending.remove(tab.key)
                if tab.target:
                    frame = _globe_pixmap(16, self._angle)
                    icon = QIcon(frame)
                    icon.addPixmap(frame, QIcon.Mode.Disabled)
                else:
                    icon = spinner_icon(self._angle)
                self._tab_bar.setTabIcon(index, icon)
            elif not animate:
                if tab.target and globe is None:
                    globe = globe_icon()
                self._tab_bar.setTabIcon(index, globe if tab.target else QIcon())
        if pending or not animate:
            self._add_btn.setIcon(spinner_icon(self._angle) if pending else QIcon())
        if not animate:
            self._add_btn.setText("" if pending else "+")
            self._add_btn.setToolTip("Cloning repository…" if pending else "Add repository")

    # ----- event filter -------------------------------------------------

    def eventFilter(  # noqa: N802
        self,
        obj: QWidget,
        event: QEvent,
    ) -> bool:
        if obj is self._tab_bar:
            if event.type() in (QEvent.Type.HoverMove, QEvent.Type.HoverEnter):
                self._hide_timer.stop()
                tab_idx = self._tab_bar.tabAt(event.pos())
                self._set_hovered_tab(tab_idx)
            elif event.type() == QEvent.Type.HoverLeave:
                self._hide_timer.start()
        elif isinstance(obj, _CloseTabButton):
            if event.type() == QEvent.Type.Enter:
                self._hide_timer.stop()
                # Resolve the hovered tab from the button's screen
                # position in the tab bar (H16 — no cached index).
                local_pos = obj.mapTo(self._tab_bar, QPoint(0, 0))
                self._set_hovered_tab(self._tab_bar.tabAt(local_pos))
            elif event.type() == QEvent.Type.Leave:
                self._hide_timer.start()
        return super().eventFilter(obj, event)

    # ----- hover management ---------------------------------------------

    def _set_hovered_tab(self, index: int) -> None:
        for idx, btn in self._close_buttons.items():
            btn.set_hovered(idx == index)
        self._hovered_tab = index

    def _on_hide_timer(self) -> None:
        self._set_hovered_tab(-1)

    # ----- internals ----------------------------------------------------

    def _rebuild_tabs(self) -> None:
        if self._updating_tab_bar:
            return
        self._close_buttons.clear()
        self._updating_tab_bar = True
        self._tab_bar.blockSignals(True)
        while self._tab_bar.count() > 0:
            self._tab_bar.removeTab(0)
        for tab in self._vm.entries:
            idx = self._tab_bar.addTab(tab.label.replace("&", "&&"))
            self._tab_bar.setTabData(idx, tab if tab.target else tab.path)
            tooltip = tab.path
            if tab.target:
                kind = "SSH config" if tab.target.from_config else "SSH"
                tooltip = f"{kind} · {tab.label}"
            # POSIX repository names can include tags that Qt would render as HTML.
            if "<" in tooltip:
                tooltip = f"<qt>{escape(tooltip)}</qt>"
            self._tab_bar.setTabToolTip(idx, tooltip)
            self._install_close_button(idx)
        self._refresh_icons()
        self._tab_bar.blockSignals(False)
        self._updating_tab_bar = False
        self._sync_tab_bar_index(self._vm.active_index)

    def _install_close_button(self, index: int) -> None:
        btn = _CloseTabButton(self._tab_bar)
        # H16: tab index is no longer cached on the button — the slot
        # resolves it via ``tabAt`` on every click.
        btn.clicked_signal.connect(self._on_tab_close_requested)
        btn.installEventFilter(self)
        self._tab_bar.setTabButton(
            index, QTabBar.ButtonPosition.RightSide, btn,
        )
        self._close_buttons[index] = btn

    def _sync_tab_bar_index(self, index: int) -> None:
        if 0 <= index < self._tab_bar.count() and self._tab_bar.currentIndex() != index:
            self._tab_bar.setCurrentIndex(index)

    def _on_tab_selected(self, index: int) -> None:
        if self._updating_tab_bar:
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
        self._close_buttons = {
            index: self._tab_bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
            for index in range(self._tab_bar.count())
        }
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
        if index < 0 or index >= self._tab_bar.count():
            return
        if self._tab_bar.currentIndex() != index:
            self._sync_tab_bar_index(index)

    def _on_add_clicked(self) -> None:
        self.add_requested.emit()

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
        * Folder and copy actions only apply to local paths.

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

        if isinstance(path, str) and tab.kind == "local":
            show = QAction("Show repo folder", self)
            show.triggered.connect(
                lambda checked=False, p=path: self.show_folder_requested.emit(p),
            )
            actions.append(show)

            copy = QAction("Copy repo path", self)
            copy.triggered.connect(
                lambda checked=False, p=path: self.copy_path_requested.emit(p),
            )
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


__all__ = ["RepoBarWidget", "globe_icon"]
