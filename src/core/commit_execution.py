"""Record ordinary commits, reconcile hook runs and replay guarded ref movements."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import pygit2

from src.core.amend import AmendPreview, _guard, _original, _run, _storage, _validate_snapshot
from src.core.commit_process import CommitOutput, ProcessResult, run_commit_process
from src.core.exceptions import GitError
from src.core.head_state import prepared_head_update
from src.core.head_state import read_head as _head
from src.core.head_state import require_idle as _require_idle
from src.core.operations import _now_signature, commit_changes
from src.core.repository import RepositoryManager


@dataclass(frozen=True)
class CommitResult:
    sha: str
    previous_sha: str | None
    ref: str
    workdir: str
    subject: str
    output: str
    warning: str
    timed_out: bool
    cancelled: bool
    index_changed: bool


@dataclass(frozen=True)
class HookRun:
    """Bind the user's grant to the checkout reopened by the mutation worker."""
    workdir: Path
    timeout: int
    cancel: Event = field(default_factory=Event)
    output: CommitOutput = field(default_factory=CommitOutput)

    def run(self, repo: RepositoryManager, message: str, **kwargs) -> CommitResult:
        workdir = repo.storage.workdir
        if not workdir or Path(workdir).resolve() != self.workdir:
            raise GitError("The trusted working directory changed. Review Git hooks in Settings.")
        return execute_commit(
            repo, message, cancel=self.cancel, timeout=self.timeout, output=self.output, **kwargs,
        )


class CommitExecutionError(GitError):
    """No confirmed new commit. A failed hook may still have edited the index or files."""

    def __init__(
        self, message: str, process: ProcessResult, *, index_changed: bool = False,
    ) -> None:
        super().__init__(message)
        self.output = process.output
        self.timed_out = process.timed_out
        self.cancelled = process.cancelled
        self.index_changed = index_changed


def _identity(role: str, signature: pygit2.Signature) -> dict[str, str]:
    offset = abs(signature.offset)
    zone = ("+" if signature.offset >= 0 else "-") + f"{offset // 60:02}{offset % 60:02}"
    return {
        f"GIT_{role}_NAME": signature.name,
        f"GIT_{role}_EMAIL": signature.email,
        f"GIT_{role}_DATE": f"@{signature.time} {zone}",
    }


def _index(storage) -> bytes:
    # Ignore stat/cache-tree changes made by Git itself and compare entries
    # independently of HEAD, even when the branch was unborn before commit.
    return hashlib.sha256(_run(storage, "ls-files", "--stage", "-z")).digest()


def _failure(process: ProcessResult, timeout: float) -> str:
    if process.timed_out:
        return f"Git commit timed out after {timeout:g} s."
    if process.cancelled:
        return "Git commit cancelled."
    return f"Git commit failed (exit {process.returncode})."


def _reconcile(
    storage, process: ProcessResult, timeout: float, before: tuple[str | None, str],
    index: bytes, parents: list[str], committer: pygit2.Signature, amend: bool,
) -> CommitResult:
    interrupted = process.cancelled or process.timed_out or process.returncode != 0
    previous, ref = before
    changed = False
    index_warning = ""
    try:
        sha, after_ref = _head(storage)
        try:
            changed = _index(storage) != index
        except GitError:
            # An unreadable index does not invalidate a commit already
            # recorded in HEAD. Never tell the user to commit it again.
            index_warning = "Cannot read the index. Check repository status."
        if after_ref != ref or not sha or (sha == previous and (interrupted or not amend)):
            if (sha, after_ref) != before:
                raise GitError("HEAD moved unexpectedly.")
            detail = _failure(process, timeout) if interrupted else "Git did not create a commit."
            if changed:
                detail += " The index changed. Review staged files before retrying."
            if index_warning:
                detail += " " + index_warning
            raise CommitExecutionError(detail, process, index_changed=changed)

        raw = _run(storage, "cat-file", "commit", sha)
        headers, _, message = raw.partition(b"\n\n")
        lines = headers.splitlines()
        actual_parents = [line[7:].decode("ascii") for line in lines if line.startswith(b"parent ")]
        identity = next((line for line in lines if line.startswith(b"committer ")), b"")
        # A concurrent checkout or another writer must not create an Undo entry
        # for somebody else's commit, especially after a rejected pre-hook.
        date = _identity("COMMITTER", committer)["GIT_COMMITTER_DATE"].removeprefix("@")
        expected = f"committer {committer.name} <{committer.email}> {date}".encode()
        if actual_parents != parents or identity != expected:
            raise GitError("HEAD changed outside the expected commit.")
    except CommitExecutionError:
        raise
    except (GitError, ValueError, OSError) as exc:
        raise CommitExecutionError(
            f"Cannot confirm the result. Inspect HEAD and staged files before retrying. {exc}",
            process, index_changed=changed,
        ) from exc
    warning = ""
    if interrupted:
        reason = "Timeout" if process.timed_out else (
            "Cancellation" if process.cancelled else f"Git exit {process.returncode}"
        )
        warning = (
            f"{reason} after HEAD moved. Commit {sha[:12]} already exists. "
            "Do not repeat the commit. A later hook may be incomplete."
        )
    if index_warning:
        warning = (warning or f"Commit {sha[:12]} already exists.") + " " + index_warning
    return CommitResult(
        sha, previous, ref, str(Path(storage.workdir).resolve()),
        message.partition(b"\n")[0].decode("utf-8", "replace"), process.output, warning,
        process.timed_out, process.cancelled, changed,
    )


def execute_plain_commit(
    repo: RepositoryManager, message: str, *, author: pygit2.Signature | None = None,
    committer: pygit2.Signature | None = None,
) -> CommitResult:
    """Commit the selected index without granting hooks or staging more files."""
    storage = repo.storage
    if not storage.workdir:
        raise GitError("Commit requires a working directory.")
    workdir = str(Path(storage.workdir).resolve())
    _require_idle(storage)
    previous, ref = _head(storage)
    commit = commit_changes(repo, message, author, committer, stage_all=False)
    if (_head(storage) != (commit.sha, ref)
            or commit.parents != ([previous] if previous else [])):
        raise GitError("HEAD changed during commit. Inspect the new commit before retrying.")
    return CommitResult(
        commit.sha, previous, ref, workdir, commit.message.partition("\n")[0],
        output="", warning="", timed_out=False, cancelled=False, index_changed=False,
    )


def execute_commit(
    repo: RepositoryManager, message: str, *, author: pygit2.Signature | None = None,
    committer: pygit2.Signature | None = None, preview: AmendPreview | None = None,
    cancel: Event | None = None, timeout: float = 120, output: CommitOutput | None = None,
) -> CommitResult:
    """Only for explicitly trusted worktrees. Git owns hook order and the actual index."""
    if not message.strip() or "\0" in message:
        raise GitError("Enter a non-empty commit message without NUL characters.")
    if not repo.is_open or repo.is_bare:
        raise GitError("Commit hooks require a working directory.")
    author = author or _now_signature()
    committer = committer or author
    cancel = cancel or Event()
    storage = repo.storage
    workdir = storage.workdir
    args = [
        "git", "--no-pager", f"--git-dir={storage.path}", f"--work-tree={workdir}",
        "-c", "core.fsmonitor=false", "-c", "color.ui=false", "-c", "maintenance.auto=false",
        "-c", "gc.auto=0", "-c", "i18n.commitEncoding=UTF-8",
        "commit", "--quiet", "--cleanup=verbatim", "--file=-",
    ]
    # Do not let a parent Git process choose a different index, identity,
    # hook directory or editor. Honor local and global Git configuration.
    env = {
        k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")
        or k.upper() in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")
    }
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    env.update(_identity("COMMITTER", committer))
    if preview:
        args.extend(("--amend", "--allow-empty"))
    else:
        env.update(_identity("AUTHOR", author))
    before = _head(storage)
    index = _index(storage)
    parents = [before[0]] if before[0] else []
    if preview:
        # A hook may itself stage edits. Validate the F07 review immediately
        # before invoking Git, but never hold index.lock while running a hook.
        with _storage(repo) as current:
            _guard(current, preview, preview.sha)
            original, _ = _original(current, preview.sha)
            parents = original.parents
            _validate_snapshot(current, preview)
    else:
        _require_idle(storage)
    if cancel.is_set():
        raise CommitExecutionError(
            "Git commit cancelled.", ProcessResult(-1, "", cancelled=True, timed_out=False),
        )
    try:
        process = run_commit_process(
            args, cwd=workdir, env=env, message=message.encode("utf-8"),
            cancel=cancel, timeout=timeout, output=output,
        )
    except GitError as exc:
        # A pipe or process-tree cleanup error can occur after Git updated HEAD.
        details = (output.text() + "\n" if output else "") + str(exc)
        process = ProcessResult(-1, details, cancelled=cancel.is_set())
    return _reconcile(storage, process, timeout, before, index, parents, committer, bool(preview))


def restore_commit(repo: RepositoryManager, result: CommitResult, *, undo: bool) -> None:
    """Replay only the original ref movement. Never run hooks or touch later edits."""
    previous = result.previous_sha
    if not previous:
        raise GitError("Cannot undo the initial commit.")
    expected, target = (result.sha, previous) if undo else (previous, result.sha)
    storage = repo.storage
    if (not storage.workdir or str(Path(storage.workdir).resolve()) != result.workdir
            or _head(storage) != (expected, result.ref)):
        raise GitError("Repository, branch or HEAD changed. Review the current commit again.")
    _require_idle(storage)
    if _run(storage, "ls-files", "--unmerged", "-z"):
        raise GitError("Resolve index conflicts before changing HEAD.")
    with TemporaryDirectory() as empty, prepared_head_update(
        storage, expected, target, "undo commit" if undo else "redo commit",
        options=["-c", f"core.hooksPath={Path(empty).as_posix()}"],
    ):
        if _head(storage) != (expected, result.ref):
            raise GitError("HEAD or branch changed before the commit could be restored.")
        _require_idle(storage)
