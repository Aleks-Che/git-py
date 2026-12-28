"""Centred Git commands with a separate, right-aligned search field."""
from __future__ import annotations

import re

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QToolBar,
    QToolButton,
    QWidget,
)

from src.ui.icons import spinner_icon, toolbar_icon
from src.ui.widgets.button_motion import ButtonMotion
from src.ui.widgets.search_bar import SearchBar
from src.utils.theme import Theme, current_theme

_GROUPS = (
    ("Edit", (("undo", "Undo"), ("redo", "Redo"))),
    ("Remote", (("fetch", "Fetch"), ("pull", "Pull"), ("push", "Push"))),
    ("Stash", (("stash_push", "Stash"), ("stash_pop", "Pop"))),
)


class GitToolbarPanel(QWidget):
    """Keep button positions independent of search contents and remote names."""

    def __init__(self, actions: dict[str, QAction], search: SearchBar, parent: QWidget):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._actions = actions
        self._strip = QWidget(self)
        self._layout = QHBoxLayout(self._strip)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(10)
        self.groups: dict[str, QToolBar] = {}
        self.buttons: dict[str, QToolButton] = {}
        self._badges: dict[str, QLabel] = {}
        for title, commands in _GROUPS:
            if self.groups:
                divider = QFrame(self._strip)
                divider.setObjectName("git-group-divider")
                divider.setFixedSize(1, 30)
                self._layout.addWidget(divider)
            bar = QToolBar(title, self._strip)
            bar.setObjectName(f"{title.lower()}-toolbar")
            bar.setProperty("gitGroup", True)
            bar.setMovable(False)
            bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            bar.setIconSize(QSize(22, 22))
            self._layout.addWidget(bar)
            self.groups[title] = bar
            for key, label in commands:
                action = actions[key]
                action.setIconText(label)
                bar.addAction(action)
                button = bar.widgetForAction(action)
                button.setProperty("gitAction", key)
                button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                ButtonMotion(button)
                self.buttons[key] = button
                if key in ("pull", "push"):
                    badge = QLabel(button)
                    badge.setProperty("gitCount", key)
                    badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                    badge.hide()
                    self._badges[key] = badge

        self._search = search
        search.setParent(self)
        search.setObjectName("commitSearch")
        self.search_icon = search.addAction(
            toolbar_icon("search"), QLineEdit.ActionPosition.LeadingPosition,
        )
        self._spinner = QTimer(self)
        self._spinner.setInterval(75)
        self._spinner.timeout.connect(self._tick)
        self._spinning: QToolButton | None = None
        self._angle = 0
        self.set_remote_state(False, None, None)
        self.refresh_icons(current_theme())
        self._place_controls()

    def refresh_icons(self, theme: Theme) -> None:
        colors = {
            "fetch": theme.link, "pull": theme.link, "push": theme.success,
            "stash_push": theme.stash_text, "stash_pop": theme.stash_text,
        }
        for key, action in self._actions.items():
            icon = "publish" if key == "push" and action.iconText() == "Publish…" else key
            action.setIcon(toolbar_icon(icon, color=colors.get(key)))
            if key not in self._badges:
                self._update_tip(key)
        self.search_icon.setIcon(toolbar_icon("search"))
        self._search.refresh_icon()

    def _update_tip(self, key: str, count: int | None = None) -> None:
        action = self._actions[key]
        text = re.sub(r"&(.)", r"\1", action.text())
        shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        tip = f"{text} ({shortcut})" if shortcut else text
        if count:
            direction = "incoming" if key == "pull" else "outgoing"
            tip += f" · {count} {direction}"
        action.setToolTip(tip)
        action.setStatusTip(tip)
        self.buttons[key].setAccessibleName(text)
        self.buttons[key].setAccessibleDescription(tip)

    def set_remote_state(
        self, publish: bool, incoming: int | None, outgoing: int | None,
    ) -> None:
        push = self._actions["push"]
        label = "Publish…" if publish else "Push"
        if push.iconText() != label:
            push.setIconText(label)
            icon = "publish" if publish else "push"
            push.setIcon(toolbar_icon(icon, color=current_theme().success))
        self._update_tip("fetch")
        for key, count in (("pull", incoming), ("push", outgoing)):
            self._update_tip(key, count)
            badge = self._badges[key]
            badge.setText("99+" if count and count > 99 else str(count or ""))
            badge.setVisible(bool(count))
            self._place_badge(key)

    def _place_badge(self, key: str) -> None:
        badge = self._badges[key]
        width = max(15, badge.fontMetrics().horizontalAdvance(badge.text()) + 4)
        badge.setGeometry(self.buttons[key].width() - width, 0, width, 15)

    def set_progress(self, operation: str | None) -> None:
        button = self.buttons.get(operation) if operation else None
        if button is self._spinning:
            return
        if self._spinning is not None:
            self._spinner.stop()
            self._spinning.setIcon(self._spinning.defaultAction().icon())
        self._spinning = button
        if button is not None:
            self._tick()
            self._spinner.start()

    def _tick(self) -> None:
        self._angle = (self._angle - 30) % 360
        self._spinning.setIcon(spinner_icon(self._angle))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place_controls()

    def _place_controls(self) -> None:
        # Reserve the wider Publish label even while Push is shown. Neither
        # switching repositories nor updating counts should move the buttons.
        width = self.width()
        if width < 380:
            gap, reduction = 3, 14
        elif width < 1020:
            gap, reduction = 5, 10
        else:
            gap, reduction = 10, 0
        self._layout.setSpacing(gap)
        for key, button in self.buttons.items():
            base = 48 if key in ("undo", "redo") else 62
            caption = "Publish…" if key == "push" else button.text()
            minimum = button.fontMetrics().horizontalAdvance(caption) + 8
            if key in self._badges:
                minimum = max(54, minimum)  # Keep a 99+ badge clear of the arrow.
            button.setFixedSize(max(minimum, base - reduction), 48)
        for key in self._badges:
            self._place_badge(key)
        # A toolbar caches its old hint until Qt delivers LayoutRequest. Use
        # the new widths in this resize pass, including the first one after zoom.
        for group in self.groups.values():
            buttons = [group.widgetForAction(a) for a in group.actions()]
            group.setFixedSize(sum(b.width() for b in buttons) + len(buttons) - 1, 48)
        self._layout.activate()
        size = self._layout.sizeHint()
        left = (width - size.width()) // 2
        self._strip.setGeometry(left, 4, size.width(), size.height())
        # Centre against the entire window, not the space left of the search.
        wrap = left < 260 + 16
        available = width - 16 if wrap else left - 16
        search_width = min(398, max(1, available))
        self._search.setFixedSize(search_width, 30)
        y = size.height() + 8 if wrap else 4 + (size.height() - self._search.height()) // 2
        self._search.move(width - search_width - 8, y)
        self.setFixedHeight(size.height() + 8 + (34 if wrap else 0))
