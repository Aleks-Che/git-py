"""Centred Git commands with a separate, right-aligned search field."""
from __future__ import annotations

import re

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import QAction, QColor, QKeySequence, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QStyle,
    QStyleOptionToolButton,
    QToolBar,
    QToolButton,
    QWidget,
)

from src.ui.icons import spinner_icon, toolbar_icon
from src.ui.widgets.search_bar import SearchBar
from src.utils.theme import Theme, current_theme

_GROUPS = (
    ("Edit", (("undo", "Undo"), ("redo", "Redo"))),
    ("Remote", (("fetch", "Fetch"), ("pull", "Pull"), ("push", "Push"))),
    ("Stash", (("stash_push", "Stash"), ("stash_pop", "Pop"))),
)


class _ButtonMotion(QObject):
    """Animate only the painting of a toolbar-owned button, keeping its hit area fixed."""

    def __init__(self, button: QToolButton):
        super().__init__(button)
        self._button = button
        self._hover = self._animation(150)
        self._press = self._animation(75)
        button.installEventFilter(self)
        button.pressed.connect(self._press_in)
        button.released.connect(self._release)
        self._press.finished.connect(self._release)

    def _animation(self, duration: int) -> QVariantAnimation:
        animation = QVariantAnimation(self)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setDuration(duration)
        animation.setEasingCurve(QEasingCurve.Type.InOutQuad)
        animation.valueChanged.connect(self._button.update)
        return animation

    def _transition(self, animation: QVariantAnimation, active: bool) -> None:
        direction = QAbstractAnimation.Direction
        animation.setDirection(direction.Forward if active else direction.Backward)
        target = animation.duration() if active else 0
        if animation.currentTime() == target:
            return
        hint = QStyle.StyleHint.SH_Widget_Animation_Duration
        if not self._button.style().styleHint(hint, None, self._button):
            animation.setCurrentTime(target)
        elif animation.state() != QAbstractAnimation.State.Running:
            animation.start()

    def _press_in(self) -> None:
        self._transition(self._press, True)

    def _release(self) -> None:
        # A quick tap can finish between two frames. Complete the visual press
        # even then, without delaying the QAction or triggering it ourselves.
        if not self._button.isDown() and self._press.state() == QAbstractAnimation.State.Stopped:
            self._transition(self._press, False)

    def eventFilter(self, button, event) -> bool:  # noqa: N802
        kind = event.type()
        disabled = kind == QEvent.Type.EnabledChange and not button.isEnabled()
        if kind == QEvent.Type.Hide or disabled:
            for animation in (self._hover, self._press):
                animation.stop()
                animation.setCurrentTime(0)
        elif not button.isEnabled():
            return False
        elif kind in (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.EnabledChange):
            self._transition(self._hover, button.underMouse())
        elif kind == QEvent.Type.MouseButtonRelease:
            # A release outside the hit area can skip QAbstractButton.released.
            if event.button() == Qt.MouseButton.LeftButton and not button.rect().contains(
                event.position().toPoint()
            ):
                self._transition(self._press, False)
                self._transition(self._hover, False)
        elif kind == QEvent.Type.Paint:
            self._paint(button)
            return True
        return False

    def _paint(self, button: QToolButton) -> None:
        option = QStyleOptionToolButton()
        button.initStyleOption(option)
        # Qt's instantaneous hover/pressed styles would flash through a fade.
        state = QStyle.StateFlag
        option.state &= ~(state.State_MouseOver | state.State_Sunken)
        with QPainter(button) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            self._draw_feedback(painter, self._hover.currentValue(), self._press.currentValue())
            button.style().drawComplexControl(
                QStyle.ComplexControl.CC_ToolButton, option, painter, button,
            )

    def _draw_feedback(self, painter: QPainter, hover: float, press: float) -> None:
        if not (hover or press):
            return
        button = self._button
        theme = current_theme()
        fill = {
            "fetch": theme.bg_info, "pull": theme.bg_info, "push": theme.bg_added,
            "stash_push": theme.stash_hover, "stash_pop": theme.stash_hover,
        }.get(button.property("gitAction"), theme.bg_hover)
        opacity = 1 - (1 - hover) * (1 - press)
        inset = 0.5 + 2 * (1 - opacity) + 1.5 * press
        rect = QRectF(button.rect()).adjusted(inset, inset, -inset, -inset)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(opacity)
        painter.setPen(QPen(QColor(theme.border), 1))
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(rect, 6, 6)
        if press:
            painter.setOpacity(0.14 * press)
            painter.setBrush(button.palette().buttonText())
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 6, 6)
            scale = 1 - 0.05 * press
            painter.translate(
                button.width() * (1 - scale) / 2, button.height() * (1 - scale) / 2 + press,
            )
            painter.scale(scale, scale)
        painter.setOpacity(1)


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
                _ButtonMotion(button)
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
