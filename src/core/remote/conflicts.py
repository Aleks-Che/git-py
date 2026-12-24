"""Inspect active Git operations and resolve individual conflicts over a transport."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

import pygit2

from src.core.conflict_resolution import ConflictSnapshot
from src.core.exceptions import GitError, MergeConflictError
from src.core.remote.file_operations import _new_mode, _supports_executable
from src.core.remote.mutation import run
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import (
    FILE_LIMIT,
    MARKERS,
    OPERATION_INFO,
    CompletedRemoteCommand,
    WorktreeFile,
    check_file_path,
)

_OID = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_UNMERGED = (
    "diff", "--name-only", "--diff-filter=U", "--no-ext-diff", "--no-textconv",
    "--no-renames", "-z", "--",
)
_HEADS = {
    "merge": "MERGE_HEAD", "rebase": "REBASE_HEAD",
    "cherry-pick": "CHERRY_PICK_HEAD", "revert": "REVERT_HEAD",
}
_UNSUPPORTED = "Finish this Git operation on the server and refresh the repository."
_STALE = "The conflict or file changed on the server. Reopen it before saving."
_Entry = tuple[str, int] | None


def _paths(data: bytes) -> list[str]:
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise GitError("Incomplete conflict list from the server.")
    return [p.decode("utf-8", "surrogateescape") for p in data[:-1].split(b"\0")]


def conflicting_paths(repo: RemoteRepositoryManager) -> list[str]:
    """Always reread the index. Another client may already have staged a resolution."""
    return _paths(repo._git(list(_UNMERGED)).stdout)


def _stages(repo: RemoteRepositoryManager) -> frozenset[bytes]:
    return frozenset(filter(None, repo._git(["ls-files", "-u", "-z", "--"]).stdout.split(b"\0")))


def remember_stash_conflict(repo: RemoteRepositoryManager, error: MergeConflictError) -> None:
    if error.source_oid and error.target_oid and error.target_branch:
        repo.stash_conflict = (
            error.source_oid, (error.target_oid, error.target_branch), _stages(repo),
        )


def _metadata(result: CompletedRemoteCommand) -> dict[str, bytes] | None:
    if result.returncode == 65:
        return None  # Unsafe, unreadable or oversized control file.
    result.raise_for_status()
    data = result.stdout
    records = {}
    while data:
        name, _, data = data.partition(b"\0")
        size, sep, data = data.partition(b"\0")
        if (not name.isascii() or not sep or not size.isdigit() or len(size) > 10
                or len(data) < int(size)):
            return None
        value, data = data[:int(size)], data[int(size):]
        key = name.decode("ascii")
        if key in records or b"\0" in value:
            return None
        records[key] = value
    return records


def _oid(value: bytes) -> str:
    oid = value.rstrip(b"\r\n")
    return oid.decode("ascii") if _OID.fullmatch(oid) and oid.strip(b"0") else ""


def _safe_rebase(files: dict[str, bytes]) -> bool:
    """Only resume a plain linear pick sequence. Never run arbitrary todo commands."""
    if any(f"rebase-merge/{name}" in files for name in (
        "autostash", "update-refs", "strategy_opts", "refs-to-delete", "gpg_sign_opt",
    )):
        return False
    if files.get("rebase-merge/strategy", b"ort").strip() not in (b"ort", b"recursive"):
        return False
    todo = files.get("rebase-merge/git-rebase-todo")
    if todo is None:
        return False
    return all(
        re.fullmatch(rb"(?:p|pick)[ \t]+[a-f0-9]{4,64}(?:[ \t].*)?|noop|#.*", line.strip())
        for line in todo.split(b"\n") if line.strip()
    )


def read_conflict_state(repo: RemoteRepositoryManager) -> dict | None:
    """Get fresh operation identity and paths in one batch, including after external edits."""
    if repo.is_bare:
        return None
    if not repo.is_open:
        raise GitError("Open a working tree first.")
    markers, info, head, ref, paths = repo._batch((
        MARKERS, OPERATION_INFO, ("rev-parse", "--verify", "--quiet", "HEAD"),
        ("symbolic-ref", "--quiet", "HEAD"), _UNMERGED,
    ))
    markers.raise_for_status()
    paths.raise_for_status()
    for result in (head, ref):
        if result.returncode != 1:
            result.raise_for_status()
    active = set(markers.stdout.decode("ascii", "replace").splitlines())
    unresolved = _paths(paths.stdout)
    if not active & {"rebase-merge", "rebase-apply"}:
        active.discard("REBASE_HEAD")
    if active & {"rebase-merge", "rebase-apply"}:
        operation = "rebase"
    elif active & set(_HEADS.values()):
        operation = next(k for k, v in _HEADS.items() if v in active)
    elif unresolved:
        operation = "conflict"
    else:
        return None
    controls = _metadata(info)
    files = controls or {}
    source = _oid(files.get(_HEADS.get(operation, ""), b""))
    current = _oid(head.stdout)
    branch = ref.stdout.rstrip(b"\r\n").decode("utf-8", "replace") or "HEAD"
    target = branch.removeprefix("refs/heads/")
    original, onto = current, ""
    supported = bool(
        current and controls is not None and "MERGE_AUTOSTASH" not in files
        and "\ufffd" not in branch
        and (branch.startswith("refs/heads/") or branch == "HEAD")
    )
    if operation == "conflict" and not active and repo.stash_conflict:
        source, checkout, stages = repo.stash_conflict
        operation = "stash"
        remaining = _stages(repo)
        supported = bool(
            supported and checkout == (current, target) and remaining and remaining <= stages
        )
    elif operation == "rebase":
        name = files.get("rebase-merge/head-name", b"").rstrip(b"\r\n").decode("utf-8", "replace")
        target = name.removeprefix("refs/heads/") if name.startswith("refs/heads/") else "HEAD"
        original = _oid(files.get("rebase-merge/orig-head", b""))
        onto = _oid(files.get("rebase-merge/onto", b""))
        stopped = _oid(files.get("rebase-merge/stopped-sha", b""))
        source = source or stopped
        supported = bool(
            supported and active in ({"rebase-merge"}, {"rebase-merge", "REBASE_HEAD"})
            and len(original) == len(onto) == len(source) == len(current)
            and ref.returncode == 1
            and ("REBASE_HEAD" not in files or _oid(files["REBASE_HEAD"]) == source)
            and (name == "detached HEAD" or (
                name.startswith("refs/heads/") and "\ufffd" not in name
                and pygit2.reference_is_valid_name(name)
            ))
            and ("rebase-merge/stopped-sha" not in files or stopped == source)
            and _safe_rebase(files)
        )
    else:
        supported = bool(
            supported and len(source) == len(current) and active == {_HEADS.get(operation)}
        )
    server = getattr(repo.transport, "target", None)
    identity = (
        f"{server.from_config}:{server.label}" if server else "", repo.path,
        operation, branch, current, source,
        hashlib.sha256(info.stdout).hexdigest(),
    )
    return {
        "operation": operation, "conflicting_paths": unresolved, "in_progress": True,
        "source_oid": source, "target_oid": original, "target_branch": target, "head_oid": current,
        "identity": identity, "safe_rebase": supported and operation == "rebase",
        "onto_oid": onto, "unsupported": "" if supported else _UNSUPPORTED,
    }


@dataclass(frozen=True)
class RemoteConflictSnapshot(ConflictSnapshot):
    """Distinguish a missing side from a present empty blob when choosing a version."""

    ours_missing: bool = False
    theirs_missing: bool = False


def _conflict_entries(
    repo: RemoteRepositoryManager, path: str,
) -> tuple[dict, list[_Entry]]:
    check_file_path(path)
    state = read_conflict_state(repo)
    if not state or path not in state["conflicting_paths"]:
        raise GitError("This file is no longer conflicted. Refresh the repository.")
    if state["unsupported"]:
        raise GitError(_UNSUPPORTED)
    result = repo._git(["--literal-pathspecs", "ls-files", "-u", "-z", "--", path])
    data = result.stdout
    if not data or not data.endswith(b"\0"):
        raise GitError(_STALE)
    stages: list[_Entry] = [None, None, None]
    for row in data[:-1].split(b"\0"):
        header, _, name = row.partition(b"\t")
        fields = header.split()
        if (len(fields) != 3 or fields[2] not in (b"1", b"2", b"3") or not _OID.fullmatch(fields[1])
                or name.decode("utf-8", "surrogateescape") != path):
            raise GitError("Cannot verify the index stages for this file.")
        mode, oid, stage = fields
        if mode not in (b"100644", b"100755"):
            raise GitError("Resolve symbolic-link and submodule conflicts on the server.")
        index = int(stage) - 1
        if stages[index] is not None:
            raise GitError(_STALE)
        stages[index] = (oid.decode("ascii"), int(mode, 8))
    return state, stages


def _identity(
    state: dict, path: str, stages: list[_Entry], file: WorktreeFile | None,
) -> tuple[str, ...]:
    return (
        *state["identity"], path, str(file.mode) if file is not None else "",
        *(f"{entry[0]}:{entry[1]}" if entry else "" for entry in stages),
    )


def load_conflict(repo: RemoteRepositoryManager, path: str) -> RemoteConflictSnapshot:
    """Read immutable blobs pinned by ls-files, with limits checked before download."""
    state, stages = _conflict_entries(repo, path)
    oids = [entry[0] for entry in stages if entry]
    sizes = repo._batch([("cat-file", "-s", oid) for oid in oids])
    for result in sizes:
        result.raise_for_status()
        if (not re.fullmatch(rb"[0-9]{1,20}\n?", result.stdout)
                or int(result.stdout) > FILE_LIMIT):
            raise GitError("Conflict versions must not exceed 16 MiB per side.")
    blobs = repo._batch([("cat-file", "blob", oid) for oid in oids])
    for result, size in zip(blobs, sizes, strict=True):
        result.raise_for_status()
        if len(result.stdout) != int(size.stdout):
            raise GitError("Incomplete conflict data from the server.")
    values = iter(blobs)
    content = [next(values).stdout if entry else b"" for entry in stages]
    file = repo.transport.read_worktree_snapshot(path, timeout=repo.timeout)
    source = state["source_oid"]
    ours = "HEAD" if state["operation"] == "rebase" else state["target_branch"]
    theirs = "Before reverted changes" if state["operation"] == "revert" else "Incoming"
    if state["operation"] == "stash":
        theirs = "Stash"
    ours_label = f"{ours} · {state['head_oid'][:12]}" + (" · deleted" if not stages[1] else "")
    theirs_label = f"{theirs} · {source[:12]}" + (" · deleted" if not stages[2] else "")
    return RemoteConflictSnapshot(
        path, *content, ours_label, theirs_label,
        _identity(state, path, stages, file), file.data if file else None,
        ours_missing=stages[1] is None, theirs_missing=stages[2] is None,
    )


def resolve_conflict(
    repo: RemoteRepositoryManager, snapshot: ConflictSnapshot | str,
    data: bytes | str | None = None, *, side: str | None = None,
) -> None:
    """Publish one exact resolution and stage it. Roll back only our own file on failure."""
    if isinstance(snapshot, str):
        snapshot = load_conflict(repo, snapshot)
    path = snapshot.path
    state, stages = _conflict_entries(repo, path)
    transport = repo.transport
    before = transport.read_worktree_snapshot(path, timeout=repo.timeout)
    if (_identity(state, path, stages, before) != snapshot.identity
            or (before.data if before else None) != snapshot.worktree):
        raise GitError(_STALE)
    selected = None
    if side is not None:
        if data is not None or side not in ("ours", "theirs"):
            raise GitError("Choose one side or supply the resolved contents.")
        selected = stages[1 if side == "ours" else 2]
        # A chosen index blob may have a different worktree representation
        # (e.g. .gitattributes requesting CRLF). Stage that exact OID below.
        if selected:
            data = repo._git(["cat-file", "--filters", f"--path={path}", selected[0]]).stdout
    elif isinstance(data, str):
        data = snapshot.encode(data)
    if data is not None and not isinstance(data, bytes):
        raise GitError("Expected text or binary conflict contents.")
    mode = before.mode if before else _new_mode(repo)
    if selected and _supports_executable(repo):
        # Keep user/group permissions but honour the selected Git executable bit.
        mode = mode | ((mode & 0o444) >> 2) if selected[1] == 0o100755 else mode & ~0o111
    after = WorktreeFile(data, mode) if data is not None else None
    changed = before != after
    if changed:
        transport.replace_worktree_file(path, before, after, timeout=repo.timeout)
    try:
        # A concurrent Git client might have staged this path during the transfer.
        current, entries = _conflict_entries(repo, path)
        saved = transport.read_worktree_snapshot(path, timeout=repo.timeout)
        if current["identity"] != state["identity"] or entries != stages or saved != after:
            raise GitError(_STALE)
        if selected:
            args = ["--add", "--cacheinfo", f"{selected[1]:o},{selected[0]},{path}"]
        else:
            args = ["--add" if after is not None else "--force-remove", "--", path]
        run(repo, ["update-index", *args])
    except GitError:
        if changed:
            try:
                # If SSH disconnected after Git wrote the index, restoring
                # conflict markers over a successful resolution would be wrong.
                current, entries = _conflict_entries(repo, path)
                if current["identity"] != state["identity"] or entries != stages:
                    raise GitError(_STALE)
                transport.replace_worktree_file(path, after, before, timeout=repo.timeout)
            except GitError:
                raise GitError(
                    "Cannot confirm the resolution. Check the server before retrying."
                ) from None
        raise
    repo.refresh_after_write()


write_resolution = resolve_conflict
