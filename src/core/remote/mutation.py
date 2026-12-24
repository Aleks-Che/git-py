"""Common checks and isolated, literal Git commands for SSH worktrees."""
from __future__ import annotations

from collections.abc import Sequence

from src.core.exceptions import GitError
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import CompletedRemoteCommand


def ensure_writable(repo: RemoteRepositoryManager) -> None:
    """Revalidate the checked-out ref and in-progress markers before a command."""
    if not repo.is_open:
        raise GitError("Open the SSH repository before making changes.")
    if repo.write_verified:
        # The worker just did this check on its private manager. A second
        # operation must always validate again, even if the first was a no-op.
        repo.write_verified = False
        return
    head = repo.head_info(), repo.head_branch
    repo.refresh()
    if repo.write_blocker:
        raise GitError(repo.write_blocker)
    if head != (repo.head_info(), repo.head_branch):
        raise GitError("HEAD or the current branch changed on the server. Refresh and retry.")


def verify_snapshot(repo: RemoteRepositoryManager) -> None:
    """A UI write must still refer to the index and HEAD presented to the user."""
    index = repo.index_signature
    ensure_writable(repo)
    if index != repo.index_signature:
        raise GitError("The index changed on the server. Review the staged files again.")
    repo.write_verified = True


def run(
    repo: RemoteRepositoryManager, args: Sequence[str], *,
    stdin_bytes: bytes | None = None, check: bool = True,
) -> CompletedRemoteCommand:
    """Run one command without hooks, external filters, or implicit pathspec syntax."""
    if not repo.is_open or repo.is_bare:
        raise GitError("Open a working tree before making changes.")
    repo.write_verified = False
    return repo.transport.run_guarded(
        ["--literal-pathspecs", "-c", "commit.gpgSign=false", "-c", "gc.auto=0", *args],
        stdin_bytes=stdin_bytes, timeout=repo.timeout, check=check,
    )
