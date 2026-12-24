"""Rewrite history on one checked-out SSH branch, preserving other refs."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from io import BytesIO

from src.core.exceptions import GitError, InvalidRefError
from src.core.models import CommitInfo
from src.core.remote.mutation import ensure_writable, run
from src.core.remote.ref_operations import _default_signature, _identity, _move_head, _oid, reset
from src.core.remote.repository import RemoteRepositoryManager


def _branch_head(repo: RemoteRepositoryManager) -> tuple[str, str]:
    ensure_writable(repo)
    head, branch = repo.head_info()
    if not head:
        raise GitError("Cannot rewrite history: HEAD is unborn.")
    if not branch or branch == "HEAD":
        raise GitError("Cannot rewrite history in detached HEAD state. Switch to a branch first.")
    return head, branch


def drop_commit(repo: RemoteRepositoryManager, sha: str) -> None:
    """Drop the tip with a guarded reset, or replay a linear suffix on its parent."""
    head, branch = _branch_head(repo)
    commit = repo.get_commit(sha)
    if not commit.parents:
        raise GitError("Cannot drop the root commit.")
    if len(commit.parents) != 1:
        raise GitError("Cannot drop a merge commit.")
    parent = commit.parents[0]
    if head == commit.sha:
        reset(repo, parent, "hard")
        repo.history_result = parent, branch
        return

    ancestor, merges = repo._batch([
        ["merge-base", "--is-ancestor", commit.sha, head],
        ["rev-list", "--merges", "-1", f"{commit.sha}..{head}", "--"],
    ])
    if ancestor.returncode == 1:
        raise GitError("Only commits on the current branch can be dropped.")
    ancestor.raise_for_status()
    merges.raise_for_status()
    if merges.stdout:
        raise GitError("Cannot drop across a merge without losing its merge resolution.")

    from src.core.remote.sequences import rebase_branch

    rebase_branch(repo, commit.sha, onto=parent)


@dataclass(frozen=True)
class _Commit:
    tree: bytes
    parents: tuple[str, ...]
    author: bytes
    body: bytes


def _commits(repo: RemoteRepositoryManager, shas: list[str]) -> dict[str, _Commit]:
    """Read immutable commits in one round trip. Preserve original message bytes and dates."""
    request = "".join(f"{sha}\n" for sha in shas).encode("ascii")
    stream = BytesIO(repo._git(["cat-file", "--batch"], stdin_bytes=request).stdout)
    result = {}
    for sha in shas:
        header = stream.readline().split()
        if (len(header) != 3 or header[:2] != [sha.encode(), b"commit"]
                or not re.fullmatch(rb"[0-9]{1,18}", header[2])):
            raise InvalidRefError("Expected a commit from the current branch.")
        data = stream.read(int(header[2]))
        headers, sep, message = data.partition(b"\n\n")
        if not sep or stream.read(1) != b"\n":
            raise GitError("Incomplete commit data from the server.")
        fields = re.split(rb"\n(?! )", headers)
        tree = fields[0]
        if not tree.startswith(b"tree "):
            raise GitError("Missing commit tree.")
        _oid(tree[5:])
        parents = tuple(_oid(f[7:]) for f in fields if f.startswith(b"parent "))
        # Changing a parent invalidates signatures. Keep the original committer,
        # encoding and other headers on descendants, including merge commits.
        body = [f for f in fields[1:] if not f.startswith((
            b"parent ", b"gpgsig ", b"gpgsig-sha256 ", b"mergetag ",
        ))]
        if (len(body) < 2 or not body[0].startswith(b"author ")
                or not body[1].startswith(b"committer ")):
            raise GitError("Invalid commit metadata.")
        result[sha] = _Commit(tree, parents, body[0], b"\n".join(body) + sep + message)
    if stream.read():
        raise GitError("Unexpected commit data from the server.")
    return result


def _write(repo: RemoteRepositoryManager, tree: bytes, parents: list[str], body: bytes) -> str:
    lines = [tree, *(f"parent {sha}".encode("ascii") for sha in parents), body]
    data = b"\n".join(lines)
    result = run(repo, ["hash-object", "-t", "commit", "-w", "--stdin"], stdin_bytes=data)
    oid = _oid(result.stdout)
    # hash-object can succeed even on a short stdin. Check the exact object
    # name before referencing this replacement in another commit or a ref.
    kind = "sha256" if len(parents[0]) == 64 else "sha1"
    expected = hashlib.new(kind, f"commit {len(data)}\0".encode() + data).hexdigest()
    if oid != expected:
        raise GitError("The complete commit did not reach the server. No branch was updated.")
    return oid


def _descendants(
    repo: RemoteRepositoryManager, head: str, selected: list[str], commits: dict[str, _Commit],
) -> dict[str, _Commit]:
    top, oldest = selected[0], selected[-1]
    queries = [["rev-list", "--first-parent", "-n", str(len(selected) + 1), top, "--"]]
    if top != head:
        # Starting at the oldest selection detects a fork inside the range
        # merged back into the branch, retaining part of the old chain.
        queries.append([
            "rev-list", "--reverse", "--topo-order", "--ancestry-path", f"{oldest}..{head}", "--",
        ])
    results = repo._batch(queries)
    for result in results:
        result.raise_for_status()
    # cat-file sees original parents behind a shallow boundary. Git's view
    # must include the complete selected chain as well as the squash base.
    visible = [_oid(line) for line in results[0].stdout.splitlines()]
    if visible != [*selected, commits[oldest].parents[0]]:
        raise GitError("Cannot squash across a shallow history boundary.")
    if top == head:
        return {}
    order = [_oid(line) for line in results[1].stdout.splitlines()]
    if top not in order or head not in order:
        raise GitError("Selected commits are not ancestors of HEAD.")
    descendants = _commits(repo, [sha for sha in order if sha not in commits])
    for item in descendants.values():
        if any(parent in commits and parent != top for parent in item.parents):
            raise GitError("Cannot squash a range with a merged branch inside it.")
    return descendants


def squash_commits(repo: RemoteRepositoryManager, shas: list[str], message: str) -> CommitInfo:
    """Collapse a newest-first chain and reconnect its descendants without touching the index."""
    if not isinstance(message, str) or not message.strip() or "\0" in message:
        raise GitError("Commit message must be non-empty text without NUL.")
    if isinstance(shas, str) or len(shas) < 2:
        raise GitError("Squash requires at least two commits.")
    if any(not isinstance(sha, str) for sha in shas):
        raise InvalidRefError("Expected commit IDs.")
    head, branch = _branch_head(repo)
    selected = [
        sha if re.fullmatch(f"[0-9a-f]{{{len(head)}}}", sha) else repo.get_commit(sha).sha
        for sha in shas
    ]
    top, oldest = selected[0], selected[-1]
    commits = _commits(repo, selected)
    for index, sha in enumerate(selected):
        parents = commits[sha].parents
        if not parents:
            raise GitError("Cannot squash the root commit.")
        if len(parents) != 1:
            raise GitError("Cannot squash a merge commit.")
        if index + 1 < len(selected) and parents[0] != selected[index + 1]:
            raise GitError("Selected commits do not form a contiguous chain.")

    descendants = _descendants(repo, head, selected, commits)
    committer = _identity(_default_signature(repo))
    try:
        author = commits[oldest].author.decode("utf-8")
        body = f"{author}\ncommitter {committer}\n\n{message}".encode()
    except UnicodeError:
        raise GitError("Squash requires a UTF-8 author and message.") from None
    squashed = _write(repo, commits[top].tree, list(commits[oldest].parents), body)
    replacements = {top: squashed}
    for sha, item in descendants.items():
        parents = [replacements.get(p, p) for p in item.parents]
        if tuple(parents) == item.parents:
            raise GitError("Cannot reconnect a descendant of the selected commits.")
        replacements[sha] = _write(repo, item.tree, parents, item.body)

    result = repo.get_commit(squashed)
    # Re-check symbolic HEAD after a potentially long replay, then use a
    # compare-and-swap on the original branch. No other ref is moved.
    ensure_writable(repo)
    _move_head(repo, replacements[head], "squash: git-py")
    repo.history_result = replacements[head], branch
    return result


squash = squash_commits
drop = drop_commit
