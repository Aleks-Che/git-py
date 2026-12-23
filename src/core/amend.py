"""Amend the reviewed HEAD without staging, checking out or replacing the index."""
from __future__ import annotations

import hashlib
import os
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.exceptions import GitError
from src.core.index_repair import _git as _git_with_index
from src.core.models import CommitInfo
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository, _git

_Repo = RepositoryManager | pygit2.Repository
_Storage = pygit2.Repository | Sha256Repository
_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"}
_MARKERS = (
    "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD",
    "BISECT_LOG", "BISECT_START", "sequencer", "rebase-apply", "rebase-merge",
)


@dataclass(frozen=True)
class AmendPreview:
    repo_path: str
    sha: str
    branch: str | None
    index_id: str
    staged_paths: tuple[str, ...]
    message: str
    author_name: str
    author_email: str
    published_refs: tuple[str, ...]

    @property
    def published(self) -> bool:
        """Known reachable from a local remote-tracking ref; never contacts a server."""
        return bool(self.published_refs)


@contextmanager
def _storage(repo: _Repo):
    try:
        storage = repo.storage if isinstance(repo, RepositoryManager) else repo
        if not storage.workdir:
            raise GitError("Amend requires a working directory.")
        yield storage
    except (pygit2.GitError, OSError, KeyError, ValueError, TypeError) as exc:
        raise GitError(f"Cannot amend HEAD: {exc}") from exc


def _run(storage: _Storage, *args: str, **kwargs) -> bytes:
    return _git(storage.workdir, [
        f"--git-dir={storage.path}", f"--work-tree={storage.workdir}",
        "-c", "core.fsmonitor=false", *args,
    ], env={**_ENV, **kwargs.pop("env", {})}, **kwargs)


def _head(storage: _Storage) -> tuple[str, str | None]:
    git_dir = Path(storage.path)
    if (any((git_dir / name).exists() for name in _MARKERS)
            or isinstance(storage, pygit2.Repository)
            and storage.state() != pygit2.GIT_REPOSITORY_STATE_NONE):
        raise GitError("Finish the current Git operation before amending HEAD.")
    if isinstance(storage, pygit2.Repository):
        if storage.head_is_unborn:
            raise GitError("Cannot amend an unborn HEAD. Create the first commit instead.")
        target = storage.lookup_reference("HEAD").target
        ref = target if isinstance(target, str) else None
        if ref and storage.head.name != ref:
            raise GitError("Cannot amend an indirect symbolic branch.")
        sha = str(storage.head.target)
    else:
        sha, branch = storage.head_info()
        if not sha:
            raise GitError("Cannot amend an unborn HEAD. Create the first commit instead.")
        ref = os.fsdecode(_run(storage, "symbolic-ref", "--no-recurse", "-q", "HEAD",
                               allowed=(0, 1)).removesuffix(b"\n")) or None
        if ref and ref != f"refs/heads/{branch}":
            raise GitError("Cannot amend an indirect symbolic branch.")
    if ref and not ref.startswith("refs/heads/"):
        raise GitError("Amend requires a local branch or detached HEAD.")
    return sha, ref.removeprefix("refs/heads/") if ref else None


def _index(storage: _Storage, sha: str) -> tuple[str, tuple[str, ...]]:
    # Pin the base explicitly. Raw entries include both modes and full OIDs,
    # so another staging of the same paths is detected, unlike a status list.
    raw = _run(
        storage, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z",
        "--no-ext-diff", "--no-textconv", "--no-relative", "--ignore-submodules=none",
        "--ita-invisible-in-index", sha, "--",
    )
    fields = raw.removesuffix(b"\0").split(b"\0") if raw else []
    if len(fields) % 2:
        raise GitError("Incomplete staged changes. Refresh the index and try again.")
    if any(entry.endswith(b" U") for entry in fields[::2]):
        raise GitError("Resolve index conflicts before amending HEAD.")
    return hashlib.sha256(raw).hexdigest(), tuple(os.fsdecode(path) for path in fields[1::2])


def _published(storage: _Storage, sha: str) -> tuple[str, ...]:
    names = _run(
        storage, "for-each-ref", f"--contains={sha}", "--format=%(refname:strip=2)%00%(symref)",
        "refs/remotes",
    )
    return tuple(os.fsdecode(line[:-1]) for line in names.splitlines() if line.endswith(b"\0"))


def _commit(storage: _Storage, sha: str) -> CommitInfo:
    if isinstance(storage, Sha256Repository):
        commits = storage.history([sha], 1)
        if not commits or commits[0].sha != sha:
            raise GitError(f"Missing commit {sha}.")
        return commits[0]
    from src.core.operations import _to_commit_info

    commit = storage[pygit2.Oid(hex=sha)]
    if not isinstance(commit, pygit2.Commit):
        raise GitError(f"Expected a commit at {sha}.")
    return _to_commit_info(commit)


def _original(storage: _Storage, sha: str) -> tuple[CommitInfo, str]:
    # Both libgit2 and git log hide parents at the shallow boundary. Treating
    # that commit as a root would silently drop its history on Amend.
    commit = _commit(storage, sha)
    if isinstance(storage, pygit2.Repository):
        raw = storage[pygit2.Oid(hex=sha)].read_raw()
    else:
        raw = _run(storage, "cat-file", "commit", sha)
    headers = raw.partition(b"\n\n")[0].splitlines()
    parents = [line[7:].decode("ascii") for line in headers if line.startswith(b"parent ")]
    if parents != commit.parents:
        raise GitError("Cannot preserve all parents of this shallow or grafted commit.")
    author = next((line for line in headers if line.startswith(b"author ")), b"")
    if not author:
        raise GitError("Cannot verify the original author for Amend.")
    return commit, author.split()[-1].decode("ascii")


def preview_amend(repo: _Repo) -> AmendPreview:
    """Read the exact staged composition and local publication evidence."""
    with _storage(repo) as storage:
        sha, branch = _head(storage)
        commit, _ = _original(storage, sha)
        index_id, paths = _index(storage, sha)
        refs = _published(storage, sha)
        if _head(storage) != (sha, branch):
            raise GitError("HEAD or branch changed while preparing Amend. Review it again.")
        return AmendPreview(
            str(Path(storage.workdir).resolve()), sha, branch, index_id, paths, commit.message,
            commit.author_name, commit.author_email, refs,
        )


@contextmanager
def _locked_index(storage: _Storage):
    """Exclude cooperating index writers, without ever replacing the user's index."""
    path = Path(storage.path) / "index.lock"
    try:
        lock = path.open("xb")
    except FileExistsError as exc:
        raise GitError("The Git index is locked. Wait for the other operation to finish.") from exc
    try:
        with lock:
            yield
    finally:
        path.unlink(missing_ok=True)


def _guard(storage: _Storage, preview: AmendPreview, expected: str) -> None:
    if (str(Path(storage.workdir).resolve()) != preview.repo_path
            or _head(storage) != (expected, preview.branch)):
        raise GitError("Repository, branch or HEAD changed. Review the current commit again.")


def _validate_snapshot(storage: _Storage, preview: AmendPreview) -> None:
    if _index(storage, preview.sha) != (preview.index_id, preview.staged_paths):
        raise GitError("The staged index changed. Review the new staged changes.")
    if _published(storage, preview.sha) != preview.published_refs:
        raise GitError("Publication status changed. Review the remote branches again.")


def _create_commit(
    storage: _Storage, preview: AmendPreview, message: str, committer: pygit2.Signature,
) -> CommitInfo:
    original, author_zone = _original(storage, preview.sha)
    # write-tree updates cache-tree extensions. Point it at a private copy so
    # the real index is byte-for-byte unchanged, including intent-to-add flags.
    with TemporaryDirectory(dir=storage.path, prefix="git-py-amend-") as directory:
        candidate = Path(directory) / "index"
        shutil.copyfile(Path(storage.path) / "index", candidate)
        tree = _git_with_index(storage, candidate, ["write-tree"]).decode("ascii").strip()
    if isinstance(storage, pygit2.Repository):
        old = storage[pygit2.Oid(hex=preview.sha)]
        sha = str(storage.create_commit(
            None, old.author, committer, message, pygit2.Oid(hex=tree),
            [pygit2.Oid(hex=parent) for parent in original.parents],
        ))
    else:
        offset = abs(committer.offset)
        zone = ("+" if committer.offset >= 0 else "-") + f"{offset // 60:02}{offset % 60:02}"
        env = {
            "GIT_AUTHOR_NAME": original.author_name,
            "GIT_AUTHOR_EMAIL": original.author_email,
            "GIT_AUTHOR_DATE": f"@{original.author_time} {author_zone}",
            "GIT_COMMITTER_NAME": committer.name,
            "GIT_COMMITTER_EMAIL": committer.email,
            "GIT_COMMITTER_DATE": f"@{committer.time} {zone}",
        }
        args = [arg for parent in original.parents for arg in ("-p", parent)]
        sha = _run(
            storage, "-c", "i18n.commitEncoding=UTF-8", "commit-tree", tree, *args,
            input_data=message.encode("utf-8"), env=env,
        ).decode("ascii").strip()
    # Resolve before moving HEAD so an unreadable object cannot be reported
    # as a failed operation after the branch has already been updated.
    return _commit(storage, sha)


def _move(
    storage: _Storage, preview: AmendPreview, expected: str, target: str, action: str,
    *, check_preview: bool = False,
) -> None:
    # A fetch can publish the old tip while the new tree is being written.
    # Undo/Redo deliberately permit unrelated changes to the staged content.
    if check_preview:
        _validate_snapshot(storage, preview)
    ref = f"refs/heads/{preview.branch}" if preview.branch else "HEAD"
    if isinstance(storage, pygit2.Repository) and hasattr(storage, "transaction"):
        with storage.transaction() as transaction:
            transaction.lock_ref("HEAD")
            if ref != "HEAD":
                transaction.lock_ref(ref)
            _guard(storage, preview, expected)
            transaction.set_target(ref, target, message=action)
    else:
        _guard(storage, preview, expected)
        # Updating a ref during native Amend or Undo/Redo must not execute a
        # reference-transaction hook, including after trust was revoked.
        with TemporaryDirectory() as empty:
            _run(storage, "-c", f"core.hooksPath={Path(empty).as_posix()}",
                 "update-ref", "--no-deref", "-m", action, ref, target, expected)


def amend_commit(
    repo: _Repo, message: str, preview: AmendPreview, *, committer: pygit2.Signature | None = None,
) -> CommitInfo:
    """Replace only the reviewed commit using the currently staged tree."""
    if not message or not message.strip() or "\0" in message:
        raise GitError("Enter a non-empty commit message without NUL characters.")
    committer = committer or pygit2.Signature("git-py", "git-py@localhost", int(time.time()), 0)
    with _storage(repo) as storage, _locked_index(storage):
        _guard(storage, preview, preview.sha)
        _validate_snapshot(storage, preview)
        result = _create_commit(storage, preview, message, committer)
        if result.sha != preview.sha:
            _move(storage, preview, preview.sha, result.sha, "commit (amend)", check_preview=True)
        return result


def restore_amend(repo: _Repo, preview: AmendPreview, new_sha: str, *, undo: bool) -> None:
    """Move the same ref between exact IDs. Later staged and working edits survive."""
    expected, target = (new_sha, preview.sha) if undo else (preview.sha, new_sha)
    with _storage(repo) as storage, _locked_index(storage):
        _guard(storage, preview, expected)
        _index(storage, expected)  # Reject unmerged entries even without an operation marker.
        _commit(storage, target)
        _move(storage, preview, expected, target, "undo amend" if undo else "redo amend")
