"""Git mutations for one remote checkout. All reads and writes stay on its transport."""
from __future__ import annotations

import re
import time

import pygit2

from src.core.branch_deletion import BranchSettings
from src.core.exceptions import DirtyWorkTreeError, GitError, InvalidRefError
from src.core.models import CommitInfo
from src.core.remote.mutation import ensure_writable, run
from src.core.remote.repository import RemoteRepositoryManager

_OID = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def _oid(output: bytes) -> str:
    value = output.removesuffix(b"\n")
    if not _OID.fullmatch(value):
        raise GitError("Expected one full object ID from Git.")
    return value.decode("ascii")


def _branch_ref(name: str) -> str:
    ref = f"refs/heads/{name}"
    if (not isinstance(name, str) or name in ("@", "HEAD") or name.startswith("-")
            or "\ufffd" in name or "\x00" in name or not pygit2.reference_is_valid_name(ref)):
        raise InvalidRefError("Invalid local branch name.")
    return ref


def check_ref_locks(
    repo: RemoteRepositoryManager, current: str | None,
    other: tuple[str, str] | None = None,
) -> None:
    """Detect existing locks before Git touches the index or working files.

    A verify-only transaction locks HEAD and its referent without moving them.
    An empty expected value verifies an unborn HEAD. Git still arbitrates
    races when the subsequent command actually moves the refs.
    """
    checks = [f"verify HEAD\0{current or ''}\0"]
    if other and other[1] not in ("HEAD", repo.head_branch):
        checks.append(f"verify {_branch_ref(other[1])}\0{other[0]}\0")
    result = run(repo, ["update-ref", "-z", "--stdin"], stdin_bytes="".join(checks).encode(),
                 check=False)
    if result.returncode == 128 and b"cannot lock ref" in result.stderr.lower():
        raise GitError("A branch changed or is locked. Check the server before retrying.")
    result.raise_for_status()


def check_visible_entries(flags: bytes) -> None:
    """A full-tree cleanup can destroy edits that status and stash cannot see."""
    if any(row and not row.startswith(b"H ") for row in flags.split(b"\0")):
        raise DirtyWorkTreeError("Check assume-unchanged or skip-worktree files first.")


def check_tree_index(repo: RemoteRepositoryManager, *, require_clean: bool) -> None:
    """Check all index flags, including files absent from the status snapshot."""
    queries = [("ls-files", "-v", "-z", "--")]
    if require_clean:
        # An intent-to-add entry appears as WT_NEW in the shared status map.
        # A mixed or hard reset would silently remove it from the index.
        queries.append(("diff", "--cached", "--quiet", "--ita-visible-in-index",
                        "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--"))
    flags, *changes = repo._batch(queries)
    flags.raise_for_status()
    check_visible_entries(flags.stdout)
    if changes:
        if changes[0].returncode == 1:
            raise DirtyWorkTreeError("Check staged or intent-to-add files first.")
        changes[0].raise_for_status()


def branch_tip(repo: RemoteRepositoryManager, name: str) -> str | None:
    _branch_ref(name)
    return next((b.target_sha for b in repo.branches if not b.is_remote and b.name == name), None)


def _require_tip(repo: RemoteRepositoryManager, name: str, expected: str | None) -> str:
    current = branch_tip(repo, name)
    if current is None:
        raise InvalidRefError(f"Unknown branch: {name!r}.")
    if expected != current:
        raise GitError(f"Branch {name!r} changed. Refresh and review the new tip.")
    return current


def _identity(signature: pygit2.Signature) -> str:
    # Preserve both timestamps and timezone offsets, including on an exact Redo.
    name, email = signature.name, signature.email
    if not name or not email or any(c in name + email for c in "\x00\r\n<>"):
        raise GitError("Invalid commit author or committer.")
    sign = "+" if signature.offset >= 0 else "-"
    hours, minutes = divmod(abs(signature.offset), 60)
    if signature.time < 0 or hours > 23:
        raise GitError("Invalid commit timestamp.")
    return f"{name} <{email}> {signature.time} {sign}{hours:02}{minutes:02}"


def _default_signature(repo: RemoteRepositoryManager) -> pygit2.Signature:
    keys = [("config", "--get", key) for key in ("user.name", "user.email")]
    values = repo._batch(keys)
    for args, result in zip(keys, values, strict=True):
        if result.returncode != 1:
            result.raise_for_status(args)
    try:
        name, email = (value.stdout.removesuffix(b"\n").decode() for value in values)
        if not (name.strip() and email.strip()):
            name, email = "git-py", "git-py@localhost"
        return pygit2.Signature(name, email, int(time.time()), 0)
    except (ValueError, pygit2.GitError) as exc:
        raise GitError("Check user.name and user.email on the server.") from exc


def _move_head(
    repo: RemoteRepositoryManager, target: str, action: str,
) -> None:
    old, branch = repo.head_info()
    # Do not dereference HEAD a second time on the server. An external
    # checkout of a different branch at the same commit must never move it.
    ref = "HEAD" if branch == "HEAD" else _branch_ref(branch or repo.head_branch)
    run(repo, [
        "update-ref", "--no-deref", "-m", action, ref, target, old or "0" * len(target),
    ])
    repo.refresh_after_write()


def _check_reviewed_tree(
    repo: RemoteRepositoryManager, commit: str, reviewed: tuple[bytes, ...],
) -> None:
    """Compare the immutable tree with the reviewed index, even on an unborn HEAD.

    An external stager could have changed the index while write-tree was in flight
    and already restored it before another status query.
    """
    raw = repo._git([
        "diff-tree", "--root", "--no-commit-id", "-r", "--raw", "--no-abbrev", "-z",
        "--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
        commit, "--",
    ]).stdout
    records = raw.removesuffix(b"\0").split(b"\0") if raw else []
    staged = []
    for metadata, path in zip(records[::2], records[1::2], strict=False):
        fields = metadata.split()
        if len(fields) != 5:
            raise GitError("Cannot verify the staged files on the server.")
        staged.append(b" ".join((fields[1], fields[3], path)))
    if len(records) % 2 or tuple(sorted(staged)) != reviewed:
        raise GitError("The index changed while saving. Review the staged files again.")


def commit_changes(
    repo: RemoteRepositoryManager,
    message: str,
    author: pygit2.Signature | None = None,
    committer: pygit2.Signature | None = None,
    stage_all: bool = True,
) -> CommitInfo:
    """Create exactly the index tree reviewed by the user, without invoking hooks."""
    if not isinstance(message, str) or not message.strip() or "\0" in message:
        raise GitError("Commit message must be non-empty text without NUL.")
    author = author or _default_signature(repo)
    identity = f"author {_identity(author)}\ncommitter {_identity(committer or author)}"
    reviewed = repo.index_signature
    ensure_writable(repo)
    if reviewed != repo.index_signature:
        raise GitError("The index changed. Review the staged files again.")
    if stage_all:
        run(repo, ["add", "-u", "--", "."])
    head, _ = repo.head_info()
    tree = _oid(run(repo, ["write-tree"]).stdout)
    parent = f"parent {head}\n" if head else ""
    # Match libgit2's literal message and signatures. Send the entire object
    # through stdin so neither the subject nor the body enters the SSH argv.
    data = f"tree {tree}\n{parent}{identity}\n\n{message}".encode()
    commit = _oid(run(repo, ["hash-object", "-t", "commit", "-w", "--stdin"],
                      stdin_bytes=data).stdout)
    if not stage_all:
        _check_reviewed_tree(repo, commit, reviewed)
    result = repo.get_commit(commit)
    _move_head(repo, commit, "commit: git-py")
    return result


def restore_commit(
    repo: RemoteRepositoryManager, previous: str, committed: str, branch: str, *, undo: bool,
) -> None:
    """Move only the reviewed ref. Redo reuses the original object, never a new index."""
    ensure_writable(repo)
    expected, target = (committed, previous) if undo else (previous, committed)
    if repo.head_info() != (expected, branch):
        raise GitError("HEAD changed since the commit. Cannot move it safely.")
    if repo.index_signature and undo:
        raise GitError("The index changed since the commit. Review it before Undo.")
    if not undo:
        _check_index(repo, committed)
    _move_head(repo, target, "undo commit" if undo else "redo commit")


def _check_index(repo: RemoteRepositoryManager, sha: str) -> None:
    args = ["diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv",
            "--ignore-submodules=none", sha, "--"]
    result = repo._git(args, check=False)
    if result.returncode == 1:
        raise GitError("The index changed since the operation. Review it before retrying.")
    result.raise_for_status(args)


def _dirty(repo: RemoteRepositoryManager) -> list[str]:
    return [
        path for path, flags in repo.get_raw_status().items()
        if flags & ~(pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED)
    ]


def _checkout(
    repo: RemoteRepositoryManager, sha: str, branch: str | None,
) -> dict | None:
    dirty = _dirty(repo)
    if dirty:
        return {"dirty_files": dirty}
    check_ref_locks(repo, repo.head_info()[0], (sha, branch) if branch else None)
    # A previous command may have used FORCE locally. SSH never discards
    # newly arrived changes or silently overwrites ignored files on Undo.
    destination = [branch] if branch is not None else ["--detach", sha]
    run(repo, ["checkout", "--no-overwrite-ignore", "--no-guess", *destination, "--"])
    repo.refresh_after_write()
    if not repo.defer_refresh and repo.head_info() != (sha, branch or "HEAD"):
        raise GitError("The checkout changed during the operation. Refresh and review HEAD.")
    return None


def checkout_branch(
    repo: RemoteRepositoryManager, name: str, strategy: int = pygit2.GIT_CHECKOUT_SAFE,
) -> dict | None:
    expected = branch_tip(repo, name)
    ensure_writable(repo)
    return _checkout(repo, _require_tip(repo, name, expected), name)


def checkout_commit(
    repo: RemoteRepositoryManager, sha: str, strategy: int = pygit2.GIT_CHECKOUT_SAFE,
) -> dict | None:
    ensure_writable(repo)
    return _checkout(repo, repo.get_commit(sha).sha, None)


def restore_checkout(
    repo: RemoteRepositoryManager, source: tuple[str, str], target: tuple[str, str],
) -> None:
    ensure_writable(repo)
    if repo.head_info() != source:
        raise GitError("Cannot switch back because HEAD has changed.")
    sha, branch = target
    if branch != "HEAD":
        _require_tip(repo, branch, sha)
    if _checkout(repo, sha, None if branch == "HEAD" else branch):
        raise DirtyWorkTreeError("Cannot check out with uncommitted changes.")


def create_branch(
    repo: RemoteRepositoryManager, name: str, target_sha: str | None = None,
) -> str:
    _branch_ref(name)
    ensure_writable(repo)
    if branch_tip(repo, name):
        raise GitError(f"Branch {name!r} already exists.")
    target = repo.get_commit(target_sha or "HEAD").sha
    run(repo, ["branch", "--no-track", "--", name, target])
    repo.refresh_after_write()
    return name


def local_branch_settings(repo: RemoteRepositoryManager, name: str) -> BranchSettings:
    """Preserve repeated options and distinguish dotted branch names."""
    _branch_ref(name)
    args = ["config", "--local", "--no-includes", "--null", "--get-regexp", r"^branch\."]
    result = repo._git(args, check=False)
    if result.returncode != 1 or result.stdout:
        result.raise_for_status(args)
    section = f"branch.{name}".encode()
    settings = []
    for record in result.stdout.split(b"\0"):
        key, separator, value = record.partition(b"\n")
        if key.rpartition(b".")[0] == section:
            try:
                settings.append((key.decode(), value.decode() if separator else "true"))
            except UnicodeError:
                raise GitError("Cannot back up non-UTF-8 branch settings.") from None
    return tuple(settings)


def restore_branch_settings(
    repo: RemoteRepositoryManager, name: str, settings: BranchSettings,
) -> None:
    if not settings:
        return
    if local_branch_settings(repo, name):
        raise GitError("The restored branch already has settings. Review them before continuing.")
    for key, value in settings:
        run(repo, ["config", "--local", "--add", key, value])
    repo.refresh_after_write()


def delete_branch(
    repo: RemoteRepositoryManager, name: str, force: bool = False,
    *, expected_sha: str | None = None,
) -> str:
    expected = expected_sha if expected_sha is not None else branch_tip(repo, name)
    ensure_writable(repo)
    sha = _require_tip(repo, name, expected)
    head, current = repo.head_info()
    if name == current:
        raise GitError(f"Cannot delete the current branch {name!r}.")
    if not head:
        raise GitError("Cannot review the branch before the first commit.")
    if not force:
        args = ["merge-base", "--is-ancestor", sha, head]
        result = repo._git(args, check=False)
        if result.returncode == 1:
            raise GitError(f"Branch {name!r} has commits not merged into HEAD.")
        result.raise_for_status(args)
    # Git branch -d uses the configured upstream instead of the reviewed HEAD.
    # -D still rejects branches checked out in any worktree, and removes only
    # this branch's local config. Verify the tip immediately before deleting.
    ref = _branch_ref(name)
    tip = repo._git(["for-each-ref", "--format=%(objectname)%00%(symref)", ref]).stdout
    if tip != sha.encode() + b"\0\n":
        raise GitError("Cannot delete a symbolic branch or a branch that has changed.")
    run(repo, ["branch", "-D", "--", name])
    repo.refresh_after_write()
    return sha


def rename_branch(
    repo: RemoteRepositoryManager, old_name: str, new_name: str, force: bool = False,
) -> str:
    expected = branch_tip(repo, old_name)
    destination = branch_tip(repo, new_name)
    ensure_writable(repo)
    _require_tip(repo, old_name, expected)
    if old_name == new_name or (destination and not force):
        raise GitError(f"Branch {new_name!r} already exists.")
    if branch_tip(repo, new_name) != destination:
        raise GitError("The destination branch changed. Review it before renaming.")
    if destination:
        if local_branch_settings(repo, new_name):
            raise GitError("The destination branch has local settings and cannot be overwritten.")
    elif local_branch_settings(repo, new_name):
        raise GitError("Settings already exist for the destination branch.")
    run(repo, ["branch", "-M" if destination else "-m", "--", old_name, new_name])
    repo.refresh_after_write()
    return new_name


def ensure_safe_tree_update(
    repo: RemoteRepositoryManager, target: str | None, action: str,
) -> None:
    """Include ignored files. A hard reset can remove a whole obstructing directory."""
    if _dirty(repo):
        raise DirtyWorkTreeError(f"Cannot {action} with uncommitted changes.")
    if not target:
        return
    others, tree = repo._batch((
        ("ls-files", "--others", "-z", "--"),
        ("ls-tree", "-r", "--name-only", "-z", target),
    ))
    others.raise_for_status()
    tree.raise_for_status()
    ensure_no_collisions(others.stdout, tree.stdout)


def ensure_no_collisions(others: bytes, paths: bytes) -> None:
    """Check NUL-delimited paths, including both file/directory conflicts."""
    if not others or not paths:
        return
    destinations = set(paths.rstrip(b"\0").split(b"\0"))
    directories = set()
    for dest in destinations:
        while b"/" in dest:
            dest = dest.rpartition(b"/")[0]
            directories.add(dest)
    for source in others.rstrip(b"\0").split(b"\0"):
        source = source.rstrip(b"/")
        if source in directories:
            raise DirtyWorkTreeError("An untracked or ignored file blocks the target directory.")
        while source:
            if source in destinations:
                raise DirtyWorkTreeError("An untracked or ignored file would be lost.")
            source = source.rpartition(b"/")[0]


def reset(repo: RemoteRepositoryManager, target: str, mode: str = "mixed") -> None:
    """Require a clean index for mixed resets and a clean checkout for hard resets."""
    if mode not in ("soft", "mixed", "hard"):
        raise GitError("Invalid reset mode. Choose soft, mixed or hard.")
    ensure_writable(repo)
    if not repo.head_info()[0]:
        raise GitError("Cannot reset an unborn HEAD.")
    sha = repo.get_commit(target).sha
    if mode == "soft":
        _move_head(repo, sha, "reset: git-py")
        return
    if repo.index_signature:
        raise DirtyWorkTreeError("Uncommitted staged changes would be lost in this reset.")
    if mode == "hard":
        ensure_safe_tree_update(repo, sha, "reset")
    check_tree_index(repo, require_clean=True)
    check_ref_locks(repo, repo.head_info()[0])
    # From a clean checkout --keep reaches the same tree as --hard and
    # additionally refuses concurrent local modifications during the switch.
    run(repo, ["reset", "--keep" if mode == "hard" else "--mixed", sha, "--"])
    repo.refresh_after_write()
