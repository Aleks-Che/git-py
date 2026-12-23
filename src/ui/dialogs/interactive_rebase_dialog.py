"""Edit an ordered, validated interactive rebase without exposing a shell or Git todo file."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import QAbstractTableModel, QMimeData, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.rebase_plan import MAX_REBASE_STEPS, RebasePlan, RebaseStep
from src.utils.config import normalize_config
from src.utils.theme import current_theme
from src.viewmodels.interactive_rebase_viewmodel import InteractiveRebaseViewModel, planned_commits

_ACTIONS = {
    "pick": "Replay this commit with its original message.",
    "reword": "Replay the changes with a new commit message.",
    "drop": "Remove this commit and its changes from the branch.",
    "squash": "Combine with the previous kept commit and append this message.",
    "fixup": "Combine with the previous kept commit and discard this message.",
}
_STEP_MIME = "application/x-git-py-rebase-step"
_PUBLISHED = (
    "Published commits   ·   A remote-tracking branch contains part of this history. "
    "Coordinate with collaborators before rewriting it."
)


def _label(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _warning(text: str) -> QLabel:
    label = _label(text)
    label.setProperty("role", "caution")
    return label


def _button(text: str, action) -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(action)
    return button


def _subject(message: str) -> str:
    return message[:500].partition("\n")[0] or "(empty subject)"


def _preview(plan: RebasePlan) -> str:
    """Summarise the replay groups, preserving full messages in the step editor."""
    lines = []
    for number, commit in enumerate(planned_commits(plan), 1):
        sources = "  +  ".join(f"{s.action} {s.sha[:12]}" for s in commit.steps)
        lines.append(f"{number}.  {sources}")
        message = commit.message.rstrip("\n")
        if len(message) > 1600:
            message = message[:1600] + "… (see full messages in Selected commit)"
        lines.append(message or "(empty message)")
        lines.append("")
    dropped = [s for s in plan.steps if s.action == "drop"]
    if dropped:
        lines.append(f"Dropped ({len(dropped)})")
        lines.extend(f"   {s.sha[:12]}  {_subject(s.message)}" for s in dropped)
    return "\n".join(lines).rstrip()


class _StepDrag(QMimeData):
    """Only accept a step from the exact in-memory plan that started this drag."""

    def __init__(self, plan: RebasePlan, source: int):
        super().__init__()
        self.plan = plan
        self.source = source
        self.setData(_STEP_MIME, plan.steps[source].sha.encode("ascii"))


class _StepModel(QAbstractTableModel):
    HEADERS = ("#", "Action", "Commit", "Message")

    def __init__(self, view_model: InteractiveRebaseViewModel, parent):
        super().__init__(parent)
        self._vm = view_model
        self._steps: tuple[RebaseStep, ...] = ()

    def update_steps(self, steps: tuple[RebaseStep, ...]) -> None:
        previous = self._steps
        if steps is previous:
            return
        if len(steps) != len(previous) or any(
            old.sha != new.sha for old, new in zip(previous, steps, strict=True)
        ):
            self.beginResetModel()
            self._steps = steps
            self.endResetModel()
        else:
            self._steps = steps
            for row, step in enumerate(steps):
                if previous[row] != step:
                    self.dataChanged.emit(self.index(row, 1), self.index(row, 3))

    def rowCount(self, parent=None):  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self._steps)

    def columnCount(self, parent=None):  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._steps):
            return None
        row, column = index.row(), index.column()
        step = self._steps[row]
        message = step.new_message if step.action == "reword" else step.message
        if role == Qt.ItemDataRole.DisplayRole:
            return (str(row + 1), step.action.title(), step.sha[:10], _subject(message))[column]
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == 1:
                return _ACTIONS[step.action]
            return f"{step.sha}\n{escape(_subject(message))}"
        if role == Qt.ItemDataRole.ForegroundRole and step.action == "drop":
            return QColor(current_theme().danger)
        if role == Qt.ItemDataRole.FontRole and step.action == "drop" and column == 3:
            font = QFont()
            font.setStrikeOut(True)
            return font
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled
        return super().flags(index) | Qt.ItemFlag.ItemIsDragEnabled

    def supportedDropActions(self):  # noqa: N802
        return Qt.DropAction.MoveAction

    def mimeTypes(self):  # noqa: N802
        return [_STEP_MIME]

    def mimeData(self, indexes):  # noqa: N802
        if not indexes or self._vm.busy or self._vm.plan is None:
            return None
        return _StepDrag(self._vm.plan, indexes[0].row())

    def canDropMimeData(self, data, action, row, column, parent):  # noqa: N802
        return (
            isinstance(data, _StepDrag) and data.plan is self._vm.plan and not self._vm.busy
            and action == Qt.DropAction.MoveAction and not parent.isValid()
            and -1 <= row <= len(self._steps)
        )

    def dropMimeData(self, data, action, row, column, parent):  # noqa: N802
        if not self.canDropMimeData(data, action, row, column, parent):
            return False
        # Qt gives an insertion gap before removal. The VM accepts a final row.
        gap = len(self._steps) if row == -1 else row
        destination = gap - int(gap > data.source)
        if destination == data.source:
            return False
        self._vm.move_step(data.source, destination)
        return True


class ReviewRebaseDialog(QDialog):
    """Show the pinned branch, the rewritten part of its history and all removed commits."""

    def __init__(self, plan: RebasePlan, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Review interactive rebase")
        self.resize(690, 480)
        layout = QVBoxLayout(self)
        layout.setSpacing(9)
        self._branch = _label(
            f"Rewrite {plan.branch}\nHEAD   {plan.original_sha}\nBase     {plan.base_sha}",
        )
        layout.addWidget(self._branch)
        self._published = _warning(_PUBLISHED)
        self._published.setVisible(plan.published)
        layout.addWidget(self._published)
        drops = sum(step.action == "drop" for step in plan.steps)
        text = (
            "Replaying these commits can change their IDs. Nothing will be pushed."
            "\nCommit signing and Git hooks are disabled during this rebase."
        )
        if drops:
            text += f"\nDropped commits ({drops}) and their changes will leave this branch."
        self._notice = _label(text)
        layout.addWidget(self._notice)
        layout.addWidget(QLabel("Planned commits   ·   Oldest first"))
        self._preview = QPlainTextEdit()
        self._preview.setPlainText(_preview(plan))
        self._preview.setReadOnly(True)
        self._preview.setTabChangesFocus(True)
        layout.addWidget(self._preview, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._confirm = buttons.addButton("Start rebase", QDialogButtonBox.ButtonRole.AcceptRole)
        self._confirm.setAutoDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setDefault(True)
        cancel.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class InteractiveRebaseDialog(QDialog):
    """Reorder commits, change actions and review the result before starting the command."""

    def __init__(self, view_model: InteractiveRebaseViewModel, config=None, parent=None):
        super().__init__(parent)
        self._vm = view_model
        settings = normalize_config(config or {})
        self.setWindowTitle("Interactive rebase")
        self.resize(*settings["interactive_rebase_window_size"])
        self._preview_plan = None
        self._message_key = None
        self._last_count = None
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        header = QHBoxLayout()
        self._branch = _label()
        self._branch.setWordWrap(False)
        self._branch.setStyleSheet("font-size: 14px; font-weight: 600;")
        header.addWidget(self._branch, 1)
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedSize(90, 6)
        self._progress.setAccessibleName("Reading commits")
        header.addWidget(self._progress)
        self._from = QLabel()
        header.addWidget(self._from)
        self._count_label = QLabel("Latest commits")
        self._count = QSpinBox()
        self._count.setRange(1, MAX_REBASE_STEPS)
        self._count.setKeyboardTracking(False)
        self._count.setAccessibleName("Maximum commits to load")
        self._count_label.setBuddy(self._count)
        header.addWidget(self._count_label)
        header.addWidget(self._count)
        self._refresh = _button("Refresh", self._refresh_plan)
        header.addWidget(self._refresh)
        layout.addLayout(header)
        self._published = _warning(_PUBLISHED)
        layout.addWidget(self._published)

        self._body = QStackedWidget()
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.addWidget(self._create_table(settings))
        self._splitter.addWidget(self._create_step_editor())
        self._splitter.setSizes(settings["splitter_sizes"].get("interactive_rebase", [540, 410]))
        self._body.addWidget(self._splitter)
        self._empty = _label()
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._body.addWidget(self._empty)
        layout.addWidget(self._body, 1)
        footer = QHBoxLayout()
        self._status = _label()
        footer.addWidget(self._status, 1)
        self._cancel = _button("Cancel", self.reject)
        self._review = _button("Review plan…", self._review_plan)
        footer.addWidget(self._cancel)
        footer.addWidget(self._review)
        layout.addLayout(footer)
        self._count.valueChanged.connect(self._sync_controls)
        self._vm.state_changed.connect(self._sync)
        self._sync()

    def save_layout(self, config: dict) -> None:
        config["interactive_rebase_window_size"] = [self.width(), self.height()]
        config["interactive_rebase_count"] = self._vm.count
        if all(sizes := self._splitter.sizes()):
            config.setdefault("splitter_sizes", {})["interactive_rebase"] = sizes

    def prepare_open(self, first_sha: str = "") -> bool:
        """A second menu action must not silently erase the current draft."""
        if not self.isVisible():
            return True
        if self._vm.changed and self._vm.first_sha == first_sha:
            return False
        return self._confirm_reset()

    def _create_table(self, settings: dict) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 5, 0)
        self._summary = QLabel()
        layout.addWidget(self._summary)
        self._table = QTableView()
        self._table.setAccessibleName("Rebase plan, oldest first")
        self._model = _StepModel(self._vm, self._table)
        self._table.setModel(self._model)
        self._table.verticalHeader().hide()
        self._table.verticalHeader().setDefaultSectionSize(29)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        for column, width in enumerate((40, 78, 89)):
            self._table.setColumnWidth(column, width)
        self._table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self._table.setWordWrap(False)
        self._table.setShowGrid(False)
        self._table.setAlternatingRowColors(True)
        self._table.setTabKeyNavigation(False)
        # The model accepts only its own live _StepDrag and translates the
        # insertion gap into one VM move, even when dropped below the last row.
        self._table.setDragDropMode(QTableView.DragDropMode.DragDrop)
        self._table.setDragDropOverwriteMode(False)
        self._table.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._table.setDropIndicatorShown(True)
        self._table.selectionModel().currentRowChanged.connect(self._select_step)
        self._table.activated.connect(self._choose_action)
        layout.addWidget(self._table, 1)
        movements = QHBoxLayout()
        self._earlier = _button("Move earlier", lambda: self._move(-1))
        self._later = _button("Move later", lambda: self._move(1))
        self._movements = {}
        for button, key in ((self._earlier, "rebase_earlier"), (self._later, "rebase_later")):
            shortcut = QShortcut(self._table)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(button.click)
            self._movements[key] = (button, shortcut)
            movements.addWidget(button)
        self.set_shortcuts(settings["hotkeys"])
        movements.addStretch()
        self._reset = _button("Reset plan", self._reset_plan)
        movements.addWidget(self._reset)
        layout.addLayout(movements)
        return panel

    def set_shortcuts(self, bindings: dict) -> None:
        for key, (button, shortcut) in self._movements.items():
            shortcut.setKey(QKeySequence(bindings[key]))
            button.setToolTip(f"{button.text()}  ·  {shortcut.key().toString()}")

    def _create_step_editor(self) -> QTabWidget:
        self._tabs = QTabWidget()
        step = QWidget()
        layout = QVBoxLayout(step)
        self._sha = _label()
        self._sha.setWordWrap(False)
        layout.addWidget(self._sha)
        line = QHBoxLayout()
        line.addWidget(QLabel("Action"))
        self._action = QComboBox()
        self._action.setAccessibleName("Commit action")
        for action, description in _ACTIONS.items():
            self._action.addItem(action.title(), action)
            self._action.setItemData(
                self._action.count() - 1, description, Qt.ItemDataRole.ToolTipRole,
            )
        line.addWidget(self._action, 1)
        layout.addLayout(line)
        self._hint = _label()
        layout.addWidget(self._hint)
        self._message_title = QLabel()
        layout.addWidget(self._message_title)
        self._message = QPlainTextEdit()
        self._message.setAccessibleName("Commit message")
        self._message.setTabChangesFocus(True)
        self._message.setPlaceholderText("Enter a new commit message")
        layout.addWidget(self._message, 1)
        self._tabs.addTab(step, "Selected commit")
        self._preview = QPlainTextEdit()
        self._preview.setAccessibleName("Planned commits, oldest first")
        self._preview.setTabChangesFocus(True)
        self._preview.setReadOnly(True)
        self._tabs.addTab(self._preview, "Result")
        self._action.currentIndexChanged.connect(self._change_action)
        self._message.textChanged.connect(self._change_message)
        self._tabs.currentChanged.connect(self._update_preview)
        return self._tabs

    def _select_step(self, current) -> None:
        if current.isValid():
            self._vm.select_step(current.row())

    def _choose_action(self) -> None:
        if self._action.isEnabled():
            self._tabs.setCurrentIndex(0)
            self._action.setFocus()
            self._action.showPopup()

    def _move(self, offset: int) -> None:
        current = self._vm.selected_index
        self._vm.move_step(current, current + offset)
        self._table.setFocus()

    def _change_action(self) -> None:
        action = self._action.currentData()
        self._vm.set_action(self._vm.selected_index, action)
        if action == "reword" and self._vm.selected:
            self._message.setFocus()
            self._message.selectAll()

    def _change_message(self) -> None:
        self._vm.reword(self._vm.selected_index, self._message.toPlainText())

    def _confirm_reset(self) -> bool:
        plan = self._vm.plan
        if not self._vm.changed:
            return True
        answer = QMessageBox.question(
            self, "Discard plan edits",
            "Discard the current order, actions and edited messages? Git has not started yet.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return (
            answer == QMessageBox.StandardButton.Yes
            and self._vm.plan is plan and not self._vm.busy
        )

    def _reset_plan(self) -> None:
        if self._confirm_reset():
            self._vm.reset_plan()

    def _refresh_plan(self) -> None:
        if self._confirm_reset():
            self._vm.refresh(None if self._vm.first_sha else self._count.value())
        else:
            self._count.setValue(self._vm.count)

    def _review_plan(self) -> None:
        plan = self._vm.plan
        if not self._review.isEnabled() or plan is None or not self._vm.can_submit:
            return
        review = ReviewRebaseDialog(plan, self)
        approved = review.exec() == QDialog.DialogCode.Accepted
        review.deleteLater()
        if approved and not self._range_pending():
            self._vm.submit(plan)

    def _range_pending(self) -> bool:
        return not self._vm.first_sha and self._count.value() != self._vm.count

    def _sync(self) -> None:
        vm, plan = self._vm, self._vm.plan
        if self._last_count != vm.count or not plan:
            self._last_count = vm.count
            with QSignalBlocker(self._count):
                self._count.setValue(vm.count)
        self._count_label.setVisible(not vm.first_sha)
        self._count.setVisible(not vm.first_sha)
        self._from.setVisible(bool(vm.first_sha))
        self._from.setText(f"From {vm.first_sha[:12]} inclusive")
        self._from.setToolTip(escape(vm.first_sha))
        self._published.setVisible(bool(plan and plan.published))
        self._body.setCurrentWidget(self._splitter if plan else self._empty)
        if plan:
            self._branch.setText(
                f"{plan.branch}   ·   Base {plan.base_sha[:10]}   →   "
                f"HEAD {plan.original_sha[:10]}",
            )
            self._branch.setToolTip(
                f"{escape(plan.branch)}\nBase   {plan.base_sha}\nHEAD   {plan.original_sha}",
            )
        else:
            self._branch.setText("Interactive rebase")
            self._branch.setToolTip("")
            self._preview.clear()
            self._preview_plan = None
            self._tabs.setCurrentIndex(0)

        with QSignalBlocker(self._table.selectionModel()):
            self._model.update_steps(vm.steps)
            if self._table.currentIndex().row() != vm.selected_index:
                self._table.setCurrentIndex(self._model.index(vm.selected_index, 0))
        self._sync_step()
        self._update_preview()
        self._sync_controls()

    def _sync_step(self) -> None:
        step = self._vm.selected
        if not step:
            self._message_key = None
            with QSignalBlocker(self._message):
                self._message.clear()
            return
        self._sha.setText(f"Step {self._vm.selected_index + 1}   ·   {step.sha[:12]}")
        self._sha.setToolTip(step.sha)
        with QSignalBlocker(self._action):
            self._action.setCurrentIndex(self._action.findData(step.action))
        self._hint.setText(_ACTIONS[step.action])
        editing = step.action == "reword"
        self._message_title.setText("New commit message" if editing else "Original message")
        self._message.setReadOnly(not editing)
        text = step.new_message if editing else step.message
        key = (step.sha, step.action)
        # Preserve text selection, caret and local Undo on each keystroke.
        if key != self._message_key or self._message.toPlainText() != text:
            self._message_key = key
            with QSignalBlocker(self._message):
                self._message.setPlainText(text)

    def _update_preview(self) -> None:
        vm = self._vm
        kept = sum(step.action in ("pick", "reword") for step in vm.steps)
        self._tabs.setTabText(1, "Result" if vm.validation else f"Result ({kept})")
        if self._tabs.currentIndex() == 1 and vm.plan and self._preview_plan is not vm.plan:
            self._preview_plan = vm.plan
            self._preview.setPlainText(vm.validation or _preview(vm.plan))

    def _sync_controls(self) -> None:
        vm = self._vm
        pending = self._range_pending()
        self._refresh.setText("Load range" if pending else "Refresh")
        self._refresh.setEnabled(not vm.busy)
        self._count.setEnabled(not vm.busy)
        self._progress.setVisible(vm.loading)
        self._splitter.setEnabled(not vm.busy and not pending)
        self._review.setEnabled(vm.can_submit and not pending)
        self._earlier.setEnabled(vm.selected_index > 0)
        self._later.setEnabled(0 <= vm.selected_index < len(vm.steps) - 1)
        self._reset.setEnabled(vm.changed)
        n = len(vm.steps)
        self._summary.setText(f"{n} commit{'s' if n != 1 else ''}   ·   Oldest first   ·   "
                              "Drag to reorder")
        if vm.loading:
            message = "Reading commits and checking the working folder…"
        elif vm.busy:
            message = "Wait for the current operation to finish."
        elif pending:
            message = "Load the new range to edit these commits."
        elif vm.blocked_reason or vm.error:
            message = vm.blocked_reason or vm.error
        elif not vm.plan:
            message = "Refresh to read commits from the current branch."
        elif vm.validation:
            message = vm.validation
        elif not vm.changed:
            message = "Change an action or reorder commits to begin."
        else:
            count = sum(step.action in ("pick", "reword") for step in vm.steps)
            drops = sum(step.action == "drop" for step in vm.steps)
            message = (
                f"Planned commits   {count}     ·     Combined   {len(vm.steps) - count - drops}"
                f"     ·     Dropped   {drops}"
            )
        self._empty.setText(message if not vm.plan else "")
        self._status.setText(message if vm.plan else "Only linear history above a root or merge.")
        self._status.setToolTip(escape(message))
