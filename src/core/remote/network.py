"""Run one explicitly targeted upstream transfer on the checked-out Git host."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

import pygit2

from src.core.exceptions import DirtyWorkTreeError, GitError, InvalidRefError
from src.core.pull_strategy import PullPreview
from src.core.remote.history import apply_pull, pull_rebase_issue
from src.core.remote.mutation import ensure_writable, run
from src.core.remote.parsers import parse_remote_config
from src.core.remote.ref_operations import _branch_ref, _oid
from src.core.remote.remotes import validate_remote_name, validate_remote_url
from src.core.remote.repository import REMOTE_CONFIG, RemoteRepositoryManager
from src.core.remote.transport import CompletedRemoteCommand
from src.core.remote_targets import RemoteTargets, remote_targets

_Progress = Callable[[int], None] | None
_CHANGED = "Remote settings changed. Refresh and review the destination."
_UNSAFE = "Check the remote URL, transport and branch tracking settings on the server."
_HEADS = "refs/heads/"
_TRACKING = "refs/remotes/"


def _review(repo: RemoteRepositoryManager, name: str) -> RemoteTargets:
    """Direct callers must get the same stale-target checks as queued commands."""
    validate_remote_name(name)
    if not any(r.name == name for r in repo.list_remotes()):
        raise GitError("Choose a configured remote.")
    signature, targets = repo.remote_signature(name), remote_targets(repo)
    ensure_writable(repo)
    if repo.remote_signature(name) != signature or remote_targets(repo) != targets:
        raise GitError(_CHANGED)
    return targets


def _mapping(remote: str, branch: str) -> str:
    if branch != "*":
        _branch_ref(branch)
    return f"{_HEADS}{branch}:{_TRACKING}{remote}/{branch}"


def _branch(spec: str, remote: str) -> str:
    """Accept an upstream branch or its exact matching remote-tracking refspec."""
    if not isinstance(spec, str):
        raise InvalidRefError("Expected a branch refspec.")
    source, _, _ = spec.removeprefix("+").partition(":")
    name = source.removeprefix(_HEADS)
    _branch_ref(name)
    mapping = _mapping(remote, name)
    if spec not in (name, _HEADS + name, mapping, "+" + mapping):
        raise InvalidRefError("Only a matching remote-tracking refspec is supported.")
    return name


def _rules(
    repo: RemoteRepositoryManager, remote: str, branches: Sequence[str], publish: bool,
) -> list[str]:
    """Git also applies fetch mappings implicitly after a push or named fetch."""
    rules = repo.remote_config().get(f"remote.{remote}.fetch", [])
    if not rules:
        raise GitError(_UNSAFE)
    for rule in rules:
        if rule.removeprefix("+") != _mapping(remote, "*"):
            branch = _branch(rule, remote)
            if rule.removeprefix("+") != _mapping(remote, branch):
                raise GitError(_UNSAFE)
    mappings = {rule.removeprefix("+") for rule in rules}
    if _mapping(remote, "*") not in mappings and any(
        _mapping(remote, b) not in mappings for b in branches
    ):
        raise GitError(_UNSAFE)
    if publish and len(rules) != 1:
        raise GitError(_UNSAFE)
    return rules


def _check_config(repo: RemoteRepositoryManager, name: str, data: bytes, pushing: bool) -> None:
    """Verify the current raw settings without retaining credentials or helper commands."""
    for entry in data.split(b"\0"):
        key, _, value = entry.partition(b"\n")
        section, _, option = key.rpartition(b".")
        if section == f"remote.{name}".encode():
            if option in (b"vcs", b"uploadpack", b"receivepack", b"proxy"):
                raise GitError(_UNSAFE)
            if option == b"mirror" and value.lower() not in (b"false", b"no", b"off", b"0"):
                raise GitError(_UNSAFE)
            if pushing and option == b"push":
                raise GitError(_UNSAFE)
    config = parse_remote_config(data, b"")
    if (config.signatures.get(name) != repo.remote_signature(name)
            or config.values != repo.remote_config()):
        raise GitError(_CHANGED)
    if len(config.values.get(f"remote.{name}.url", [])) != 1:
        raise GitError(_UNSAFE)


def _check_destination(
    repo: RemoteRepositoryManager, remote: str, branches: Sequence[str], *,
    pushing: bool = False, publish: bool = False,
) -> list[str]:
    """Reject custom transport commands, URL ambiguity and indirect tracking writes."""
    rules = _rules(repo, remote, branches, publish)
    options = [
        ("config", "--get-all", "core.gitproxy"),
        ("remote", "get-url", "--all", "--", remote),
    ]
    if pushing:
        options.append(("remote", "get-url", "--all", "--push", "--", remote))
    if branches:
        options.extend(("symbolic-ref", "-q", f"{_TRACKING}{remote}/{b}") for b in branches)
    else:
        options.append(("for-each-ref", "--format=%(refname)%00%(symref)", f"{_TRACKING}{remote}"))
    proxy, fetch_url, *others, settings = repo._batch([*options, REMOTE_CONFIG])
    if proxy.returncode != 1:
        raise GitError(_UNSAFE)
    settings.raise_for_status()
    _check_config(repo, remote, settings.stdout, pushing)
    urls = [fetch_url]
    if pushing:
        urls.append(others.pop(0))
    for url in urls:
        url.raise_for_status()
        try:
            validate_remote_url(url.stdout.removesuffix(b"\n").decode())
        except UnicodeDecodeError:
            raise GitError(_UNSAFE) from None
    if publish and urls[0].stdout != urls[1].stdout:
        raise GitError("Choose a remote with matching fetch and push URLs for publication.")

    if branches:
        if any(result.returncode != 1 for result in others):
            raise GitError("Cannot update a symbolic tracking reference.")
    else:
        refs, = others
        refs.raise_for_status()
        for row in refs.stdout.splitlines():
            ref, _, symbolic = row.partition(b"\0")
            if symbolic and ref != f"{_TRACKING}{remote}/HEAD".encode():
                raise GitError("Cannot fetch into symbolic tracking references.")
    return rules


def _fetch(
    repo: RemoteRepositoryManager, remote: str, specs: Sequence[str] | str | None,
    progress: _Progress, timeout: float | None,
) -> None:
    if isinstance(specs, str):
        specs = [specs]
    branches = [_branch(s, remote) for s in specs or ()]
    rules = _check_destination(repo, remote, branches)
    args = ["fetch", "--progress", "--no-recurse-submodules", "--no-prune"]
    if branches:
        args += ["--no-tags", "--", remote, *("+" + _mapping(remote, b) for b in branches)]
    else:
        args += ["--", remote, *rules]
    result = repo.transport.run_network(
        args, progress=progress, timeout=timeout if timeout is not None else repo.timeout,
        check=False,
    )
    if result.returncode and b"couldn't find remote ref" in result.stderr.lower():
        raise GitError("The branch was not found on the upstream. Check its name.")
    result.raise_for_status(args)


def fetch(
    repo: RemoteRepositoryManager, remote_name: str = "origin",
    refspecs: Sequence[str] | str | None = None, *,
    progress: _Progress = None, timeout: float | None = None,
) -> None:
    """Fetch branches without modifying the checked-out branch, index or files."""
    _review(repo, remote_name)
    _fetch(repo, remote_name, refspecs, progress, timeout)
    repo.refresh_after_write()


def _destination(
    targets: RemoteTargets, remote: str, refspec: str | None, publish: bool,
) -> str:
    local = _branch_ref(targets.branch)
    if not publish and (targets.push_remote != remote or not targets.push_branch):
        raise GitError(targets.push_error or "Review the configured push destination.")
    if refspec in (None, "HEAD", local, targets.branch):
        return targets.branch if publish else targets.push_branch
    if not isinstance(refspec, str):
        raise InvalidRefError("Expected one branch refspec.")
    source, _, dest = refspec.partition(":")
    branch = dest.removeprefix(_HEADS)
    if source not in ("HEAD", local, targets.branch) or dest != _branch_ref(branch):
        raise InvalidRefError("Push must send the checked-out branch to one branch.")
    if not publish and branch != targets.push_branch:
        raise GitError("Push destination differs from the reviewed tracking settings.")
    return branch


def _confirm_push(result: CompletedRemoteCommand, ref: str, publish: bool) -> None:
    # Git reports '=' with exit status zero for an existing branch at the same tip.
    # Never claim somebody else's publication or configure tracking in that case.
    statuses = [line.split(b"\t") for line in result.stdout.splitlines() if b"\t" in line]
    if len(statuses) == 1:
        flag, refs, *message = statuses[0]
        if publish and (flag == b"=" or (flag == b"!" and b"stale info" in b" ".join(message))):
            raise GitError("That branch already exists on the upstream. Choose a new name.")
        if flag == b"!":
            raise GitError("Push rejected. Fetch first and check permissions and branch rules.")
        if flag in ((b"*",) if publish else (b"*", b"=", b" ")) and (
            refs.partition(b":")[2] == ref.encode() and not result.returncode
        ):
            return
    result.raise_for_status(["push"])
    raise GitError("Cannot verify the push. Check the upstream before retrying.")


def push(
    repo: RemoteRepositoryManager, remote_name: str = "origin", refspec: str | None = None, *,
    progress: _Progress = None, timeout: float | None = None,
    set_upstream: bool = False, publish: bool = False,
) -> str | None:
    """Push the pinned HEAD. First publication may create a branch, never overwrite it."""
    targets = _review(repo, remote_name)
    head, local = repo.head_info()
    if not head or not targets.branch or local != targets.branch:
        raise GitError("Check out a branch with at least one commit before pushing.")
    if not targets.upstream:
        publish = True
    if publish and repo.remote_config().get(f"branch.{local}.merge"):
        raise GitError("The branch already has an upstream. Review its settings.")
    branch = _destination(targets, remote_name, refspec, publish)
    ref = _branch_ref(branch)
    _check_destination(repo, remote_name, [branch], pushing=True, publish=publish)
    signature = repo.remote_signature(remote_name)
    args = ["push", "--progress", "--porcelain", "--no-follow-tags", "--recurse-submodules=no"]
    if publish:
        args.append(f"--force-with-lease={ref}:")
    args.extend(["--", remote_name, f"{head}:{ref}"])
    result = repo.transport.run_network(
        args, progress=progress, timeout=timeout if timeout is not None else repo.timeout,
        check=False,
    )
    _confirm_push(result, ref, publish)

    if publish and set_upstream:
        try:
            repo.refresh()
            tracking = f"{_TRACKING}{remote_name}/{branch}"
            if (repo.head_info() != (head, local) or repo.write_blocker
                    or repo.remote_signature(remote_name) != signature
                    or remote_targets(repo) != targets
                    or repo.remote_config().get(f"branch.{local}.merge")
                    or _oid(repo._git(["show-ref", "--hash", "--verify", "--", tracking]).stdout)
                    != head):
                raise GitError(_CHANGED)
            run(repo, ["branch", f"--set-upstream-to={tracking}", "--", local])
        except GitError:
            return (
                "Published the branch, but could not confirm upstream tracking. "
                "Refresh and review the branch settings before pushing again."
            )
    repo.refresh_after_write()
    return None


def _clean(repo: RemoteRepositoryManager) -> None:
    if any(flags != pygit2.GIT_STATUS_WT_NEW for flags in repo.get_raw_status().values()):
        raise DirtyWorkTreeError("Commit or stash staged and unstaged changes before pulling.")


def prepare_pull(
    repo: RemoteRepositoryManager, remote_name: str | None = "origin",
    refspec: str | None = None, *, progress: _Progress = None, timeout: float | None = None,
) -> PullPreview:
    """Fetch exactly one configured upstream and bind the preview to both branch tips."""
    if remote_name is None:
        remote_name = remote_targets(repo).fetch
    if not remote_name:
        raise GitError("Configure an upstream before pulling.")
    targets = _review(repo, remote_name)
    if (not targets.branch or targets.fetch != remote_name or not targets.upstream
            or refspec is not None and _branch(refspec, remote_name) != targets.upstream):
        raise GitError("Pull requires the current branch's configured upstream.")
    _clean(repo)
    branch = next(b for b in repo.branches if b.is_head)
    previous = branch.upstream_sha or ""
    signature = repo.remote_signature(remote_name)
    _fetch(repo, remote_name, [_HEADS + targets.upstream], progress, timeout)
    repo.refresh()
    if (repo.head_info() != (branch.target_sha, branch.name) or repo.write_blocker
            or remote_targets(repo) != targets or repo.remote_signature(remote_name) != signature):
        raise GitError("HEAD or upstream settings changed during fetch. Pull stopped.")
    _clean(repo)
    current = next(b for b in repo.branches if b.is_head)
    fetched = _oid(repo._git(["rev-parse", "--verify", "FETCH_HEAD"]).stdout)
    if (current.upstream != f"{remote_name}/{targets.upstream}"
            or current.upstream_sha != fetched or current.ahead is None or current.behind is None):
        raise GitError("Cannot verify the fetched upstream branch. Nothing was merged.")
    preview = PullPreview(
        repo.path, current.name, remote_name, targets.upstream, current.target_sha, fetched,
        current.ahead, current.behind, _targets=targets, _previous_tracking=previous,
    )
    return replace(preview, rebase_error=pull_rebase_issue(repo, preview))


def pull(
    repo: RemoteRepositoryManager, remote_name: str | None = "origin",
    refspec: str | None = None, *, strategy: str = "merge",
    progress: _Progress = None, timeout: float | None = None,
) -> bool:
    """Perform a single fetch, followed by the same guarded integration as the UI."""
    if strategy not in ("merge", "rebase", "ff-only"):
        raise GitError("Choose a Pull strategy: ff-only, merge or rebase.")
    preview = prepare_pull(repo, remote_name, refspec, progress=progress, timeout=timeout)
    return apply_pull(repo, preview, strategy)
