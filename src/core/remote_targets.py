"""Resolve the current branch's incoming and outgoing Git destinations."""
from __future__ import annotations

from dataclasses import dataclass, field

import pygit2

from src.core.exceptions import GitError
from src.core.remote.repository import RemoteRepositoryManager
from src.core.repository import RepositoryManager


@dataclass(frozen=True)
class RemoteTargets:
    branch: str | None = None
    fetch: str | None = None
    upstream: str | None = None
    push_remote: str | None = None
    push_branch: str | None = None
    push_error: str = ""
    # Equality also binds an open menu to its checkout and configured endpoints.
    # URLs may contain credentials, so keep them out of repr, logs and labels.
    context: tuple[str, ...] = field(default=(), repr=False)

    @property
    def push_refspec(self) -> str | None:
        if self.branch and self.push_branch:
            return f"refs/heads/{self.branch}:refs/heads/{self.push_branch}"
        return None


def remote_targets(
    repo: RepositoryManager | pygit2.Repository | RemoteRepositoryManager,
) -> RemoteTargets:
    """Read config, including tracking branches not present locally until the next fetch."""
    try:
        return _resolve(repo)
    except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
        raise GitError(f"Cannot read remote settings: {exc}") from exc


def _resolve(
    repo: RepositoryManager | pygit2.Repository | RemoteRepositoryManager,
) -> RemoteTargets:
    if isinstance(repo, RemoteRepositoryManager):
        # Only the worker opens a connection. Menus use the same immutable
        # snapshot as the graph, including tracking refs not fetched yet.
        head, branch = repo.head_info()
        names = [item.name for item in repo.list_remotes()]
        config = repo.remote_config()
        identity = (repo.path, head or "", *(repo.remote_signature(n).hex() for n in names))

        def values(key: str) -> list[str]:
            return config.get(key, [])
    elif isinstance(repo, RepositoryManager) and repo.cli:
        cli = repo.cli
        identity = (cli.path,)
        _, branch = cli.head_info()
        names = cli.text("remote").splitlines()
        # A single read avoids spawning one Git process for every option.
        config: dict[str, list[str]] = {}
        records = cli.git(
            "config", "--null", "--get-regexp", r"^(branch|remote|push)\.", allowed=(0, 1),
        )
        for item in records.decode("utf-8", "replace").split("\0"):
            key, _, value = item.partition("\n")
            config.setdefault(key, []).append(value)

        def values(key: str) -> list[str]:
            return config.get(key, [])
    else:
        r = repo.repo if isinstance(repo, RepositoryManager) else repo
        identity = (r.path,)
        branch = None if r.head_is_unborn or r.head_is_detached else r.head.shorthand
        names = list(r.remotes.names())
        settings = r.config

        def values(key: str) -> list[str]:
            return list(settings.get_multivar(key))

    def option(key: str) -> str | None:
        items = values(key)
        return items[-1] if items else None

    only = names[0] if len(names) == 1 else None
    if not branch or branch == "HEAD":
        return RemoteTargets(fetch=only, context=(*identity, *values(f"remote.{only}.url")))
    incoming = option(f"branch.{branch}.remote")
    fetch = incoming if incoming in names else only if incoming is None else None
    context = (*identity, *values(f"remote.{fetch}.url")) if fetch else identity
    merges = values(f"branch.{branch}.merge")
    upstream = None
    if (
        fetch and incoming and len(merges) == 1 and merges[0].startswith("refs/heads/")
        and pygit2.reference_is_valid_name(merges[0])
    ):
        upstream = merges[0].removeprefix("refs/heads/")

    outgoing = option(f"branch.{branch}.pushremote") or option("remote.pushdefault") or incoming
    if not upstream:
        return RemoteTargets(
            branch, fetch, push_error="Set an upstream before pushing.", context=context,
        )
    if outgoing not in names:
        return RemoteTargets(
            branch, fetch, upstream, push_error="Configure a valid push remote.", context=context,
        )
    mode = option("push.default")
    urls = values(f"remote.{outgoing}.pushurl") or values(f"remote.{outgoing}.url")
    if (
        len(urls) != 1 or values(f"remote.{outgoing}.push")
        or option(f"remote.{outgoing}.mirror") not in (None, "false", "no", "off", "0")
        or mode not in (None, "simple", "current", "upstream", "tracking")
        or (mode in ("upstream", "tracking") and outgoing != incoming)
        or (mode == "simple" and outgoing == incoming and branch != upstream)
    ):
        return RemoteTargets(
            branch, fetch, upstream, push_error="No single safe push target. Check push settings.",
            context=context,
        )
    # A fork publishes the local name. On the upstream remote the app targets
    # the configured branch explicitly, even when the local name differs.
    dest = branch if outgoing != incoming or mode == "current" else upstream
    return RemoteTargets(branch, fetch, upstream, outgoing, dest, context=(*context, *urls))
