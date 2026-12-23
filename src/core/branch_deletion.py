"""Read-only deletion previews and guarded deletion of one server-side ref."""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field

import pygit2

from src.core.exceptions import GitError, GitNotInstalledError, InvalidRefError
from src.core.operations import _ssh_environment, list_remotes
from src.core.repository import RepositoryManager, unwrap
from src.core.sha256_repository import _git

BranchSettings = tuple[tuple[str, str], ...]


def local_branch_settings(repo: RepositoryManager, name: str) -> BranchSettings:
    """Capture only keys that deleting this branch removes from the local config."""
    data = _git(repo.storage.workdir or repo.storage.path, [
        "config", "--local", "--no-includes", "--null", "--get-regexp", r"^branch\.",
    ], allowed=(0, 1))
    section = f"branch.{name}".encode()
    result = []
    for record in data.split(b"\0"):
        key, separator, value = record.partition(b"\n")
        # A dotted branch name may be the prefix of another branch name.
        if key.rpartition(b".")[0] == section:
            try:
                result.append((key.decode(), value.decode() if separator else "true"))
            except UnicodeError as exc:
                raise GitError(f"Cannot back up the settings for {name!r}.") from exc
    return tuple(result)


def restore_branch_settings(repo: RepositoryManager, name: str, settings: BranchSettings) -> None:
    """Recreate all values, including repeated branch.<name>.merge entries."""
    try:
        for key, value in settings:
            _git(repo.storage.workdir or repo.storage.path, [
                "config", "--local", "--add", key, value,
            ])
    except GitError as exc:
        raise GitError(
            f"Branch {name!r} was recreated, but its settings could not be fully restored. "
            "Check its upstream and push destination."
        ) from exc


@dataclass(frozen=True)
class BranchTip:
    name: str
    sha: str
    unmerged: int


@dataclass(frozen=True)
class RemoteDeletion:
    remote: str
    ref: str
    tracking: BranchTip
    # A changed push URL invalidates confirmation. Never put credentials in the UI.
    url: str = field(repr=False)


@dataclass(frozen=True)
class BranchDeletion:
    path: str
    head: str
    local: BranchTip | None
    remote: RemoteDeletion | None
    settings: BranchSettings = field(default=(), repr=False)


def _inspect_tip(
    repo: RepositoryManager | pygit2.Repository, name: str, *, remote: bool,
) -> BranchTip:
    prefix = "refs/remotes/" if remote else "refs/heads/"
    ref = prefix + name
    if not pygit2.reference_is_valid_name(ref):
        raise InvalidRefError(f"Invalid branch name {name!r}.")
    try:
        if isinstance(repo, RepositoryManager) and repo.cli:
            cli = repo.cli
            data = cli.text(
                "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)%00%(worktreepath)",
                ref,
            )
            if not data.startswith(ref + "\0"):
                raise InvalidRefError(f"Unknown branch: {name!r}")
            _, sha, symbolic, occupied = data.rstrip("\n").split("\0", 3)
            if symbolic:
                raise InvalidRefError(f"Cannot delete a symbolic branch {name!r}.")
            if not remote and occupied:
                raise GitError(f"Cannot delete current branch {name!r} in worktree {occupied}.")
            count = int(cli.text("rev-list", "--count", f"HEAD..{sha}", "--"))
            return BranchTip(name, sha, count)
        with unwrap(repo) as r:
            kind = pygit2.enums.BranchType
            branch = r.lookup_branch(name, kind.REMOTE if remote else kind.LOCAL)
            if branch is None:
                raise InvalidRefError(f"Unknown branch: {name!r}")
            if not isinstance(branch.target, pygit2.Oid):
                raise InvalidRefError(f"Cannot delete a symbolic branch {name!r}.")
            if not remote and branch.is_head():
                raise GitError(f"Cannot delete the current branch {name!r}.")
            if not remote and branch.is_checked_out():
                raise GitError(f"Cannot delete {name!r}. It is checked out in another worktree.")
            if r.head_is_unborn:
                raise GitError("Cannot check for unmerged commits without a HEAD commit.")
            count, _ = r.ahead_behind(branch.target, r.head.target)
            return BranchTip(name, str(branch.target), count)
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot check branch {name!r}: {exc}") from exc


def inspect_local_branch(
    repo: RepositoryManager | pygit2.Repository, name: str,
) -> BranchTip:
    return _inspect_tip(repo, name, remote=False)


def _inspect_remote(repo: RepositoryManager, name: str) -> RemoteDeletion:
    """Resolve a real tracking ref, refusing ambiguous or remapped destinations."""
    if not shutil.which("git"):
        raise GitNotInstalledError("Safe remote deletion requires Git in PATH.")
    tip = _inspect_tip(repo, name, remote=True)
    remotes = [r for r in list_remotes(repo) if name.startswith(r.name + "/")]
    if len(remotes) != 1:
        raise InvalidRefError(f"Cannot identify a unique remote for {name!r}.")
    remote = remotes[0]
    branch = name[len(remote.name) + 1:]
    ref = f"refs/heads/{branch}"
    canonical = f"refs/heads/*:refs/remotes/{remote.name}/*"
    exact = f"{ref}:refs/remotes/{name}"
    root = repo.storage.workdir or repo.storage.path
    specs = _git(root, [
        "config", "--null", "--get-all", f"remote.{remote.name}.fetch",
    ], allowed=(0, 1)).removesuffix(b"\0").split(b"\0")
    if (branch == "HEAD" or len(specs) != 1
            or specs[0].removeprefix(b"+") not in (canonical.encode(), exact.encode())):
        raise InvalidRefError(f"Cannot verify the server branch for {name!r}.")
    # Match the Git transport that will enforce the lease, including pushurl.
    urls = _git(root, [
        "remote", "get-url", "--push", "--all", "--", remote.name,
    ]).decode("utf-8", "replace").splitlines()
    if len(urls) != 1 or not urls[0]:
        raise GitError(f"Expected a single push destination for {remote.name!r}.")
    fetch_url = _git(root, ["remote", "get-url", "--", remote.name])
    if fetch_url.decode("utf-8", "replace").splitlines() != urls:
        raise GitError(f"Cannot verify deletion: {remote.name!r} has a different push URL.")
    return RemoteDeletion(remote.name, ref, tip, urls[0])


def inspect_branch_deletion(
    repo: RepositoryManager, local: str | None, remote: str | None,
) -> BranchDeletion:
    if not repo.path or not (local or remote):
        raise GitError("Select a branch in an open repository.")
    try:
        head, _ = repo.head_info()
        if not head:
            raise GitError("Cannot check for unmerged commits without a HEAD commit.")
        return BranchDeletion(
            repo.path, head,
            inspect_local_branch(repo, local) if local is not None else None,
            _inspect_remote(repo, remote) if remote is not None else None,
            local_branch_settings(repo, local) if local is not None else (),
        )
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot prepare branch deletion: {exc}") from exc


def delete_remote_branch(
    repo: RepositoryManager, target: RemoteDeletion, ssh_key_path: str | None, timeout: float,
) -> None:
    """Delete only the server ref whose *exact* old tip was shown to the user."""
    current = inspect_branch_deletion(repo, None, target.tracking.name)
    if current.remote != target:
        raise GitError("The remote or tracking branch changed. Review it again.")
    # An explicit lease also detects unseen pushes after our last fetch. A
    # plain deletion refspec can otherwise erase new work on the server.
    try:
        _git(repo.storage.workdir or repo.storage.path, [
            "push", f"--force-with-lease={target.ref}:{target.tracking.sha}",
            "--", target.remote, f":{target.ref}",
        ], env=_ssh_environment(ssh_key_path), timeout=timeout)
    except GitError as exc:
        # Git may echo a credential-bearing URL in stderr.
        raise GitError(str(exc).replace(target.url, target.remote)) from exc
