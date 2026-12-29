"""Reject writes during an active operation."""
from __future__ import annotations

import functools


def _guard_mutation(method):
    """Reject the verb with an ``error_occurred`` emission while async busy.

    R2.3 (H7/H8) — every mutating verb must refuse to run while a
    long-running async worker is in flight on the same VM.  Wrapping
    the verb with this decorator keeps the busy-guard check in one
    place instead of being copy-pasted at the top of each call site
    (and silently missed by new verbs).

    The decorator short-circuits the call by emitting
    :attr:`MainViewModel.error_occurred` and returning early; the
    wrapped method is **not** invoked at all.  ``undo`` / ``redo``
    historically had their own inline checks; both are also routed
    through this decorator now (R2.3 refactor).
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if self._session_disposed:
            return None
        if self._is_busy:
            self.error_occurred.emit(
                "Another operation is in progress — wait until it completes.",
            )
            self._log("busy", f"{method.__name__} rejected: another op in progress", level="warn")
            return None
        if self._command_processor.bisect_in_progress(self._repo_manager):
            self.error_occurred.emit("Finish or reset the active bisect first.")
            return None
        if not self._commit_panel_view_model.file_editor.finish_editing():
            return None
        return method(self, *args, **kwargs)

    return wrapper
