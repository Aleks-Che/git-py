"""Server file commands with per-checkout, byte-exact Undo and Redo."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.file_edit import TextFileSnapshot
from src.core.remote.file_operations import FileSnapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.viewmodels.git_command import GitCommand


class RemoteSaveFileCommand(GitCommand):
    """Save only the worktree version reviewed in the editor."""

    def __init__(
        self, repo: RemoteRepositoryManager, path: str, expected: bytes, data: bytes | str,
        *, original: TextFileSnapshot | None = None, limit: int | None = None,
    ) -> None:
        self._repo = repo
        self._path = path
        self._expected = expected
        self._data = data
        self._original = original
        self._limit = limit
        self._snapshot: FileSnapshot | None = None

    def execute(self) -> None:
        if self._snapshot is not None:
            self._snapshot.apply(self._repo, undo=False)
            return
        data = self._data
        if isinstance(data, str):
            # Matching original line endings can be expensive on a large file.
            if self._original is None or self._original.data != self._expected:
                raise GitError("Reopen the original file before saving.")
            try:
                data = self._original.encode(data)
            except UnicodeError:
                raise GitError("Cannot save this text in its original encoding.") from None
        if self._limit is not None and len(data) > self._limit:
            raise GitError("The new file exceeds the configured editor limit.")
        self._snapshot = self.operations.save_file(self._repo, self._path, self._expected, data)
        self._original = None
        self._data = data
        self.is_noop = self._snapshot is None

    def undo(self) -> None:
        if self._snapshot is not None:
            self._snapshot.apply(self._repo, undo=True)

    @property
    def name(self) -> str:
        return f"save {self._path}"


class DeleteFileCommand(GitCommand):
    """Delete one regular file, retaining its checked content and mode."""

    def __init__(
        self, repo: RemoteRepositoryManager, path: str, *, expected: bytes | None = None,
        reviewed: FileSnapshot | None = None,
    ) -> None:
        self._repo = repo
        self._path = path
        self._expected = expected
        self._snapshot = reviewed

    def execute(self) -> None:
        self._snapshot = self.operations.delete_file_from_disk(
            self._repo, self._path, expected=self._expected, reviewed=self._snapshot,
        )

    def undo(self) -> None:
        if self._snapshot is not None:
            self._snapshot.apply(self._repo, undo=True)

    @property
    def name(self) -> str:
        return f"delete {self._path}"
