"""Shared hover and press feedback for toolbar buttons."""
from __future__ import annotations

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QRectF,
    Qt,
    QVariantAnimation,
)
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QStyle, QStyleOptionToolButton, QToolButton

from src.utils.theme import current_theme


class ButtonMotion(QObject):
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
            hover = self._hover.currentValue()
            self._draw_feedback(painter, hover, self._press.currentValue())
            control = QStyle.ComplexControl.CC_ToolButton
            button.style().drawComplexControl(control, option, painter, button)
            # A checked button's opaque accent covers the usual hover layer.
            # Fade in its themed hover state over the same button geometry.
            if hover and button.isChecked():
                option.state |= state.State_MouseOver
                painter.setOpacity(hover)
                button.style().drawComplexControl(control, option, painter, button)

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
