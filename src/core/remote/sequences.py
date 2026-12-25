"""Non-interactive Git history operations on a server working tree."""
from __future__ import annotations

import pygit2

from src.core.exceptions import (
    DirtyWorkTreeError,
    GitError,
    MergeConflictError,
    RebaseConflictError,
)
from src.core.models import CommitInfo
from src.core.operations import RebaseContinueResult
from src.core.remote.conflicts import read_conflict_state
from src.core.remote.mutation import ensure_writable, run
from src.core.remote.ref_operations import (
    _default_signature,
    _identity,
    _move_head,
    _oid,
    branch_tip,
    check_ref_locks,
    check_tree_index,
    checkout_branch,
    ensure_no_collisions,
    ensure_safe_tree_update,
)
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import CompletedRemoteCommand

# Keep all sequence steps non-interactive, including commands run by Git itself.
_OPTIONS = (
    "core.editor=true", "core.commentChar=#", "sequence.editor=true", "rerere.enabled=false",
    "merge.autoStash=false", "merge.stat=false",
    "rebase.backend=merge", "rebase.updateRefs=false", "rebase.autoSquash=false",
    "rebase.autoStash=false", "rebase.rebaseMerges=false", "rebase.instructionFormat=%s",
    "commit.status=false", "commit.verbose=false", "maintenance.auto=false",
)
_ID = tuple[str, ...]


def _options(repo: RemoteRepositoryManager, *, merging_into: str | None = None) -> list[str]:
    """Never start a configured external merge driver or a custom branch strategy."""
    args = ["config", "--null", "--name-only", "--get-regexp",
            r"^(merge\..*\.driver|branch\..*\.mergeoptions)$"]
    result = repo._git(args, check=False)
    if result.returncode != 1:
        result.raise_for_status(args)
    keys = result.stdout.split(b"\0")
    if any(key.startswith(b"merge.") for key in keys):
        raise GitError("External merge drivers are not supported over SSH.")
    if merging_into and f"branch.{merging_into}.mergeoptions".encode() in keys:
        raise GitError("Check the branch's custom merge options before merging over SSH.")
    if merging_into:
        verify = repo._git(["config", "--bool", "--get", "merge.verifySignatures"], check=False)
        if verify.returncode != 1:
            verify.raise_for_status()
            if verify.stdout.strip() == b"true":
                raise GitError("Signature verification is required. Merge on the server.")
    signature = _default_signature(repo)
    _identity(signature)
    options = (*_OPTIONS, f"user.name={signature.name}", f"user.email={signature.email}")
    return [arg for option in options for arg in ("-c", option)]


def _start(repo: RemoteRepositoryManager, *, branch: bool = False) -> tuple[str, str]:
    ensure_writable(repo)
    head, name = repo.head_info()
    if not head or not name:
        raise GitError("Create the first commit before starting this operation.")
    if branch and name == "HEAD":
        raise GitError("HEAD is detached. Check out a local branch first.")
    ensure_safe_tree_update(repo, None, "start this operation")
    check_tree_index(repo, require_clean=True)
    check_ref_locks(repo, head)
    return head, name


def _head(repo: RemoteRepositoryManager) -> str:
    return _oid(repo._git(["rev-parse", "--verify", "HEAD"]).stdout)


def _record_result(
    repo: RemoteRepositoryManager, branch: str, *, possible: tuple[str, ...] = (),
    parents: tuple[str, ...] = (),
) -> str:
    """Pin the completed step before a later UI refresh can observe a different commit."""
    head, symbolic = repo._batch((
        ("rev-list", "--parents", "-1", "HEAD", "--"),
        ("symbolic-ref", "--quiet", "--no-recurse", "HEAD"),
    ))
    head.raise_for_status()
    if symbolic.returncode != 1:
        symbolic.raise_for_status()
    row = tuple(_oid(value) for value in head.stdout.split())
    if (not row or (possible and row[0] not in possible) or (parents and row[1:] != parents)
            or (branch == "HEAD" and symbolic.returncode != 1)
            or (branch != "HEAD" and symbolic.stdout.strip() != f"refs/heads/{branch}".encode())):
        raise GitError("The branch changed during the operation. Check the result on the server.")
    repo.history_result = row[0], branch
    return row[0]


def _failed(
    repo: RemoteRepositoryManager, result: CompletedRemoteCommand, operation: str,
    source: str, target: str, before: str,
) -> None:
    """Only unmerged index entries make a nonzero exit a resolvable conflict."""
    state = read_conflict_state(repo)
    paths = state["conflicting_paths"] if state else []
    if paths:
        if (state["target_oid"], state["target_branch"]) != (before, target):
            raise GitError("The operation changed. Refresh the server checkout.")
        if (operation in ("cherry-pick", "revert") and state["operation"] == "conflict"
                and result.returncode == 1):
            # cherry-pick -n omits CHERRY_PICK_HEAD. Use compare-and-swap
            # so another Git process's marker is never overwritten.
            marker = "CHERRY_PICK_HEAD" if operation == "cherry-pick" else "REVERT_HEAD"
            run(repo, ["update-ref", "--no-deref", marker, source, "0" * len(source)])
        elif state["operation"] != operation:
            raise GitError("Another operation is in progress. Refresh the server checkout.")
        elif operation == "rebase":
            source = state["source_oid"]
        elif state["source_oid"] != source:
            raise GitError("The source changed. Refresh the server checkout.")
        repo.refresh_after_write()
        conflict = RebaseConflictError if operation == "rebase" else MergeConflictError
        raise conflict(
            f"{operation.capitalize()} stopped with conflicts in {len(paths)} file(s).",
            conflicting_paths=paths, source_oid=source, target_branch=target, target_oid=before,
        )
    try:
        result.raise_for_status([operation])
    except (MergeConflictError, RebaseConflictError):
        # The transport can only guess by diagnostic text. There are no
        # unmerged entries, so the file resolver would be misleading.
        raise GitError(f"Git {operation} failed with no unmerged files.") from None


def _check_resolution_paths(repo: RemoteRepositoryManager, state: dict, *, abort: bool) -> None:
    """Continue commits the index. Abort can also destroy unrelated staged work."""
    paths = {record.split(b" ", 2)[2] for record in repo.index_signature}
    if abort and state["operation"] == "rebase":
        # Unlike merge --abort, rebase --abort resets even unstaged files.
        for path, status in repo.get_raw_status().items():
            if not status & (pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED):
                paths.add(path.encode("utf-8", "surrogateescape"))
    paths.difference_update(
        p.encode("utf-8", "surrogateescape") for p in state["conflicting_paths"]
    )
    if not paths:
        return
    source = state["source_oid"]
    compare = ([state["target_oid"], source] if state["operation"] == "merge"
               else ["--root", "-m", source])
    affected = repo._git([
        "diff-tree", "-r", "--no-commit-id", "--name-only", "--no-renames", "-z",
        "--no-ext-diff", "--no-textconv", *compare, "--",
    ])
    if paths.difference(affected.stdout.split(b"\0")):
        raise DirtyWorkTreeError(
            "There are unrelated changes. Move them aside or finish the operation on the server.",
        )


def _require_state(
    repo: RemoteRepositoryManager, operation: str, expected: _ID | None, *, abort: bool = False,
) -> dict:
    if not repo.is_open or repo.is_bare:
        raise GitError("Open the working tree before managing this operation.")
    previous = repo.head_info()
    repo.refresh()
    state = read_conflict_state(repo)
    if not state or state["operation"] != operation:
        raise GitError(f"No {operation} in progress. Refresh the server checkout.")
    if state.get("unsupported"):
        raise GitError(state["unsupported"])
    if (expected is not None and state["identity"] != expected) or previous != repo.head_info():
        raise GitError("The operation changed. Refresh the server checkout.")
    target, before = state["target_branch"], state["target_oid"]
    if operation == "rebase":
        if not state.get("safe_rebase"):
            raise GitError("Cannot safely resume this rebase. Review it on the server.")
        if target != "HEAD" and branch_tip(repo, target) != before:
            raise GitError("The rebased branch moved. Review it before continuing.")
    elif repo.head_info() != (before, target):
        raise GitError("HEAD changed. Refresh the server checkout.")
    if not abort and state["conflicting_paths"]:
        conflict = RebaseConflictError if operation == "rebase" else MergeConflictError
        raise conflict(
            "Resolve the remaining conflicts before continuing.",
            conflicting_paths=state["conflicting_paths"], source_oid=state["source_oid"],
            target_branch=target, target_oid=before,
        )
    _check_resolution_paths(repo, state, abort=abort)
    return state


def _resume_options(repo: RemoteRepositoryManager, state: dict) -> list[str]:
    # Config, author lookup and path checks can each take a round trip.
    # Check the live markers and rebase todo once more before resuming.
    options = _options(repo)
    if read_conflict_state(repo) != state:
        raise GitError("The operation changed. Refresh the server checkout.")
    return options


def _abort(repo: RemoteRepositoryManager, operation: str, expected: _ID | None) -> None:
    state = _require_state(repo, operation, expected, abort=True)
    # Git's rebase --abort resets to the old tip, even over ignored files.
    others, tree = repo._batch((
        ("ls-files", "--others", "-z", "--"),
        ("ls-tree", "-r", "--name-only", "-z", state["target_oid"]),
    ))
    others.raise_for_status()
    tree.raise_for_status()
    ensure_no_collisions(others.stdout, tree.stdout)
    if operation == "rebase":
        # A file added with git add -N appears as WT_NEW too, but belongs
        # to the index. Rebase's hard reset would delete its only copy.
        untracked = set(others.stdout.split(b"\0"))
        if any(flags & pygit2.GIT_STATUS_WT_NEW
               and path.encode("utf-8", "surrogateescape") not in untracked
               for path, flags in repo.get_raw_status().items()):
            raise DirtyWorkTreeError("Cannot abort rebase while intent-to-add files exist.")
    run(repo, [*_resume_options(repo, state), operation, "--abort"])
    repo.refresh_after_write()


def abort_merge(repo: RemoteRepositoryManager, *, expected_identity: _ID | None = None) -> None:
    _abort(repo, "merge", expected_identity)


def abort_rebase(repo: RemoteRepositoryManager, *, expected_identity: _ID | None = None) -> None:
    _abort(repo, "rebase", expected_identity)


def abort_revert(repo: RemoteRepositoryManager, *, expected_identity: _ID | None = None) -> None:
    _abort(repo, "revert", expected_identity)


def abort_cherry_pick(
    repo: RemoteRepositoryManager, *, expected_identity: _ID | None = None,
) -> None:
    _abort(repo, "cherry-pick", expected_identity)


def _message(text: str) -> bytes:
    if not text.strip() or "\0" in text:
        raise GitError("Enter a non-empty commit message.")
    try:
        return text.encode("utf-8")
    except UnicodeError:
        raise GitError("Enter a UTF-8 commit message.") from None


def _commit(
    repo: RemoteRepositoryManager, options: list[str], data: bytes,
    *, author: pygit2.Signature | None = None, merge_parent: str | None = None,
) -> str:
    before, branch = repo.head_info()
    args = [*options, "commit", "--no-verify", "--cleanup=verbatim", "-F", "-"]
    if author:
        identity, seconds, zone = _identity(author).rsplit(" ", 2)
        args.extend([f"--author={identity}", f"--date=@{seconds} {zone}"])
    run(repo, args, stdin_bytes=data)
    parents = (before, merge_parent) if merge_parent else (before,)
    result = _record_result(repo, branch, parents=parents)
    repo.refresh_after_write()
    return result


def merge_branch(
    repo: RemoteRepositoryManager, source: str, target: str | None = None,
    message: str | None = None, no_ff: bool = False, *, previous_merge_oid: str | None = None,
) -> bool:
    """Merge a pinned source into a local branch. Return True for a merge commit."""
    original = repo.get_commit(source).sha
    reviewed = branch_tip(repo, target) if target else repo.head_info()[0]
    _, current = _start(repo, branch=True)
    name = target or current
    before = branch_tip(repo, name)
    if not before or before != reviewed or repo.get_commit(source).sha != original:
        raise GitError("A merge branch changed or is missing. Refresh and retry.")
    data = _message(message or f"Merge {source} into {name}")
    options = _options(repo, merging_into=name)
    ensure_safe_tree_update(repo, original, "merge")
    if current != name:
        ancestor = repo._git(["merge-base", original, before], check=False)
        if ancestor.returncode == 1:
            raise GitError("Cannot merge unrelated histories.")
        ancestor.raise_for_status()
        if checkout_branch(repo, name):
            raise DirtyWorkTreeError("Cannot check out the target with uncommitted changes.")
        if repo.defer_refresh:
            repo.refresh()
        if repo.head_info() != (before, name):
            raise GitError("The merge target changed. Refresh and retry.")
    # --no-commit leaves a true merge ready for a message over stdin. It
    # never pauses an up-to-date or fast-forward merge.
    args = [*options, "merge", "--no-commit", "--no-edit", "--no-overwrite-ignore",
            "--no-ff" if no_ff else "--ff", "--strategy=recursive", original]
    result = run(repo, args, check=False)
    if result.returncode:
        _failed(repo, result, "merge", original, name, before)
    state = read_conflict_state(repo)
    if not state:
        _record_result(repo, name, possible=(before, original))
        repo.refresh_after_write()
        return False
    if (state["unsupported"] or state["operation"] != "merge" or state["source_oid"] != original
            or state["target_oid"] != before or state["target_branch"] != name):
        raise GitError("The merge changed. Refresh and review the result.")
    if previous_merge_oid:
        previous = repo.get_commit(previous_merge_oid)
        if (previous.parents == [before, original]
                and previous.message.rstrip() == data.decode().rstrip()):
            diff = repo._git(["diff", "--cached", "--quiet", "--no-ext-diff",
                              "--no-textconv", previous.sha, "--"], check=False)
            if not diff.returncode:
                run(repo, ["merge", "--quit"])
                _move_head(repo, previous.sha, "redo merge")
                repo.history_result = previous.sha, name
                return True
            if diff.returncode != 1:
                diff.raise_for_status()
    _commit(repo, options, data, merge_parent=original)
    return True


def complete_merge(
    repo: RemoteRepositoryManager, source: str, target: str | None = None,
    message: str | None = None, *, expected_identity: _ID | None = None,
) -> str:
    state = _require_state(repo, "merge", expected_identity)
    name = target or state["target_branch"]
    if name != state["target_branch"] or repo.get_commit(source).sha != state["source_oid"]:
        raise GitError("The merge source or target changed. Refresh before continuing.")
    data = _message(message or f"Merge {source} into {name}")
    return _commit(repo, _resume_options(repo, state), data, merge_parent=state["source_oid"])


def _check_replay_paths(repo: RemoteRepositoryManager, base: str, tip: str) -> None:
    """A replay may recreate a path deleted by a later commit."""
    others = repo._git(["ls-files", "--others", "-z", "--"]).stdout
    if others:
        changed = repo._git([
            "log", "--format=", "--name-only", "-z", "--no-merges", "--no-renames",
            "--no-ext-diff", "--no-textconv", f"{base}..{tip}", "--",
        ]).stdout
        ensure_no_collisions(others, changed)


def rebase_branch(
    repo: RemoteRepositoryManager, upstream: str, *, onto: str | None = None,
) -> None:
    """Replay the current branch on an immutable upstream or an explicit new base."""
    original = repo.get_commit(upstream).sha
    base = repo.get_commit(onto).sha if onto else original
    head, branch = _start(repo, branch=True)
    if repo.get_commit(upstream).sha != original or (onto and repo.get_commit(onto).sha != base):
        raise GitError("A rebase branch changed. Refresh and retry.")
    ensure_safe_tree_update(repo, base, "rebase")
    _check_replay_paths(repo, original, head)
    args = [*_options(repo), "rebase", "--merge", "--no-verify", "--no-autostash"]
    if onto:
        args += ["--onto", base]
    result = run(repo, [*args, original], check=False)
    if result.returncode:
        _failed(repo, result, "rebase", base, branch, head)
    _record_result(repo, branch)
    repo.refresh_after_write()


def complete_rebase_continue(
    repo: RemoteRepositoryManager, *, expected_identity: _ID | None = None,
) -> RebaseContinueResult:
    state = _require_state(repo, "rebase", expected_identity)
    _check_replay_paths(repo, state["onto_oid"], state["target_oid"])
    result = run(repo, [*_resume_options(repo, state), "rebase", "--continue"], check=False)
    if result.returncode:
        try:
            _failed(repo, result, "rebase", state["onto_oid"], state["target_branch"],
                    state["target_oid"])
        except RebaseConflictError:
            return RebaseContinueResult.CONFLICTS_REMAIN
    _record_result(repo, state["target_branch"])
    repo.refresh_after_write()
    return RebaseContinueResult.COMPLETED


def _has_staged_changes(repo: RemoteRepositoryManager) -> bool:
    result = repo._git([
        "diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", "--",
    ], check=False)
    if result.returncode != 1:
        result.raise_for_status()
    return result.returncode == 1


def _finish_pick(
    repo: RemoteRepositoryManager, operation: str, options: list[str], create_commit: bool,
) -> CommitInfo:
    before, branch = repo.head_info()
    if create_commit and _has_staged_changes(repo):
        run(repo, [*options, operation, "--continue"])
        oid = _record_result(repo, branch, parents=(before,))
    else:
        # --quit keeps the resolved index. Choosing our side everywhere can
        # also leave a completely empty pick with nothing to commit.
        run(repo, [*options, operation, "--quit"])
        oid = _record_result(repo, branch, possible=(before,))
    result = repo.get_commit(oid)
    repo.refresh_after_write()
    return result


def cherry_pick(
    repo: RemoteRepositoryManager, sha: str, *, create_commit: bool = False,
) -> CommitInfo:
    source = repo.get_commit(sha)
    head, branch = _start(repo)
    if len(source.parents) > 1:
        raise GitError("Choose a non-merge commit to cherry-pick.")
    ensure_safe_tree_update(repo, source.sha, "cherry-pick")
    options = _options(repo)
    style = "--no-edit" if create_commit else "--no-commit"
    result = run(repo, [*options, "cherry-pick", style, source.sha], check=False)
    if result.returncode:
        _failed(repo, result, "cherry-pick", source.sha, branch, head)
    if not create_commit:
        return _finish_pick(repo, "cherry-pick", options, False)
    commit = repo.get_commit(_record_result(repo, branch, parents=(head,)))
    repo.refresh_after_write()
    return commit


def complete_cherry_pick(
    repo: RemoteRepositoryManager, sha: str, *, expected_identity: _ID | None = None,
    create_commit: bool = True,
) -> CommitInfo:
    state = _require_state(repo, "cherry-pick", expected_identity)
    if state["source_oid"] != repo.get_commit(sha).sha:
        raise GitError("The cherry-pick changed. Refresh before continuing.")
    return _finish_pick(repo, "cherry-pick", _resume_options(repo, state), create_commit)


def _revert(
    repo: RemoteRepositoryManager, sha: str, *, author: pygit2.Signature | None = None,
    mainline: int = 0, create_commit: bool,
) -> CommitInfo:
    source = repo.get_commit(sha)
    head, branch = _start(repo, branch=create_commit)
    if len(source.parents) > 1:
        if type(mainline) is not int or not 1 <= mainline <= len(source.parents):
            raise GitError("Choose the mainline parent when reverting a merge commit.")
    elif mainline:
        raise GitError("A mainline parent is only supported for merge commits.")
    if author:
        _identity(author)
    if source.parents:
        ensure_safe_tree_update(repo, source.parents[(mainline or 1) - 1], "revert")
    options = _options(repo)
    args = [*options, "revert", "--no-commit"]
    if mainline:
        args.extend(["-m", str(mainline)])
    result = run(repo, [*args, source.sha], check=False)
    if result.returncode:
        _failed(repo, result, "revert", source.sha, branch, head)
    if not create_commit:
        return _finish_pick(repo, "revert", options, False)
    if _head(repo) != head:
        raise GitError("HEAD changed while reverting. Refresh the server checkout.")
    if not _has_staged_changes(repo):
        _finish_pick(repo, "revert", options, False)
        raise GitError("The selected commit has no changes to revert on this branch.")
    return _commit_revert(repo, source, options, author)


def _commit_revert(
    repo: RemoteRepositoryManager, source: CommitInfo, options: list[str],
    author: pygit2.Signature | None,
) -> CommitInfo:
    subject = source.message.splitlines()[0] if source.message else source.sha[:7]
    data = _message(f'Revert "{subject}"\n\nThis reverts commit {source.sha}.\n')
    return repo.get_commit(_commit(repo, options, data, author=author))


def revert(repo: RemoteRepositoryManager, sha: str) -> CommitInfo:
    return _revert(repo, sha, create_commit=False)


def revert_commit(
    repo: RemoteRepositoryManager, sha: str, *, author: pygit2.Signature | None = None,
    mainline: int = 0,
) -> CommitInfo:
    return _revert(repo, sha, author=author, mainline=mainline, create_commit=True)


def complete_revert(
    repo: RemoteRepositoryManager, sha: str, *, author: pygit2.Signature | None = None,
    expected_identity: _ID | None = None, create_commit: bool = True,
) -> CommitInfo:
    state = _require_state(repo, "revert", expected_identity)
    source = repo.get_commit(sha)
    if state["source_oid"] != source.sha:
        raise GitError("The revert changed. Refresh before continuing.")
    if not create_commit or not _has_staged_changes(repo):
        return _finish_pick(repo, "revert", _resume_options(repo, state), False)
    return _commit_revert(repo, source, _resume_options(repo, state), author)
