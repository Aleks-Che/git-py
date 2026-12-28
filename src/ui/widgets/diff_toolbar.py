"""Icon buttons and responsive grouping for the text diff viewer."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import QBoxLayout, QFrame, QHBoxLayout, QSizePolicy, QToolButton, QWidget

from src.ui.icons import toolbar_icon
from src.ui.widgets.button_motion import ButtonMotion
from src.utils.theme import Theme

_GROUP_SPACING = 10


def diff_button(
    icon: str, name: str, tip: str = "", *, toggle: bool = False, segment: str = "",
) -> QToolButton:
    button = QToolButton()
    button.setProperty("glyph", icon)
    button.setProperty("segment", segment)
    button.setFixedSize(34, 34)
    button.setIconSize(QSize(19, 19))
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
    button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setCheckable(toggle or bool(segment))
    button.setAccessibleName(name)
    button.setToolTip(f"{name} — {tip}" if tip else name)
    button.setAccessibleDescription(button.toolTip())
    ButtonMotion(button)
    return button


def button_row(*controls: QWidget, spacing: int = 0) -> QWidget:
    row = QWidget()
    row.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    for control in controls:
        layout.addWidget(control)
    return row


class DiffToolbarWidget(QWidget):
    """Keep the view options together and wrap file actions with navigation."""

    def __init__(
        self, modes: QWidget, review: QWidget, files: QWidget, navigation: QWidget,
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._options = button_row(modes, review, spacing=_GROUP_SPACING)
        self._files = files
        self._navigation = navigation
        self._divider = QFrame()
        self._nav_divider = QFrame()
        for divider in (self._divider, self._nav_divider):
            divider.setFixedSize(1, 20)
        self._actions = button_row(files, self._nav_divider, navigation, spacing=_GROUP_SPACING)
        self._strip = QHBoxLayout(self)
        self._strip.setContentsMargins(8, 8, 8, 8)
        self._strip.setSpacing(_GROUP_SPACING)
        self._strip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for item in (self._options, self._divider, self._actions):
            self._strip.addWidget(item, 0, Qt.AlignmentFlag.AlignCenter)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # Allow a splitter to shrink a single row to the wider of the two groups.
        size = super().minimumSizeHint()
        margins = self._strip.contentsMargins()
        widest = max(self._options.sizeHint().width(), self._actions.sizeHint().width())
        size.setWidth(widest + margins.left() + margins.right())
        return size

    def event(self, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest, QEvent.Type.Show):
            self._arrange()
        return super().event(event)

    def _arrange(self) -> None:
        # A patch can hide the file actions, editing hides navigation, and
        # a growing change count can need more space without a window resize.
        has_files = not self._files.isHidden()
        self._nav_divider.setVisible(has_files and not self._navigation.isHidden())
        width = self._options.sizeHint().width() + self._actions.sizeHint().width()
        margins = self._strip.contentsMargins()
        width += margins.left() + margins.right() + self._divider.width() + 2 * _GROUP_SPACING
        wrap = self.width() < width
        self._divider.setVisible(not wrap)
        direction = QBoxLayout.Direction
        desired = direction.TopToBottom if wrap else direction.LeftToRight
        # setSpacing() invalidates the layout even if its value is unchanged.
        if self._strip.direction() != desired:
            self._strip.setDirection(desired)
            self._strip.setSpacing(6 if wrap else _GROUP_SPACING)
            self.updateGeometry()

    def apply_theme(self, theme: Theme) -> None:
        for divider in (self._divider, self._nav_divider):
            divider.setStyleSheet(f"background: {theme.border}; border: none;")
        sheet = f"""
            QToolButton {{
                background: transparent;
                border: 1px solid transparent;
                border-radius: 4px;
                padding: 0;
            }}
            QToolButton[segment="left"] {{
                border-color: {theme.border};
                border-top-right-radius: 0;
                border-bottom-right-radius: 0;
            }}
            QToolButton[segment="right"] {{
                border-color: {theme.border};
                border-top-left-radius: 0;
                border-bottom-left-radius: 0;
            }}
            QToolButton:checked {{
                background-color: {theme.accent};
                border-color: {theme.accent};
            }}
            QToolButton:checked:hover {{
                background-color: {theme.accent_hover};
                border-color: {theme.accent_hover};
            }}
            QToolButton:focus {{ border-color: {theme.border_focus}; }}
            QToolButton:checked:focus {{ border-color: {theme.text_on_accent}; }}
            QToolButton:disabled {{ background: transparent; }}
        """
        for button in self.findChildren(QToolButton):
            button.setIcon(toolbar_icon(
                button.property("glyph"), color=theme.text, checked_color=theme.text_on_accent,
            ))
            if button.styleSheet() != sheet:
                button.setStyleSheet(sheet)
