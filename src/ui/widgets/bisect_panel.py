"""Manual revision testing in the right sidebar. The view model owns the session."""
from __future__ import annotations

from html import escape
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.utils.theme import Theme, current_theme, watch_theme

if TYPE_CHECKING:
    from src.core.bisect import BisectPlan, BisectState
    from src.viewmodels.bisect_viewmodel import BisectViewModel

_VERDICTS = {
    "good": ("success", "This checkout works."),
    "bad": ("danger", "The problem occurs in this checkout."),
    "skip": ("warning", "Cannot test this checkout. Skipping may leave several candidates."),
}


def _label(text: str = "", *, wrap: bool = True) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(wrap)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _button(text: str, action) -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setStyleSheet("QPushButton { min-width: 0; padding: 5px 9px; }")
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(action)
    return button


def _origin(plan: BisectPlan) -> str:
    return f"{plan.branch or 'Detached HEAD'}   {plan.original_sha}"


class ReviewBisectDialog(QDialog):
    """Confirm a pinned plan or the exact saved session to restore."""

    def __init__(self, plan: BisectPlan, parent=None, *, reset: BisectState | None = None):
        super().__init__(parent)
        self.resize(520, 325)
        layout = QVBoxLayout(self)
        layout.setSpacing(9)
        if reset is not None:
            action = "Reset bisect"
            description = (
                "End this bisect and return to the original checkout. "
                "Reset clears the answer log. Undo cannot restore it."
            )
            details = [f"Return to\n{_origin(plan)}", f"Current HEAD\n{reset.current_sha}"]
            if reset.result_sha:
                details.append(f"First bad commit\n{reset.result_sha}")
            elif reset.candidates:
                details.append(f"Possible first bad commits ({len(reset.candidates)})\n"
                               + "\n".join(reset.candidates))
        else:
            action = "Start bisect"
            description = (
                "Git may change HEAD and the files in this working tree. Test each checkout "
                "yourself. Good, Bad and Skip can move to another commit. "
                "Undo cannot change your answers. Use Reset to return to the original checkout."
            )
            details = [
                f"Good\n{plan.good_sha}\n{plan.good_subject}",
                f"Bad\n{plan.bad_sha}\n{plan.bad_subject}",
                f"Return to after Reset\n{_origin(plan)}",
            ]
        self.setWindowTitle(f"{action}?")
        self._description = _label(description)
        layout.addWidget(self._description)
        self._details = QPlainTextEdit()
        self._details.setReadOnly(True)
        self._details.setTabChangesFocus(True)
        self._details.setAccessibleName("Bisect revisions")
        self._details.setPlainText("\n\n".join(details))
        layout.addWidget(self._details, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._confirm = buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
        self._confirm.setAutoDefault(False)
        self._cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self._cancel.setDefault(True)
        self._cancel.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class BisectPanel(QWidget):
    """Keep the commit being tested separate from the selected log entry."""

    close_requested = Signal()
    refresh_requested = Signal()
    worktrees_requested = Signal()
    show_commit_requested = Signal(str)

    def __init__(self, vm: BisectViewModel, parent=None):
        super().__init__(parent)
        self._vm = vm
        self.setObjectName("bisectPanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        top = QHBoxLayout()
        title = QLabel("Bisect")
        title.setStyleSheet("font-size: 15px; font-weight: 600;")
        top.addWidget(title)
        top.addStretch()
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedSize(40, 6)
        self._progress.setAccessibleName("Bisect operation in progress")
        top.addWidget(self._progress)
        self._refresh = _button("Refresh", self.refresh_requested.emit)
        self._close = _button("Close", self.close_requested.emit)
        self._close.setToolTip("Hide this panel. An active bisect continues until Reset.")
        top.addWidget(self._refresh)
        top.addWidget(self._close)
        layout.addLayout(top)

        # Long Git diagnostics can scroll without hiding Refresh, Close or Reset.
        self._scroll = QScrollArea()
        self._scroll.setObjectName("bisectScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("bisectBody")
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(7)
        self._status = _label()
        self._status.setProperty("role", "warning")
        body.addWidget(self._status)
        self._worktrees = _button("Open Worktrees…", self.worktrees_requested.emit)
        self._worktrees.setToolTip("Create a clean worktree for testing, then open it in a tab.")
        body.addWidget(self._worktrees)
        self._setup = self._create_setup()
        body.addWidget(self._setup)
        self._testing = self._create_testing()
        body.addWidget(self._testing)
        self._timeline = self._create_timeline()
        body.addWidget(self._timeline, 1)
        self._spacer = QWidget()
        body.addWidget(self._spacer, 1)
        self._scroll.setWidget(content)
        layout.addWidget(self._scroll, 1)
        footer = QHBoxLayout()
        self._return = _label(wrap=False)
        self._reset = _button("Reset bisect…", self._reset_session)
        footer.addWidget(self._return, 1)
        footer.addWidget(self._reset)
        layout.addLayout(footer)
        self._armed = False
        self._answer_pause = QTimer(self)
        self._answer_pause.setSingleShot(True)
        self._answer_pause.timeout.connect(self._sync_controls)
        vm.state_changed.connect(self._sync)
        watch_theme(self._apply_theme)
        self._sync()

    def _apply_theme(self, theme: Theme) -> None:
        for i in range(self._log.topLevelItemCount()):
            item = self._log.topLevelItem(i)
            role = item.data(0, Qt.ItemDataRole.UserRole + 1)
            if role:
                item.setForeground(0, QColor(getattr(theme, role)))

    def _create_setup(self) -> QWidget:
        panel = QWidget()
        form = QVBoxLayout(panel)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)
        form.addWidget(_label(
            "Find the first commit that introduced a problem. Choose two revisions to begin.",
        ))
        self._good_input = QLineEdit()
        self._bad_input = QLineEdit()
        for field, text, hint in (
            (self._good_input, "Good   ·   Known to work", "Branch, SHA or HEAD~10"),
            (self._bad_input, "Bad   ·   Known to fail", "Branch, SHA or HEAD"),
        ):
            label = QLabel(text)
            label.setBuddy(field)
            field.setPlaceholderText(hint)
            field.textChanged.connect(self._edit_bounds)
            field.returnPressed.connect(self._vm.prepare)
            form.addWidget(label)
            form.addWidget(field)
        row = QHBoxLayout()
        self._check = _button("Check range", self._vm.prepare)
        self._start = _button("Start bisect…", self._start_session)
        self._start.setProperty("role", "primary")
        row.addWidget(self._check, 1)
        row.addWidget(self._start, 1)
        form.addLayout(row)
        return panel

    def _create_testing(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self._step = _label()
        self._step.setStyleSheet("font-size: 14px; font-weight: 600;")
        self._current = _label()
        self._instruction = _label()
        layout.addWidget(self._step)
        layout.addWidget(self._current)
        layout.addWidget(self._instruction)
        buttons = QHBoxLayout()
        self._good = _button("Good", lambda: self._mark("good"))
        self._bad = _button("Bad", lambda: self._mark("bad"))
        self._skip = _button("Skip", lambda: self._mark("skip"))
        self._verdicts = (self._good, self._bad, self._skip)
        for button, (color, tip) in zip(self._verdicts, _VERDICTS.values(), strict=True):
            button.setProperty("role", color)
            button.setToolTip(tip)
            button.pressed.connect(self._arm)
            buttons.addWidget(button, 1)
        layout.addLayout(buttons)
        self._bounds = _label()
        layout.addWidget(self._bounds)
        return panel

    def _create_timeline(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self._log_title = _label()
        self._log_title.setStyleSheet("font-weight: 600;")
        layout.addWidget(self._log_title)
        self._log = QTreeWidget()
        self._log.setColumnCount(2)
        self._log.setHeaderHidden(True)
        self._log.setRootIsDecorated(False)
        self._log.setUniformRowHeights(True)
        self._log.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._log.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._log.setMinimumHeight(65)
        self._log.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        width = self._log.fontMetrics().horizontalAdvance("Candidate") + 12
        self._log.setColumnWidth(0, max(80, width))
        self._log.setStyleSheet("QTreeWidget::item { padding: 3px 1px; }")
        self._log.setAccessibleName("Bisect revisions and answer log")
        self._log.itemSelectionChanged.connect(self._sync_selection)
        self._log.itemActivated.connect(self._show_selected)
        layout.addWidget(self._log, 1)
        actions = QHBoxLayout()
        self._show = _button("Show in graph", self._show_selected)
        self._copy = _button("Copy SHA", self._copy_selected)
        actions.addWidget(self._show, 1)
        actions.addWidget(self._copy, 1)
        layout.addLayout(actions)
        return panel

    def _edit_bounds(self) -> None:
        self._vm.set_bounds(self._good_input.text(), self._bad_input.text())

    def _start_session(self) -> None:
        if not self._vm.can_start:
            return
        plan = self._vm.plan
        review = ReviewBisectDialog(plan, self)
        result = review.exec()
        review.deleteLater()
        if result == QDialog.DialogCode.Accepted:
            self._vm.start(plan)

    def _reset_session(self) -> None:
        if not self._vm.can_reset:
            return
        state = self._vm.state
        review = ReviewBisectDialog(state.plan, self, reset=state)
        result = review.exec()
        review.deleteLater()
        if result == QDialog.DialogCode.Accepted:
            self._vm.reset(state)

    def _arm(self) -> None:
        self._armed = True

    def _mark(self, verdict: str) -> None:
        if not self._armed or self._answer_pause.isActive() or not self._vm.can_mark:
            return
        self._armed = False
        state = self._vm.state
        # A quick checkout can finish before the second press of a double click.
        self._answer_pause.start(QApplication.doubleClickInterval())
        self._sync_controls()
        self._vm.mark(verdict, state)

    def _selected_sha(self) -> str:
        items = self._log.selectedItems()
        if not items or self._vm.busy or not self._vm.active:
            return ""
        return items[0].data(0, Qt.ItemDataRole.UserRole)

    def _show_selected(self) -> None:
        if sha := self._selected_sha():
            self.show_commit_requested.emit(sha)

    def _copy_selected(self) -> None:
        if sha := self._selected_sha():
            QApplication.clipboard().setText(sha)

    def _sync_selection(self) -> None:
        sha = self._selected_sha()
        for button in (self._show, self._copy):
            button.setEnabled(bool(sha))
            button.setToolTip(sha or "Select a revision in the list.")

    def _sync_controls(self) -> None:
        vm = self._vm
        self._progress.setVisible(vm.active and vm.busy)
        self._refresh.setEnabled(vm.active and not vm.busy)
        self._close.setEnabled(not vm.busy or vm.loading)
        self._worktrees.setEnabled(vm.active and not vm.busy)
        self._check.setEnabled(vm.can_prepare)
        self._start.setEnabled(vm.can_start)
        self._reset.setEnabled(vm.can_reset)
        for field in (self._good_input, self._bad_input):
            field.setEnabled(vm.active and (not vm.busy or vm.loading))
        for button in self._verdicts:
            button.setEnabled(vm.can_mark and not self._answer_pause.isActive())
        self._log.setEnabled(vm.active and not vm.busy)
        self._sync_selection()

    def _sync(self) -> None:
        # A state change between press and release cancels the gesture.
        self._armed = False
        vm = self._vm
        error = vm.session_error
        state = None if error else vm.state
        plan = state.plan if state else vm.plan
        setup = not state and not error
        self._setup.setVisible(setup)
        self._testing.setVisible(bool(state))
        self._return.setVisible(bool(state))
        self._reset.setVisible(bool(state))
        self._worktrees.setVisible(setup and vm.dirty)
        for field, text in ((self._good_input, vm.good), (self._bad_input, vm.bad)):
            if field.text() != text:
                with QSignalBlocker(field):
                    field.setText(text)
                    field.setCursorPosition(0)
            field.setToolTip(escape(text))
        if error:
            status = f"{error}\nCheck the Git session externally, then refresh."
            plan = None
        else:
            status = vm.blocked_reason or vm.error
        self._status.setText(status)
        self._status.setVisible(bool(status))
        if state:
            self._sync_step(state)
        self._sync_log(plan, state)
        self._sync_controls()

    def _sync_step(self, state: BisectState) -> None:
        plan = state.plan
        if state.candidates:
            title = f"{len(state.candidates)} possible first bad commits"
            sha, subject = state.current_sha, state.current_subject
            instruction = "Skipped revisions left the result uncertain. Select a candidate below."
        elif state.result_sha:
            title = "First bad commit"
            sha, subject = state.result_sha, state.result_subject
            instruction = f"HEAD is at {state.current_sha[:10]}. Reset to return to your checkout."
        else:
            title = f"Step {len(state.answers) + 1}"
            if state.remaining >= 0:
                title += f"   ·   {state.remaining} untested"
            sha, subject = state.current_sha, state.current_subject
            instruction = "Test this checkout manually, then mark the result."
        self._step.setText(title)
        prefix = "HEAD  " if state.candidates else ""
        brief = subject if len(subject) <= 68 else subject[:67] + "…"
        self._current.setText(f"{prefix}{sha[:12]}   {brief}")
        self._current.setToolTip(escape(f"{sha}\n{subject}"))
        self._instruction.setText(instruction)
        for button in self._verdicts:
            button.setVisible(not (state.result_sha or state.candidates))
        self._bounds.setText(f"Good {plan.good_sha[:9]}   ·   Bad {plan.bad_sha[:9]}")
        self._bounds.setToolTip(f"Good   {plan.good_sha}\nBad   {plan.bad_sha}")
        self._return.setText(f"Return to {plan.branch or plan.original_sha[:10]}")
        self._return.setToolTip(escape(_origin(plan)))

    def _sync_log(self, plan: BisectPlan | None, state: BisectState | None) -> None:
        self._timeline.setVisible(bool(plan))
        self._spacer.setVisible(not plan)
        if not plan:
            self._log.clear()
            return
        self._log_title.setText(
            f"Answer log ({len(state.answers)})" if state else "Checked revisions",
        )
        rows = []
        if state:
            subjects = dict(zip(
                (sha for sha, _ in state.answers), state.answer_subjects, strict=False,
            ))
            subjects[plan.bad_sha] = plan.bad_subject
            subjects[state.current_sha] = state.current_subject
            if state.result_sha:
                rows.append(("First bad", state.result_sha, state.result_subject, "bad"))
            for sha in state.candidates:
                rows.append(("Candidate", sha, subjects.get(sha, ""), "skip"))
            if state.current_sha != state.result_sha:
                rows.append(("HEAD", state.current_sha, state.current_subject, ""))
            for i, (sha, verdict) in reversed(list(enumerate(state.answers, 1))):
                rows.append((f"{i}   {verdict.title()}", sha, subjects.get(sha, ""), verdict))
        rows.extend((
            ("Good start", plan.good_sha, plan.good_subject, "good"),
            ("Bad start", plan.bad_sha, plan.bad_subject, "bad"),
        ))
        if self._log.topLevelItemCount() == len(rows) and all(
            self._log.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole) == row[1]
            and self._log.topLevelItem(i).text(0) == row[0] for i, row in enumerate(rows)
        ):
            return
        with QSignalBlocker(self._log):
            self._log.clear()
            for label, sha, subject, verdict in rows:
                item = QTreeWidgetItem(self._log, [label, f"{sha[:10]}   {subject}"])
                item.setData(0, Qt.ItemDataRole.UserRole, sha)
                if verdict:
                    role = _VERDICTS[verdict][0]
                    item.setData(0, Qt.ItemDataRole.UserRole + 1, role)
                    item.setForeground(0, QColor(getattr(current_theme(), role)))
                tip = escape(f"{sha}\n{subject}".strip())
                item.setToolTip(0, tip)
                item.setToolTip(1, tip)
            if not state or not state.candidates:
                self._log.setCurrentItem(self._log.topLevelItem(0))
            self._log.scrollToTop()
