"""A first-level, local-only view of a checkout's submodules."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.worktree_operations import common_worktree_lock


def display_url(url: str) -> str:
    """Keep the useful location but never display credentials, query or fragment."""
    if not url:
        return ""
    if any(ord(c) < 32 or ord(c) == 127 for c in url):
        return "[invalid URL]"
    location = re.split(r"[?#]", url, maxsplit=1)[0]
    scheme, separator, address = location.partition("://")
    if not separator:
        if "::" in location:
            return "[unsupported URL]"
        return location.rsplit("@", 1)[-1]
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9+.-]*", scheme):
        return "[invalid URL]"
    address = address.rsplit("@", 1)[-1]
    host = address.partition("/")[0]
    if ":" in host and "]" not in host and not host.rpartition(":")[2].isdigit():
        return "[invalid URL]"
    return scheme + separator + address


@dataclass(frozen=True)
class SubmoduleInfo:
    path: str
    name: str = ""
    url: str = field(default="", repr=False)
    config_url: str = field(default="", repr=False)
    head_sha: str = ""
    index_sha: str = ""
    child_sha: str = ""
    branch: str = ""
    child_path: str = ""
    dirty: bool = False
    conflict: bool = False
    ours_sha: str = ""
    theirs_sha: str = ""
    base_sha: str = ""
    issue: str = ""
    resolved_url: str = field(default="", repr=False)
    origin_url: str = field(default="", repr=False)
    git_dir: str = ""
    module_path: str = ""
    identity: str = field(default="", repr=False)
    target_exists: bool | None = None
    missing_shas: tuple[str, ...] = ()
    enabled: bool = True
    ignored: bool = False
    operation: str = ""
    nested: bool = False
    nested_checked_out: bool = False

    @property
    def initialized(self) -> bool:
        return bool(self.config_url)

    @property
    def detached(self) -> bool:
        return bool(self.child_sha and not self.branch)

    @property
    def staged(self) -> bool:
        return not self.conflict and self.index_sha != self.head_sha

    @property
    def missing_target(self) -> bool:
        return bool(self.index_sha and (
            self.target_exists is False or self.index_sha in self.missing_shas
        ))

    @property
    def url_changed(self) -> bool:
        url = self.resolved_url or self.url
        return bool((self.config_url and self.config_url != url)
                    or (self.origin_url and self.origin_url != (self.config_url or url)))

    @property
    def can_open(self) -> bool:
        return bool(self.child_path and self.child_sha)

    @property
    def _ready(self) -> bool:
        return bool(self.name and self.url and self.index_sha and self.enabled
                    and not (self.issue or self.conflict or self.url_changed or self.operation))

    @property
    def can_init(self) -> bool:
        return self._ready and not (self.initialized or self.dirty or self.ignored)

    @property
    def can_update(self) -> bool:
        return (self._ready and self.initialized and not self.dirty and not self.ignored
                and (not self.child_path or self.child_sha != self.index_sha))

    @property
    def display_url(self) -> str:
        return display_url(self.url)

    @property
    def display_config_url(self) -> str:
        return display_url(self.config_url)

    @property
    def display_origin_url(self) -> str:
        return display_url(self.origin_url)

    @property
    def status(self) -> str:
        if self.conflict:
            return "Gitlink conflict"
        if self.url_changed:
            return "URL changed"
        if not self.enabled:
            return "Inactive"
        if self.operation:
            return "Operation in progress"
        if self.dirty:
            return "Local changes"
        if not self.name:
            return "Unregistered"
        if not self.initialized:
            return "Not initialized"
        if self.missing_target:
            return "Missing commit"
        if self.issue:
            return "Needs attention"
        if not self.child_path:
            return "Not checked out"
        if self.child_sha != self.index_sha:
            return "Update available"
        if self.staged:
            return "Staged gitlink"
        return "Up to date"


def read_submodules(repo: RepositoryManager) -> tuple[SubmoduleInfo, ...]:
    """Inspect direct gitlinks, including missing registrations and unresolved stages."""
    from src.core.submodule_inventory import inventory

    with common_worktree_lock(repo):
        return inventory(repo)


def validate_submodule(repo: RepositoryManager, item: SubmoduleInfo) -> SubmoduleInfo:
    """Never use a previous path, URL, checkout or gitlink without rechecking it."""
    from src.core.submodule_inventory import inventory

    if isinstance(item, SubmoduleInfo) and item.identity:
        with common_worktree_lock(repo):
            current = inventory(repo, only=item.path)
            if current == (item,):
                return current[0]
    raise GitError("The submodule or its parent checkout changed. Refresh the submodule list.")
