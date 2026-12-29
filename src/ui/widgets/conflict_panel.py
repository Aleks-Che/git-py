"""Persistent conflict-state panel.

Shown in the right panel while a merge / rebase / cherry-pick / revert is
stopped on conflicts. The panel lists the conflicting files, opens the
embedded per-file editor on a single click, and offers the operation
level actions: **Continue** (finish the merge / rebase once every
conflict is resolved — including files resolved with an external
editor) and **Abort** (roll the operation back).

The panel is passive per ``docs/architecture/DEVELOPMENT_RULES.md``: it renders
:attr:`MainViewModel.conflict_state_changed` snapshots and emits
intent signals; ``MainWindow`` routes those to the ViewModel.
"""
from __future__ import annotations

from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

_OPERATION_LABELS = {
    "merge": "Merge",
    "rebase": "Rebase",
    "am": "Patch series",
    "cherry-pick": "Cherry-pick",
    "revert": "Revert",
    "stash": "Stash",
}


class ConflictPanel(QFrame):
    """Conflicting files and Continue/Abort actions in the right sidebar."""

    resolve_requested = Signal(str)
    continue_requested = Signal()
    # Carries the operation name (``"merge"`` / ``"rebase"`` / ...) so
    # the router can pick the right abort verb without re-reading VM
    # state.
    abort_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("conflictPanel")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._operation: str | None = None

        layout = QVBoxLayout(self)

        self._title = QLabel("Conflict")
        self._title.setTextFormat(Qt.TextFormat.PlainText)
        self._title.setWordWrap(True)
        self._title.setStyleSheet("font-weight: bold;")
        layout.addWidget(self._title)

        self._subtitle = QLabel("")
        self._subtitle.setTextFormat(Qt.TextFormat.PlainText)
        self._subtitle.setWordWrap(True)
        layout.addWidget(self._subtitle)

        self._steps = QListWidget(self)
        self._steps.setAccessibleName("Interactive rebase plan")
        self._steps.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._steps.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self._steps.setSpacing(3)
        self._steps.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._steps.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._steps.hide()
        layout.addWidget(self._steps, 1)

        self._files_label = QLabel("Conflicting files")
        self._files_label.hide()
        layout.addWidget(self._files_label)

        self._files = QListWidget(self)
        self._files.itemClicked.connect(self._on_item_activated)
        self._files.itemActivated.connect(self._on_item_activated)
        layout.addWidget(self._files, 1)

        button_row = QHBoxLayout()
        self._continue_btn = QPushButton("Continue", self)
        self._continue_btn.clicked.connect(self.continue_requested.emit)
        button_row.addWidget(self._continue_btn)

        self._abort_btn = QPushButton("Abort", self)
        self._abort_btn.clicked.connect(self._on_abort_clicked)
        button_row.addWidget(self._abort_btn)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        self.hide()

    # ----- public API ---------------------------------------------------

    def set_state(self, state: dict | None) -> None:
        """Render a ``conflict_state_changed`` snapshot (or hide)."""
        self._steps.clear()
        self._steps.hide()
        self._files_label.hide()
        if not state or not state.get("in_progress"):
            self._operation = None
            self._files.clear()
            self.hide()
            return
        self._operation = state.get("operation")
        paths = list(state.get("conflicting_paths") or [])
        op_label = _OPERATION_LABELS.get(self._operation, self._operation or "Operation")
        self._title.setText(
            f"{op_label} in progress — {len(paths)} conflicting file(s)",
        )
        context_bits: list[str] = []
        source = state.get("source")
        target = state.get("target")
        upstream = state.get("upstream")
        if source:
            context_bits.append(f"merging {source!r}" + (f" into {target!r}" if target else ""))
        elif upstream:
            context_bits.append(f"onto {upstream!r}")
        if self._operation == "stash":
            context_bits.append("Stash kept. Save each resolution or stage externally and refresh.")
        series = self._operation == "am"
        title = "Patch series" if series else "Interactive rebase"
        invalid = state.get("patch_series_error") or state.get("interactive_rebase_error")
        session = state.get("patch_series") or state.get("interactive_rebase")
        if invalid:
            self._title.setText(f"{title} · Plan verification failed")
            context_bits = [invalid, "Check the Git operation and refresh before continuing."]
        elif session:
            plan = session.plan
            self._steps.setAccessibleName(f"{title} plan")
            if series:
                entries = [("", "", subject) for subject in plan.subjects]
            else:
                entries = [(s.action, s.sha, s.new_message if s.action == "reword" else s.message)
                           for s in plan.steps]
            self._title.setText(f"{title} · Step {session.step} of {len(entries)}")
            info = f"{plan.branch}   {plan.original_sha[:10]}"
            if not series:
                info += f"   ·   Base {plan.base_sha[:10]}"
            context_bits = [
                info,
                session.error or (
                    "Save the last resolution to continue, or stage externally and click Continue."
                    if paths else "No unresolved files. Continue when ready."
                ),
            ]
            for number, (action, sha, subject) in enumerate(entries, 1):
                label = subject.partition("\n")[0]
                fields = (str(number), action, sha[:8], label)
                item = QListWidgetItem("   ".join(filter(None, fields)), self._steps)
                item.setToolTip(escape(f"{sha}\n{subject[:500]}".strip()))
                if number == session.step:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                    item.setText("▶ " + item.text())
            self._steps.show()
            self._steps.scrollToItem(self._steps.item(session.step - 1))
            self._files_label.setVisible(bool(paths))
        self._subtitle.setText("\n".join(context_bits))
        self._subtitle.setVisible(bool(context_bits))

        selected_path = self._selected_path()
        self._files.clear()
        self._files.setEnabled(not invalid)
        self._files.setVisible(not session or bool(paths))
        for path in paths:
            QListWidgetItem(path, self._files)
        has_paths = bool(paths)
        if has_paths:
            # Retain selection without reopening or replacing the current draft.
            row = paths.index(selected_path) if selected_path in paths else 0
            self._files.setCurrentRow(row)
        can_finish = (
            state.get("can_continue", False) or self._operation in ("merge", "rebase", "am")
            or (self._operation == "revert" and bool(state.get("auto_commit")))
        )
        self._continue_btn.setEnabled(can_finish and not invalid)
        self._continue_btn.setVisible(self._operation != "stash")
        self._abort_btn.setVisible(self._operation != "stash")
        if self._operation in ("cherry-pick", "revert") and state.get("can_continue"):
            self._continue_btn.setText(
                "Continue and commit" if state.get("auto_commit") else "Continue and stage",
            )
        else:
            self._continue_btn.setText("Continue")
        self._abort_btn.setEnabled(can_finish and not invalid)
        self.show()

    def operation(self) -> str | None:
        """Return the operation name of the currently shown state."""
        return self._operation

    # ----- internals ----------------------------------------------------

    def _selected_path(self) -> str | None:
        item = self._files.currentItem()
        if item is None and self._files.count():
            item = self._files.item(0)
        return item.text() if item is not None else None

    def _on_item_activated(self, item: QListWidgetItem) -> None:
        self.resolve_requested.emit(item.text())

    def _on_abort_clicked(self) -> None:
        if self._operation:
            self.abort_requested.emit(self._operation)


__all__ = ["ConflictPanel"]
