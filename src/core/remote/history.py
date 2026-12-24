"""Checks shared by SSH history restoration and integration of a reviewed Pull tip."""
from __future__ import annotations

from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.pull_strategy import PullPreview
from src.core.remote.mutation import ensure_writable, run
from src.core.remote.ref_operations import _branch_ref, _oid, ensure_no_collisions
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.sequences import merge_branch, rebase_branch
from src.core.remote_targets import remote_targets

_Head = tuple[str, str]
_STALE = "HEAD or a branch changed since the operation. Review the current checkout."


def _check_ref_locks(repo: RemoteRepositoryManager, current: str, other: _Head | None) -> None:
    # reset --keep and checkout can update files and the index before
    # discovering an existing ref lock. Git's verify-only transaction
    # checks HEAD, its referent and the other branch without moving any.
    checks = [f"verify HEAD\0{current}\0"]
    if other and other[1] != "HEAD":
        checks.append(f"verify {_branch_ref(other[1])}\0{other[0]}\0")
    result = run(repo, ["update-ref", "-z", "--stdin"], stdin_bytes="".join(checks).encode(),
                 check=False)
    if result.returncode == 128 and b"cannot lock ref" in result.stderr.lower():
        raise GitError("A branch changed or is locked. Check the server before retrying.")
    result.raise_for_status()


def check_history(
    repo: RemoteRepositoryManager,
    expected: _Head,
    destination: str,
    *,
    other: _Head | None = None,
    ref_only: bool = False,
    abort: bool = False,
) -> None:
    """Preflight both legs of a merge before touching the first checkout.

    Undo may reset the target and then switch back. Redo may check out
    the target and then reset it. Validate the refs, checkout ownership
    and *both* destination trees before either step can make a change.
    """
    if repo.head_info() != expected:
        raise GitError(_STALE)
    current, branch = expected
    refs = {
        _branch_ref(name): oid for oid, name in (expected, other or expected) if name != "HEAD"
    }
    queries = [
        ("worktree", "list", "--porcelain"),
        ("symbolic-ref", "--quiet", "--no-recurse", "HEAD"),
        ("rev-parse", "--verify", "HEAD"),
        ("cat-file", "-t", destination),
    ]
    if refs:
        queries.append(("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", *refs))
    if ref_only:
        # SSH Squash preserves the entire tip tree even for a middle range.
        # Allow unrelated staged and unstaged changes only for this case.
        queries.extend(("rev-parse", "--verify", f"{sha}^{{tree}}")
                       for sha in (current, destination))
    else:
        trees = {destination}
        if other:
            trees.add(other[0])
        queries.append(("ls-files", "--others", "-z", "--"))
        queries.extend(("ls-tree", "-r", "--name-only", "-z", sha, "--") for sha in trees)
        if not abort:
            queries.extend([
                ("status", "--porcelain", "-z", "--untracked-files=no", "--ignore-submodules=none"),
                ("ls-files", "-v", "-z", "--"),
            ])
    worktrees, symbolic, head, commit, *results = repo._batch(queries)
    for result in (worktrees, head, commit, *results):
        result.raise_for_status()
    if symbolic.returncode != 1:
        symbolic.raise_for_status()
    if (head.stdout.strip() != current.encode() or commit.stdout.strip() != b"commit"
            or (branch == "HEAD" and symbolic.returncode != 1)
            or (branch != "HEAD" and symbolic.stdout.strip() != _branch_ref(branch).encode())):
        raise GitError(_STALE)
    if refs:
        lines = results.pop(0).stdout.splitlines()
        owners = worktrees.stdout.splitlines()
        for ref, sha in refs.items():
            if f"{ref}\0{sha}\0".encode() not in lines:
                raise GitError(_STALE)
            if owners.count(f"branch {ref}".encode()) != int(ref == f"refs/heads/{branch}"):
                raise GitError("A branch is in use by another worktree. Check it before retrying.")
    if ref_only:
        if not results[0].stdout or results[0].stdout != results[1].stdout:
            raise GitError("The saved squash trees differ. Review the current branch.")
        return
    if not abort:
        # Intent-to-add appears as WT_NEW in the shared status map. Git
        # can silently unstage it on reset. Also reject hidden tracked edits.
        status, flags = results[-2:]
        results = results[:-2]
        if status.stdout:
            raise DirtyWorkTreeError("Cannot restore history with uncommitted changes.")
        if any(row and not row.startswith(b"H ") for row in flags.stdout.split(b"\0")):
            raise DirtyWorkTreeError("Check assume-unchanged or skip-worktree files first.")
    others, *paths = results
    for tree in paths:
        ensure_no_collisions(others.stdout, tree.stdout)
    _check_ref_locks(repo, current, other)


def pull_rebase_issue(repo: RemoteRepositoryManager, preview: PullPreview) -> str:
    """Recheck publication both when previewing and immediately before replay."""
    if not preview.ahead or not preview.behind:
        return ""
    # A forced upstream update can hide a previously published local tip.
    # Include the tracking tip from *before* fetch as well as today's remote refs.
    previous = preview._previous_tracking
    old = [_oid(previous.encode())] if previous else []
    interval = f"{preview.fetched}..{preview.head}"
    merges, private = repo._batch((
        ("rev-list", "--merges", "-1", interval, "--"),
        ("rev-list", "--count", interval, "--not", "--remotes", *old, "--"),
    ))
    merges.raise_for_status()
    private.raise_for_status()
    if merges.stdout:
        return "Rebase would flatten merge commits. Choose Merge."
    if private.stdout.strip() != str(preview.ahead).encode():
        return "Rebase would rewrite published commits. Choose Merge."
    return ""


def apply_pull(repo: RemoteRepositoryManager, preview: PullPreview, strategy: str) -> bool:
    """Integrate a previously fetched and reviewed tip. Never contact an upstream here."""
    if strategy not in ("ff-only", "merge", "rebase"):
        raise GitError("Choose a Pull strategy: ff-only, merge or rebase.")
    ensure_writable(repo)
    upstream = f"{preview.remote}/{preview.upstream}"
    branch = next((b for b in repo.branches if b.is_head), None)
    if ((preview._targets is not None and preview._targets != remote_targets(repo))
            or not branch or repo.path != preview.repository or branch.name != preview.branch
            or branch.target_sha != preview.head or branch.upstream != upstream
            or not branch.upstream_sha or branch.upstream_sha != preview.fetched
            or (branch.ahead, branch.behind) != (preview.ahead, preview.behind)):
        raise GitError("Pull preview is out of date. Review the branch and upstream again.")
    if not preview.behind:
        repo.history_result = preview.head, preview.branch
        return False
    if preview.ahead and strategy == "ff-only":
        raise GitError("Fast-forward only requires linear history. Choose Merge or Rebase.")
    check_history(repo, (preview.head, preview.branch), preview.fetched)
    if preview.ahead and strategy == "rebase":
        if issue := preview.rebase_error or pull_rebase_issue(repo, preview):
            raise GitError(issue)
        rebase_branch(repo, preview.fetched)
        return False
    return merge_branch(
        repo, preview.fetched, message=f"Merge {upstream} into {preview.branch}",
    )
