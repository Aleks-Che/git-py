"""Live commit progress and copyable, plain-text Git diagnostics."""
from __future__ import annotations

from PySide6.QtCore import QElapsedTimer, Qt, QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.viewmodels.commit_hooks_viewmodel import CommitHooksViewModel


class CommitHooksPanel(QWidget):
    def __init__(self, vm: CommitHooksViewModel, parent=None):
        super().__init__(parent)
        self._vm = vm
        self._elapsed = QElapsedTimer()
        self._clock = QTimer(self)
        self._clock.setInterval(250)
        self._clock.timeout.connect(self._tick)
        self._title = QLabel()
        self._title.setTextFormat(Qt.TextFormat.PlainText)
        self._title.setWordWrap(True)
        self._title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._time = QLabel()
        self._cancel = QPushButton("Cancel")
        self._cancel.clicked.connect(vm.cancel)
        self._cancel.setToolTip("Stop Git and its hooks, then check HEAD and the index.")
        self._output = QPlainTextEdit()
        self._output.setAccessibleName("Git commit output")
        self._output.setReadOnly(True)
        self._output.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self._output.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        row = QHBoxLayout()
        row.addWidget(self._title, 1)
        row.addWidget(self._time)
        row.addWidget(self._cancel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 6)
        layout.setSpacing(4)
        layout.addLayout(row)
        layout.addWidget(self._output)
        vm.changed.connect(self._render)
        self._render()

    def _render(self) -> None:
        report = self._vm.report
        running = self._vm.active
        self._cancel.setVisible(running)
        self._cancel.setEnabled(running and report.state == "running")
        self._time.setVisible(running)
        if running:
            if not self._clock.isActive():
                self._elapsed.start()
                self._clock.start()
            self._tick()
        else:
            self._clock.stop()
        self._title.setText(report.title if report else "")
        role = {"failed": "danger", "warning": "warning", "success": "success"}
        self._title.setProperty("role", role.get(report.state, "") if report else "")
        self._title.style().unpolish(self._title)
        self._title.style().polish(self._title)
        self._show_output(self._vm.live_output() if running else report.output if report else "")
        self._output.setPlaceholderText(
            "Waiting for Git output…" if running else "Git returned no output.",
        )

    def _show_output(self, text: str) -> None:
        if self._output.toPlainText() == text:
            return
        bar = self._output.verticalScrollBar()
        follow = bar.value() >= bar.maximum()
        previous = bar.value()
        self._output.setPlainText(text)
        bar.setValue(bar.maximum() if follow else previous)

    def _tick(self) -> None:
        report = self._vm.report
        if report and self._vm.active:
            self._time.setText(f"{self._elapsed.elapsed() // 1000} s / {report.timeout} s")
            self._show_output(self._vm.live_output())
