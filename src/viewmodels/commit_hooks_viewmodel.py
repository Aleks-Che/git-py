"""Per-worktree commit-hook consent and the most recent execution report."""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from src.core.commit_execution import CommitExecutionError, CommitResult, HookRun
from src.utils.config import (
    COMMIT_HOOK_SETTINGS_KEYS,
    commit_hook_worktree,
    commit_hooks_enabled,
    normalize_config,
)


@dataclass(frozen=True)
class HookReport:
    state: str
    title: str
    output: str = ""
    timeout: int = 0


class CommitHooksViewModel(QObject):
    changed = Signal()
    settings_changed = Signal()
    settings_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active: HookRun | None = None
        self.workdir: str | None = None
        self.report: HookReport | None = None
        self.configure({})

    def configure(self, config: dict) -> None:
        local = normalize_config({
            key: config[key] for key in COMMIT_HOOK_SETTINGS_KEYS if key in config
        })
        self.settings = {key: local[key] for key in COMMIT_HOOK_SETTINGS_KEYS}
        self.enabled = commit_hooks_enabled(self.settings, self.workdir)
        self.settings_changed.emit()

    def set_workdir(self, path: str | None, config: dict) -> None:
        self.workdir = path
        self.report = None
        self._active = None
        self.configure(config)
        self.changed.emit()

    def prepare(self, config: dict) -> HookRun | None:
        self.configure(config)
        root = commit_hook_worktree(self.workdir)
        # Pin the path that was actually granted, even if an alias was
        # redirected during the settings notification.
        if (not self.enabled or not root
                or root not in map(Path, self.settings["commit_hooks_trusted_paths"])):
            return None
        return HookRun(root, self.settings["commit_hook_timeout_seconds"])

    @property
    def active(self) -> bool:
        return self._active is not None

    def live_output(self) -> str:
        return self._active.output.text() if self._active else ""

    def start(self, run: HookRun, *, amend: bool) -> None:
        self._active = run
        self.report = HookReport(
            "running", "Amending with Git hooks…" if amend else "Committing with Git hooks…",
            timeout=run.timeout,
        )
        self.changed.emit()

    def cancel(self) -> None:
        if self._active and not self._active.cancel.is_set():
            self._active.cancel.set()
            self.report = replace(
                self.report, state="stopping", title="Stopping and checking HEAD…",
            )
            self.changed.emit()

    def fail(self, error: object) -> str:
        self._active = None
        output = error.output if isinstance(error, CommitExecutionError) else ""
        title = str(error)
        if (isinstance(error, CommitExecutionError) and output.strip()
                and not (error.cancelled or error.timed_out)):
            title += " " + output.strip().splitlines()[-1][:180]
        self.report = HookReport("failed", title, output)
        self.changed.emit()
        return title

    def complete(self, result: CommitResult) -> None:
        self._active = None
        title = result.warning or f"Committed {result.sha[:12]} · {result.subject[:100]}"
        if result.index_changed:
            title += "  ·  Index changed during commit"
        self.report = HookReport("warning" if result.warning else "success", title, result.output)
        self.changed.emit()
