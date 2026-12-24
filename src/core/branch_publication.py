"""First publication of one committed local branch, with an absent-ref lease."""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field

import pygit2

from src.core.exceptions import GitError, GitNotInstalledError, InvalidRefError
from src.core.operations import _ssh_environment
from src.core.remote.repository import RemoteRepositoryManager
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git


@dataclass(frozen=True)
class PublicationSource:
    path: str
    branch: str
    sha: str
    remotes: tuple[str, ...]
    # Keep URLs and rewrite rules out of logs, repr and the dialog.
    settings: tuple[tuple[str, str], ...] = field(repr=False)

    @property
    def push_override(self) -> str | None:
        settings = dict(self.settings)
        return (
            settings.get(f"branch.{self.branch}.pushremote")
            or settings.get("remote.pushdefault")
        )


def publication_source(repo: RepositoryManager | RemoteRepositoryManager) -> PublicationSource:
    """Snapshot HEAD and effective remote settings without contacting a server."""
    if isinstance(repo, RemoteRepositoryManager):
        sha, branch = repo.head_info()
        if not sha or not branch or branch == "HEAD" or repo.is_bare:
            raise GitError("Check out a branch with at least one commit first.")
        config = repo.remote_config()
        if config.get(f"branch.{branch}.merge"):
            raise GitError("This branch already has an upstream. Review its settings.")
        names = tuple(sorted(item.name for item in repo.list_remotes()))
        if not names:
            raise GitError("Add a remote in Manage Remotes before publishing this branch.")
        settings = [(key, v) for key in sorted(config) for v in config[key]]
        settings.extend((f"signature.{n}", repo.remote_signature(n).hex()) for n in names)
        return PublicationSource(repo.path, branch, sha, names, tuple(settings))
    if not shutil.which("git"):
        raise GitNotInstalledError("Safe branch publication requires Git in PATH.")
    if not repo.path or not repo.is_open or repo.is_bare:
        raise GitError("Open a working repository before publishing a branch.")
    try:
        sha, branch = repo.head_info()
        if not sha or not branch or branch == "HEAD":
            raise GitError("Check out a local branch with at least one commit first.")
        root = repo.storage.workdir
        data = _git(root, [
            "config", "--null", "--get-regexp", r"^(branch|remote|url)\.",
        ], allowed=(0, 1))
        settings = []
        remotes = set()
        for item in data.decode().split("\0"):
            key, _, value = item.partition("\n")
            section, _, option = key.rpartition(".")
            if section == f"branch.{branch}":
                if option == "merge":
                    raise GitError("This branch already has an upstream. Review its settings.")
            elif section.startswith("remote."):
                if option == "url":
                    remotes.add(section.removeprefix("remote."))
            elif key != "remote.pushdefault" and not section.startswith("url."):
                continue
            settings.append((key, value))
        if not remotes:
            raise GitError("Add a remote in Manage Remotes before publishing this branch.")
        return PublicationSource(repo.path, branch, sha, tuple(sorted(remotes)), tuple(settings))
    except (pygit2.GitError, OSError, ValueError, KeyError) as exc:
        raise GitError("Cannot verify the current branch and remote settings.") from exc


def validate_publication(source: PublicationSource, remote: str, branch: str) -> None:
    """Validate form input against the snapshot, without disk or network access."""
    if remote not in source.remotes:
        raise GitError("Choose a remote.")
    if (
        not branch or branch in ("HEAD", "@") or branch.startswith(("-", "refs/"))
        or "\0" in branch or not pygit2.reference_is_valid_name(f"refs/heads/{branch}")
    ):
        raise InvalidRefError("Enter a valid branch name, for example feature/login.")

    def values(option: str) -> list[str]:
        return [v for k, v in source.settings if k == f"remote.{remote}.{option}"]

    urls = values("url")
    if len(urls) != 1 or not urls[0] or (values("pushurl") or urls) != urls:
        raise GitError("Choose a remote with a single matching fetch and push URL.")
    if any(v.lower() not in ("false", "no", "off", "0") for v in values("mirror")):
        raise GitError("Publishing a single branch to a mirror remote is unsafe.")
    # Git updates local tracking refs on push. Refuse mappings which could
    # update another checkout, a tag or more than one local tracking ref.
    specs = [v.removeprefix("+") for v in values("fetch")]
    canonical = f"refs/heads/*:refs/remotes/{remote}/*"
    exact = f"refs/heads/{branch}:refs/remotes/{remote}/{branch}"
    if specs not in ([canonical], [exact]):
        raise GitError("Choose a remote with a single matching branch tracking rule.")


def _set_upstream(root: str, source: PublicationSource, remote: str, branch: str) -> None:
    tracking = f"refs/remotes/{remote}/{branch}"
    oid = _git(root, ["show-ref", "--hash", "--verify", "--", tracking]).strip()
    if oid != source.sha.encode():
        raise GitError("The tracking reference does not match the published commit.")
    _git(root, ["branch", f"--set-upstream-to={tracking}", "--", source.branch])


def publish_branch(
    repo: RepositoryManager, source: PublicationSource, remote: str, branch: str,
    *, set_upstream: bool, ssh_key_path: str | None, timeout: float,
) -> str | None:
    """Return a warning if the server succeeded but local tracking could not be set."""
    validate_publication(source, remote, branch)
    if publication_source(repo) != source:
        raise GitError("Repository, branch or remote settings changed. Review publication again.")
    root = repo.storage.workdir
    ref = f"refs/heads/{branch}"
    tracking = f"refs/remotes/{remote}/{branch}"
    urls = _git(root, ["remote", "get-url", "--all", "--push", "--", remote]).splitlines()
    fetch_urls = _git(root, ["remote", "get-url", "--all", "--", remote]).splitlines()
    if len(urls) != 1 or not urls[0] or urls != fetch_urls:
        raise GitError("Cannot verify a single matching destination for publication.")
    if _git(root, ["symbolic-ref", "-q", tracking], allowed=(0, 1)):
        raise GitError("Cannot publish over a symbolic tracking reference.")
    env = _ssh_environment(ssh_key_path)
    try:
        # A lease with an empty expected object ID permits creation only.
        # Pin the source commit too, rather than resolving HEAD during transfer.
        output = _git(root, [
            "-c", "push.autoSetupRemote=false", "-c", f"remote.{remote}.mirror=false",
            "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:", "--", remote, f"{source.sha}:{ref}",
        ], env=env, timeout=timeout, allowed=(0, 1))
    except GitError as exc:
        # Transport errors may contain credentials. Surface only a safe diagnostic.
        message = str(exc).lower()
        if "stale info" in message or "already exists" in message:
            raise GitError(f"{remote}/{branch} already exists. Choose a new branch name.") from exc
        reason = "The push timed out." if "timed out" in message else "Git push failed."
        raise GitError(
            f"{reason} Could not confirm publication of {remote}/{branch}. "
            "Check the server before retrying. Upstream was not changed."
        ) from exc

    # Git reports '=' (up to date) with a zero exit status when a concurrent
    # publisher created the same tip. Never claim that branch or set tracking.
    statuses = [line.split(b"\t") for line in output.splitlines() if b"\t" in line]
    if len(statuses) == 1:
        flag = statuses[0][0]
        if flag == b"=" or (flag == b"!" and b"stale info" in statuses[0][-1]):
            raise GitError(f"{remote}/{branch} already exists. Choose a new branch name.")
        if flag == b"!":
            raise GitError(
                f"The server rejected publication of {remote}/{branch}. "
                "Check permissions and branch rules. Upstream was not changed.",
            )
    if (
        len(statuses) != 1 or statuses[0][0] != b"*"
        or statuses[0][1].partition(b":")[2] != ref.encode()
    ):
        raise GitError(f"Check {remote}/{branch} on the server. Creation was not confirmed.")
    if set_upstream:
        try:
            if publication_source(repo) != source:
                raise GitError("Source or remote settings changed.")
            _set_upstream(root, source, remote, branch)
        except GitError:
            return (
                f"Published {remote}/{branch} at {source.sha[:12]}, but could not confirm "
                f"the upstream for {source.branch}. Review local tracking before pushing again."
            )
    return None
