"""Guarded stash operations on an SSH checkout."""
from __future__ import annotations

import re

import pygit2

from src.core.exceptions import DirtyWorkTreeError, GitError, MergeConflictError, StashSaveError
from src.core.models import StashInfo
from src.core.remote import parsers
from src.core.remote.conflicts import conflicting_paths
from src.core.remote.file_operations import review_discard
from src.core.remote.index_operations import Entry, IndexChange, _entry, _paths
from src.core.remote.mutation import ensure_writable, run, verify_snapshot
from src.core.remote.ref_operations import (
    _default_signature,
    _identity,
    _oid,
    check_ref_locks,
    check_tree_index,
    ensure_no_collisions,
)
from src.core.remote.repository import _LOG_OPTIONS, RemoteRepositoryManager
from src.core.remote.sequences import _options as _merge_options
from src.core.remote.transport import FILE_LIMIT

_CHANGED = "The stash list changed. Refresh and review the selected stash."
_DIFF = ("--no-renames", "--no-ext-diff", "--no-textconv")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def list_stashes(repo: RemoteRepositoryManager) -> list[StashInfo]:
    """Read the current reflog, independent of the last graph refresh."""
    result = repo._git(["stash", "list", *_LOG_OPTIONS, f"--format={parsers.STASH_FORMAT}"])
    return parsers.parse_stashes(result.stdout)[0]


def stash_oid_at(repo: RemoteRepositoryManager, index: int) -> str | None:
    if type(index) is not int or index < 0:
        return None
    entries = list_stashes(repo)
    return entries[index].sha if index < len(entries) else None


def find_stash_index_by_oid(repo: RemoteRepositoryManager, oid: str) -> int | None:
    if not isinstance(oid, str) or not _OID.fullmatch(oid.lower()):
        return None
    return next((e.index for e in list_stashes(repo) if e.sha == oid.lower()), None)


def _options(repo: RemoteRepositoryManager) -> list[str]:
    signature = _default_signature(repo)
    _identity(signature)
    return ["-c", f"user.name={signature.name}", "-c", f"user.email={signature.email}"]


def _message(message: str) -> str:
    if not isinstance(message, str) or "\0" in message:
        raise GitError("Use a text stash message without NUL.")
    try:
        message.encode("utf-8")
    except UnicodeError:
        raise GitError("Use a UTF-8 stash message.") from None
    return message.strip() or "WIP"


def _selection(repo: RemoteRepositoryManager, index: int, expected_oid: str | None) -> str:
    if type(index) is not int or index < 0:
        raise GitError("Select an existing stash.")
    if expected_oid is None:
        entries = repo.stash_list
        if index >= len(entries):
            raise GitError("Select an existing stash.")
        expected_oid = entries[index].sha
    ensure_writable(repo)
    entries = repo.stash_list
    if index >= len(entries) or entries[index].sha != expected_oid:
        raise GitError(_CHANGED)
    return expected_oid


def _drop(repo: RemoteRepositoryManager, index: int, sha: str, options: list[str]) -> None:
    # Git only accepts reflog positions for drop. Validate the position again
    # immediately before deletion, including after a potentially long apply.
    ref = f"refs/stash@{{{index}}}"
    current = repo._git(["rev-parse", "--verify", "--quiet", ref], check=False)
    if current.returncode or _oid(current.stdout) != sha:
        raise GitError(_CHANGED)
    run(repo, [*options, "stash", "drop", "--quiet", ref])
    repo.refresh_after_write()


def stash_drop(
    repo: RemoteRepositoryManager, index: int = 0, *, expected_oid: str | None = None,
) -> None:
    sha = _selection(repo, index, expected_oid)
    _drop(repo, index, sha, _options(repo))


def restore_stash(repo: RemoteRepositoryManager, sha: str, message: str = "WIP (restored)") -> None:
    """Reinsert the exact commit via Git's public store operation."""
    message = _message(message)
    ensure_writable(repo)
    if not isinstance(sha, str) or not _OID.fullmatch(sha):
        raise GitError("Expected a complete stash object ID.")
    commit = repo.get_commit(sha)
    if (commit.sha != sha or len(commit.parents) not in (2, 3)
            or repo.get_commit(commit.parents[1]).parents != [commit.parents[0]]):
        raise GitError("The selected object is not a stash.")
    options = _options(repo)
    if stash_oid_at(repo, 0) == sha:
        raise GitError("This stash is already on top of the list.")
    run(repo, [*options, "stash", "store", "-m", message, sha])
    if stash_oid_at(repo, 0) != sha:
        raise GitError(_CHANGED)
    repo.refresh_after_write()


def _changes(data: bytes) -> dict[str, tuple[Entry, Entry]]:
    """Decode diff-tree --raw -z with rename detection disabled."""
    changes = {}
    if not data:
        return changes
    fields = data[:-1].split(b"\0")
    if not data.endswith(b"\0") or len(fields) % 2:
        raise GitError("Incomplete stash file list from the server.")
    for metadata, raw_path in zip(fields[::2], fields[1::2], strict=True):
        parts = metadata.removeprefix(b":").split()
        if len(parts) != 5 or parts[4] not in (b"A", b"D", b"M", b"T"):
            raise GitError("Invalid stash file entry.")
        old_mode, mode, old_oid, oid, action = parts
        before = None if action == b"A" else _entry(old_oid, old_mode, links=False)
        after = None if action == b"D" else _entry(oid, mode, links=False)
        changes[raw_path.decode("utf-8", "surrogateescape")] = before, after
    if changes:
        _paths(changes)
    return changes


def _apply(
    repo: RemoteRepositoryManager, index: int, expected_oid: str | None, *, pop: bool,
) -> None:
    sha = _selection(repo, index, expected_oid)
    commit = repo.get_commit(sha)
    if len(commit.parents) not in (2, 3):
        raise GitError("The selected entry is not a stash.")
    changed = ["diff-tree", "-r", "--no-commit-id", "--raw", "--no-abbrev", "-z",
               *_DIFF, commit.parents[0]]
    queries = [
        ["ls-files", "--others", "-z", "--"],
        [*changed, sha, "--"],
        [*changed, commit.parents[1], "--"],
    ]
    if len(commit.parents) == 3:
        queries.append(["ls-tree", "-r", "--name-only", "-z", commit.parents[2], "--"])
    checks = repo._batch(queries)
    for result in checks:
        result.raise_for_status()
        if result.stdout and not result.stdout.endswith(b"\0"):
            raise GitError("Incomplete file list from the server.")
    working, staged = (_changes(result.stdout) for result in checks[1:3])
    # Plain pop loses edits present only in the index. Git's --index can
    # reset *other* staged paths on failure. Replay only the split versions,
    # pinned to the original base (newly added files are staged by apply).
    prior, desired = {}, {}
    for path, (base, selected) in staged.items():
        final = working[path][1] if path in working else base
        if selected != final:
            prior[path] = base or final
            desired[path] = selected
    # ls-files --others includes ignored files, unlike status. Checking both
    # directions also protects a directory obstructing an incoming file.
    affected = b"".join(p.encode() + b"\0" for p in working.keys() | staged.keys())
    if len(checks) == 4:
        affected += checks[3].stdout
    ensure_no_collisions(checks[0].stdout, affected)
    options = _merge_options(repo)
    verify_snapshot(repo)
    repo.write_verified = False
    dirty = b"\0".join(p.encode("utf-8", "surrogateescape") for p in repo.get_raw_status())
    try:
        ensure_no_collisions(dirty, affected)
    except DirtyWorkTreeError:
        raise DirtyWorkTreeError("Save changes to the affected files before applying.") from None
    entries = repo.stash_list
    if index >= len(entries) or entries[index].sha != sha:
        raise GitError(_CHANGED)
    # Pin the apply to the selected object, never to a mutable list position.
    # Do not let rename detection redirect the stash to a different file.
    result = run(repo, [
        *options, "-c", "merge.renames=false", "-c", "diff.renames=false",
        "-c", "stash.index=false", "stash", "apply", "--quiet", sha,
    ], check=False)
    if result.returncode:
        if paths := conflicting_paths(repo):
            head, branch = repo.head_info()
            repo.refresh_after_write()
            raise MergeConflictError(
                "Stash produced conflicts. The stash was kept.", conflicting_paths=paths,
                source_oid=sha, target_oid=head, target_branch=branch,
            )
        result.raise_for_status(["stash", "apply"])
    if desired:
        try:
            IndexChange(repo.head_info(), prior, desired).restore(repo, undo=False, refresh=False)
        except GitError as exc:
            raise GitError(
                "Stash applied to the working tree, but the index changed. The stash was kept.",
            ) from exc
    if pop:
        try:
            ensure_writable(repo)
            _drop(repo, index, sha, options)
        except GitError as exc:
            raise GitError("Stash applied. Check the stash list before retrying.") from exc
    else:
        repo.refresh_after_write()


def stash_apply(
    repo: RemoteRepositoryManager, index: int = 0, *, expected_oid: str | None = None,
) -> None:
    _apply(repo, index, expected_oid, pop=False)


def stash_pop(
    repo: RemoteRepositoryManager, index: int = 0, *, expected_oid: str | None = None,
) -> None:
    _apply(repo, index, expected_oid, pop=True)


def _saved_oid(
    repo: RemoteRepositoryManager, before: list[str], message: str,
) -> str | None:
    entries = list_stashes(repo)
    if not entries or [entry.sha for entry in entries[1:]] != before:
        return None
    latest = entries[0]
    # Do not claim a stash written by another client after our SSH reply
    # was lost. Git compresses whitespace in the reflog (including newlines).
    if (latest.sha in before or latest.parent_sha != repo.head_info()[0]
            or not " ".join(latest.message.split()).endswith(": " + " ".join(message.split()))):
        return None
    return latest.sha


def _save_error(oid: str | None) -> StashSaveError:
    message = (
        f"Stash {oid[:12]} was saved. Check that the working tree was cleaned up."
        if oid else "Stash save failed. Check the working tree and stash list."
    )
    return StashSaveError(message, details=message, saved_oid=oid)


def _push(
    repo: RemoteRepositoryManager, message: str, include_untracked: bool,
    paths: list[str] | None, *, staged: bool,
) -> str | None:
    message = _message(message)
    ensure_writable(repo)
    if not repo.head_info()[0]:
        raise GitError("Create the first commit before stashing changes.")
    status = repo.get_raw_status()
    if staged:
        names = [entry.split(b" ", 2)[2].decode("utf-8", "surrogateescape")
                 for entry in repo.index_signature]
    else:
        names = [p for p in (status if paths is None else _paths(paths)) if status.get(p)
                 and (include_untracked or status[p] != pygit2.GIT_STATUS_WT_NEW)]
    if not names:
        return None
    for path in names:
        if status[path] & pygit2.GIT_STATUS_INDEX_DELETED:
            if repo.transport.read_worktree_snapshot(path, timeout=repo.timeout) is not None:
                raise DirtyWorkTreeError("A new file blocks a staged deletion. Move it aside.")
    if paths is not None:
        return _save_files(repo, names, message)

    options = _options(repo)
    # No user pathspecs are passed here. Git's own stash helper uses :/
    # for clean. With --literal-pathspecs Git 2.39 leaves untracked files
    # behind despite returning success.
    args = [*options, "--no-literal-pathspecs", "stash", "push", "--quiet", "-m", message]
    if staged:
        args.append("--staged")
        # Git can save the index and *then* fail to remove the staged patch
        # from a file changed on both sides. Check for overlap before saving.
        work = (pygit2.GIT_STATUS_WT_MODIFIED | pygit2.GIT_STATUS_WT_DELETED
                | pygit2.GIT_STATUS_WT_TYPECHANGE)
        if any(status[name] & work for name in names):
            patch = repo._git(["diff", "--cached", "--binary", *_DIFF, "--"]).stdout
            check = repo._git(["apply", "--reverse", "--check"], stdin_bytes=patch, check=False)
            if check.returncode:
                raise DirtyWorkTreeError(
                    "Staged and unstaged changes overlap. Stash the entire file instead.",
                )
    elif include_untracked:
        args.append("--include-untracked")
    verify_snapshot(repo)
    repo.write_verified = False
    if repo.get_raw_status() != status:
        raise GitError("Files changed before stashing. Review the working tree.")
    if not staged:
        # Whole-tree stash cleanup resets even assume-unchanged files that
        # were omitted from both the captured selection and the stash itself.
        check_tree_index(repo, require_clean=False)
        check_ref_locks(repo, repo.head_info()[0])
    before = [s.sha for s in repo.stash_list]
    try:
        result = run(repo, args, check=False)
    except GitError as exc:
        # A lost SSH reply may arrive after Git saved the stash on disk.
        try:
            observed = _saved_oid(repo, before, message)
        except GitError:
            raise exc from None
        if observed:
            raise _save_error(observed) from exc
        raise
    saved = _saved_oid(repo, before, message)
    if result.returncode:
        repo.refresh_after_write()
        raise _save_error(saved)
    if not saved:
        raise GitError("Cannot verify the saved stash. Check the working tree and stash list.")
    repo.refresh_after_write()
    return saved


def stash_push(
    repo: RemoteRepositoryManager, message: str = "WIP", include_untracked: bool = True,
    paths: list[str] | None = None,
) -> str | None:
    return _push(repo, message, include_untracked, paths, staged=False)


def stash_push_staged(
    repo: RemoteRepositoryManager, message: str = "WIP staged",
) -> str | None:
    return _push(repo, message, False, None, staged=True)


def stash_single_file(repo: RemoteRepositoryManager, path: str) -> str | None:
    return stash_push(repo, f"WIP: {path}", paths=[path])


def _tree(
    repo: RemoteRepositoryManager, base: str | None, changes: dict[str, tuple[str, int] | None],
) -> str:
    """Replace only the selected leaves, retaining untouched subtrees by OID."""
    entries = {}
    if base:
        data = repo._git(["ls-tree", "-z", base]).stdout
        if data and not data.endswith(b"\0"):
            raise GitError("Incomplete tree response from the server.")
        for line in data.split(b"\0")[:-1]:
            header, _, name = line.partition(b"\t")
            if not name or name in entries:
                raise GitError("Invalid tree response from the server.")
            entries[name] = header
    folders = {}
    for path, entry in changes.items():
        name, _, rest = path.partition("/")
        raw = name.encode()
        if rest:
            folders.setdefault(raw, {})[rest] = entry
        elif entry:
            entries[raw] = f"{entry[1]:o} blob {entry[0]}".encode()
        else:
            entries.pop(raw, None)
    for folder, edits in folders.items():
        original = None
        if folder in entries:
            if not entries[folder].startswith(b"040000 tree "):
                raise GitError("A file conflicts with the selected directory.")
            original = _oid(entries[folder][12:])
        tree = _tree(repo, original, edits)
        if tree:
            entries[folder] = f"040000 tree {tree}".encode()
        else:
            entries.pop(folder, None)
    if not entries:
        return ""
    records = [header + b"\t" + name for name, header in entries.items()]
    tree = _oid(run(repo, ["mktree", "-z"], stdin_bytes=b"\0".join(records) + b"\0").stdout)
    if sorted(repo._git(["ls-tree", "-z", tree]).stdout.split(b"\0")) != sorted([*records, b""]):
        raise GitError("Cannot verify all entries in the selected tree.")
    return tree


def _save_files(repo: RemoteRepositoryManager, names: list[str], message: str) -> str | None:
    """Git stash push -- path also captures unrelated staged entries in both trees.

    Build Git's usual stash shape from HEAD plus the selected entries without
    swapping out the live index, then clean only the bytes we actually saved.
    """
    checkout = review_discard(repo, names, max_backup_bytes=FILE_LIMIT)
    if not checkout:
        return None
    options = _options(repo)
    head, branch = repo.head_info()
    filemode = repo._git(["config", "--bool", "--get", "core.filemode"], check=False)
    if filemode.returncode != 1:
        filemode.raise_for_status()
    trust_mode = filemode.stdout.strip() != b"false"
    index, files, untracked = {}, {}, {}
    for change in checkout.changes:
        path, before = change.path, change.before
        tracked = change.index is not None or change.head is not None
        if tracked:
            index[path] = change.index
        if before is None:
            files[path] = None
            continue
        oid = _oid(run(
            repo, ["hash-object", "-w", f"--path={path}", "--stdin"], stdin_bytes=before.data,
        ).stdout)
        working = repo._git(["cat-file", "--filters", f"--path={path}", oid])
        if (working.stdout != before.data
                and repo._git(["cat-file", "blob", oid]).stdout != before.data):
            raise GitError("Git cannot reproduce the exact selected file. Check its encoding.")
        mode = change.index[1] if change.index else 0o100644
        if trust_mode:
            mode = 0o100755 if before.mode & 0o100 else 0o100644
        (files if tracked else untracked)[path] = (oid, mode)

    def commit(tree: str, parents: list[str], text: str) -> str:
        if not tree:
            tree = _oid(run(repo, ["mktree"], stdin_bytes=b"").stdout)
        args = [*options, "commit-tree", tree, *(arg for oid in parents for arg in ("-p", oid))]
        return _oid(run(repo, args, stdin_bytes=(text + "\n").encode()).stdout)

    subject = f"On {branch}: {message}"
    index_commit = commit(_tree(repo, head, index), [head], f"index on {branch}")
    parents = [head, index_commit]
    if untracked:
        parents.append(commit(_tree(repo, None, untracked), [], f"untracked files on {branch}"))
    stash = commit(_tree(repo, head, files), parents, subject)
    restore_stash(repo, stash, subject)
    try:
        checkout.apply(repo, undo=False)
    except GitError as exc:
        raise _save_error(stash) from exc
    return stash
