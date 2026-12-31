"""Compact controls shared by the staging lists, commit details and draft editor."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyleOptionButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from src.ui.icons import toolbar_icon
from src.ui.widgets.button_motion import ButtonMotion
from src.utils.theme import Theme, current_theme, watch_theme


def panel_button(name: str, *, text: str = "") -> QToolButton:
    button = QToolButton()
    button.setProperty("panelButton", True)
    button.setToolTip(name)
    button.setAccessibleName(name)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    button.setIconSize(QSize(16, 16))
    if text:
        button.setText(text)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        button.setFixedHeight(28)
    else:
        button.setFixedSize(28, 28)
    ButtonMotion(button)
    return button


def set_chevron(button: QToolButton) -> None:
    glyph = "expand" if button.isChecked() else "collapsed"
    button.setIcon(toolbar_icon(glyph, color=current_theme().text_dim))


class PanelSplitterWidget(QSplitter):
    """Remember user adjustments independently of automatic fits and collapsed sections."""

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Vertical)
        self.setChildrenCollapsible(False)
        self.manual_sizes: list[int] | None = None
        self.splitterMoved.connect(self._remember_sizes)

    def _remember_sizes(self) -> None:
        if self.handle(1).isEnabled():
            self.manual_sizes = self.sizes()

    def restore_sizes(self, sizes: list[int]) -> None:
        if len(sizes) == self.count() and all(size > 0 for size in sizes):
            self.manual_sizes = sizes
            self.setSizes(sizes)


class CommitBarWidget(QWidget):
    """Same branch placement for the working copy and a selected revision."""

    def __init__(self, title: str, *actions: QToolButton) -> None:
        super().__init__()
        self.setObjectName("changesBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 7, 8)
        layout.setSpacing(3)
        self.title = QLabel(title)
        self.title.setObjectName("changesTitle")
        layout.addWidget(self.title)
        layout.addSpacing(5)
        self._icon = QLabel()
        self.branch = QLabel()
        self.branch.setObjectName("changesBranch")
        self.branch.setTextFormat(Qt.TextFormat.PlainText)
        self.branch.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self._icon)
        layout.addWidget(self.branch, 1)
        for action in actions:
            layout.addWidget(action)
        self._caption = ""
        self.branch.installEventFilter(self)
        self._apply_theme(current_theme())
        watch_theme(self._apply_theme)

    def _apply_theme(self, theme: Theme) -> None:
        self._icon.setPixmap(toolbar_icon("branch", color=theme.link).pixmap(15, 15))

    def set_branch(self, name: str, *, certain: bool = True) -> None:
        self._caption = name if certain else f"≈ {name}"
        self.branch.setToolTip(name if certain else f"Reconstructed branch: {name}")
        self.branch.setAccessibleName(self.branch.toolTip())
        self._icon.setVisible(bool(name))
        self._fit_branch()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.branch and event.type() == QEvent.Type.Resize:
            self._fit_branch()
        return super().eventFilter(watched, event)

    def _fit_branch(self) -> None:
        self.branch.setText(self.branch.fontMetrics().elidedText(
            self._caption, Qt.TextElideMode.ElideMiddle, self.branch.width(),
        ))


class ChangeHeaderWidget(QWidget):
    """Keep the group action available when a narrow panel needs two lines."""

    def __init__(self, title: str, verb: str | None, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("changeHeader")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.expander = panel_button(title, text=title)
        self.expander.setCheckable(True)
        self.expander.setChecked(True)
        self.expander.setIconSize(QSize(13, 13))
        self.expander.toggled.connect(self._sync_chevron)
        self.count = QLabel("0")
        self.count.setObjectName("groupSize")
        self.count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count.setMinimumWidth(19)
        self.count.setFixedHeight(19)
        self.stats = QLabel()
        self.stats.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        group = title.lower().removesuffix(" files")
        self.stats.setToolTip(f"Lines added and removed in {group} files")

        title_row = QHBoxLayout()
        title_row.setSpacing(3)
        title_row.addWidget(self.expander)
        title_row.addWidget(self.count)
        self._wrapped = False
        layout = QGridLayout(self)
        layout.setContentsMargins(8, 4, 9, 4)
        layout.setHorizontalSpacing(4)
        layout.setVerticalSpacing(1)
        layout.addLayout(title_row, 0, 0)
        layout.addWidget(self.stats, 0, 1, Qt.AlignmentFlag.AlignLeft)
        layout.setColumnStretch(1, 1)
        self.action = None
        if verb:
            self.action = panel_button(verb, text=verb)
            self.action.setObjectName("stageGroup")
            self.action.setIconSize(QSize(14, 14))
            self.action.setEnabled(False)
            layout.addWidget(self.action, 0, 2)
        self._totals: tuple[int, int] | None = (0, 0)
        self.stats.hide()

    def with_list(self, view: QWidget) -> QWidget:
        """Keep the header and its list together on one side of a splitter."""
        section = QWidget()
        column = QVBoxLayout(section)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        # A collapsed group should occupy just its (possibly wrapped) header.
        column.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        column.addWidget(self)
        column.addWidget(view, 1)
        self.expander.toggled.connect(view.setVisible)
        return section

    def _sync_chevron(self) -> None:
        set_chevron(self.expander)

    def set_count(self, value: int) -> None:
        self.count.setText(str(value))
        label = f"{self.expander.text()} ({value})"
        self.expander.setAccessibleName(label)
        self.expander.setToolTip(label)

    def set_totals(self, counts: tuple[int, int] | None) -> None:
        self._totals = counts
        self.stats.setVisible(counts != (0, 0))
        if counts is None:
            self.stats.setText("—")
            return
        theme = current_theme()
        added, removed = counts
        self.stats.setText(
            f'<span style="color: {theme.diff_added_text.lower()}">+{added}</span>&nbsp;'
            f'<span style="color: {theme.diff_removed_text.lower()}">−{removed}</span>'
        )

    def apply_theme(self, theme: Theme, glyph: str = "") -> None:
        self._sync_chevron()
        self.set_totals(self._totals)
        if self.action is not None:
            self.action.setIcon(toolbar_icon(glyph, color=theme.link))

    def _fit_row(self, gap: int) -> int:
        # Reserve the text before reducing icon sizes or hiding the action icon.
        title = self.expander.fontMetrics().horizontalAdvance(self.expander.text()) + 25
        count = max(19, self.count.sizeHint().width()) + 3
        icon = 13
        action = 0
        if self.action is not None:
            text = self.action.fontMetrics().horizontalAdvance(self.action.text())
            room = self.width() - title - count - gap - 4
            if room < text + 20:
                icon = 8
                title -= 5
                room += 5
            style = Qt.ToolButtonStyle
            if room >= text + 26:
                desired, width = style.ToolButtonTextBesideIcon, text + 26
            elif room >= text + 20:
                desired, width = style.ToolButtonTextOnly, text + 20
            else:
                desired, width = style.ToolButtonIconOnly, 28
            if self.action.toolButtonStyle() != desired:
                self.action.setToolButtonStyle(desired)
            if self.action.minimumWidth() != width:
                self.action.setFixedWidth(width)
            action = width + gap
        if self.expander.iconSize().width() != icon:
            self.expander.setIconSize(QSize(icon, icon))
        if self.expander.minimumWidth() != title:
            self.expander.setFixedWidth(title)
        return title + count + action

    def event(self, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.Show, QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            layout = self.layout()
            gap = layout.horizontalSpacing()
            row = self._fit_row(gap)
            spare = max(4, self.width() - row)
            left = min(8, spare // 2)
            right = min(9, spare - left)
            available = self.width() - left - right - row
            wrap = not self.stats.isHidden() and self.stats.sizeHint().width() + gap > available
            if self._wrapped != wrap:
                # The second row spans the action column too. Long totals must
                # not compete with the button or expand the splitter pane.
                self._wrapped = wrap
                layout.removeWidget(self.stats)
                if wrap:
                    layout.addWidget(self.stats, 1, 0, 1, 3, Qt.AlignmentFlag.AlignLeft)
                else:
                    layout.addWidget(self.stats, 0, 1, Qt.AlignmentFlag.AlignLeft)
            vertical = 1 if wrap else 4
            layout.setContentsMargins(left, vertical, right, vertical)
        return super().event(event)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        hint.setWidth(200)
        return hint


class CommitButtonWidget(QPushButton):
    """Centre the primary action and show the actual shortcut when it fits."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("commitChanges")
        self.setProperty("role", "primary")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(36)
        self._hint = QLabel(self)
        self._hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        ButtonMotion(self)

    def set_sequence(self, sequence: QKeySequence) -> None:
        text = sequence.toString(QKeySequence.SequenceFormat.NativeText)
        self._hint.setText(text.replace("+Return", " ↵"))
        self._fit_hint()

    def set_caption(self, text: str) -> None:
        if self.text() != text:
            self.setText(text)
            self._fit_hint()

    def initStyleOption(self, option: QStyleOptionButton) -> None:  # noqa: N802
        super().initStyleOption(option)
        # Keep the complete action in the tooltip and accessible button text.
        width = self.width() - self.iconSize().width() - 24
        option.text = self.fontMetrics().elidedText(option.text, Qt.TextElideMode.ElideRight, width)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_hint()

    def _fit_hint(self) -> None:
        width = self._hint.sizeHint().width()
        self._hint.setGeometry(self.width() - width - 12, 0, width, self.height())
        self._hint.setVisible(self.width() >= self.sizeHint().width() + 2 * (width + 6))
        self.setToolTip(f"{self.text()}  {self._hint.text()}".strip())
