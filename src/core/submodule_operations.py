"""Initialize a reviewed submodule or check out the parent index's exact gitlink."""
from __future__ import annotations

import os
import re
import subprocess
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from urllib.parse import unquote, urlsplit

import pygit2

from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.interactive_rebase import _read
from src.core.patch_paths import safe_patch_path, validate_patch_path
from src.core.rebase_plan import _OPERATIONS, rebase_git_env
from src.core.reflog import _directories
from src.core.repository import RepositoryManager
from src.core.submodule_inventory_git import (
    LocalGit,
    default_autocrlf,
    parse_config,
    read_file,
    safe_path,
    setting,
)
from src.core.submodules import SubmoduleInfo, read_submodules, validate_submodule
from src.core.worktree_operations import _verify_file, _windows_delete_check, common_worktree_lock

_ALLOW_FILE_TRANSPORT = False  # Enabled by a scoped monkeypatch in local bare-repository tests.
_URL_ERROR = "Use an HTTPS or SSH repository URL without credentials or URL parameters."
_HOST = r"[A-Za-z0-9][A-Za-z0-9.-]*"
_USER = r"[A-Za-z0-9_][A-Za-z0-9._-]*"


def _transport(url: str) -> str:
    if not url or url != url.strip() or any(ord(c) < 32 or ord(c) == 127 for c in url):
        return ""
    if _ALLOW_FILE_TRANSPORT and not url.startswith(("//", "\\\\")):
        if Path(url).is_absolute() or url.startswith("file:///"):
            return "file"
    if any(c in url for c in "\\?#") or any(c.isspace() for c in url):
        return ""
    if match := re.fullmatch(rf"({_USER})@({_HOST}):(.+)", url):
        protocol, path = "ssh", match.group(3)
    else:
        try:
            parts = urlsplit(url)
            protocol, path = parts.scheme, parts.path
            if (protocol not in ("https", "ssh") or not parts.hostname or parts.password
                    or not re.fullmatch(_HOST, parts.hostname) or parts.port == 0
                    or (protocol == "https" and "@" in parts.netloc)
                    or (protocol == "ssh" and "@" in parts.netloc
                        and not re.fullmatch(_USER, parts.username or ""))):
                return ""
            if not re.fullmatch(rf"(?:{_USER}@)?{_HOST}(?::[0-9]+)?", parts.netloc):
                return ""
        except ValueError:
            return ""
    # Git decodes URL escapes before passing SSH arguments to the remote.
    decoded = unquote(path).removeprefix("/")
    if (not decoded or decoded.startswith("-")
            or any(c not in "._~+@/- " and not c.isalnum() for c in decoded)
            or any(p in ("", ".", "..") for p in decoded.rstrip("/").split("/"))):
        return ""
    return protocol


def transport_issue(url: str) -> str:
    """Return a display-safe explanation without echoing URL credentials."""
    return "" if _transport(url) else _URL_ERROR


_STALE = "Submodule or checkout changed. Refresh the list before trying again."
_BLOCKED = "Check the submodule URL, registration and operation status before continuing."
_DIRTY = "Preserve local changes and ignored files in the submodule before updating."
_CONFIG = "Cannot safely use this repository's Git configuration for submodule operations."
_OPTIONS = (
    "core.fsmonitor=false", "core.untrackedCache=false", "core.splitIndex=false",
    "core.protectHFS=true", "core.protectNTFS=true", "gc.auto=0", "maintenance.auto=false",
    "submodule.recurse=false", "fetch.recurseSubmodules=false", "fetch.fsckObjects=true",
    "transfer.fsckObjects=true", "http.followRedirects=false", "http.sslVerify=true",
    "credential.interactive=false", "credential.helper=", "protocol.allow=never",
)


class _Git:
    """Local validation has no transports. Only the reviewed transfer enables one."""

    def __init__(self, repo: RepositoryManager, directory: Path) -> None:
        self.admin, self.common = _directories(repo)
        self.root = Path(repo.storage.workdir).resolve(strict=True)
        self.temp = directory
        hooks = directory / "empty"
        hooks.mkdir()
        self.options = [*_OPTIONS, f"core.hooksPath={hooks.as_posix()}"]
        self.env = {
            **rebase_git_env(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1", "GIT_TEMPLATE_DIR": str(hooks),
            "GIT_PROTOCOL_FROM_USER": "0", "SSH_ASKPASS_REQUIRE": "never",
            "GIT_SSH_VARIANT": "ssh",
            "GIT_SSH_COMMAND": "ssh -F /dev/null -oBatchMode=yes -oStrictHostKeyChecking=yes",
        }
        # Git's HTTP prompt also uses SSH_ASKPASS, independently of SSH itself.
        self.env.pop("SSH_ASKPASS", None)

    def run(
        self, *args: str, child: SubmoduleInfo | None = None, protocol: str = "",
        index: Path | None = None, failure: str = _STALE, standalone: bool = False,
    ) -> bytes:
        admin = child.git_dir if child else self.admin
        root = (child.child_path or self.temp) if child else self.root
        location = [f"--git-dir={admin}", f"--work-tree={root}"]
        if standalone:
            root, location = self.temp, []
        env = {**self.env, "GIT_ALLOW_PROTOCOL": protocol}
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        cmd = [
            "git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
            *location,
            *(opt for value in self.options for opt in ("-c", value)), *args,
        ]
        # Neither the command line nor Git's diagnostics are safe to publish:
        # either may contain URLs or credentials from the remote.
        with TemporaryFile() as output:
            result = subprocess.run(
                cmd, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.DEVNULL, check=False, timeout=300 if protocol else 60,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if result.returncode:
                raise GitError(failure)
            output.seek(0)
            data = output.read(32 * 1024 * 1024 + 1)
            if len(data) > 32 * 1024 * 1024:
                raise GitError("Too many submodule entries to verify safely.")
            return data

    def check_config(self, path: Path) -> set[str]:
        entries = parse_config(self.temp, read_file(path))
        filters = set()
        for raw, values in entries.items():
            key = raw.lower()
            if (key.startswith(("include.", "includeif.", "url.", "http.", "credential."))
                    or key in ("core.askpass", "extensions.partialclone", "core.gitproxy")
                    or key.startswith("remote.") and (
                        ":" in key or key.endswith((".vcs", ".uploadpack", ".proxy", ".promisor"))
                    )
                    or key.startswith("submodule.") and key.endswith(".update")
                    and any(value.lstrip().startswith("!") for value in values)
                    or key.startswith("merge.") and key.endswith(".driver")):
                raise GitError(_CONFIG)
            if key.startswith("filter."):
                name = raw.rsplit(".", 1)[0]
                if not re.fullmatch(r"filter\.[\w.-]+", name):
                    raise GitError(_CONFIG)
                filters.add(name)
        for name in sorted(filters):
            self.options.extend(f"{name}.{key}=" for key in ("clean", "smudge", "process"))
            self.options.append(f"{name}.required=false")
        return set(entries)

    def check_detached(self, item: SubmoduleInfo, sha: str) -> None:
        if sha == item.index_sha:
            return
        references = self.run(
            "for-each-ref", "--count=1", "--format=%(refname)",
            f"--contains={sha}", "refs/heads", "refs/remotes", "refs/tags", child=item,
        )
        if not references.strip():
            raise GitError("Create a branch for the detached submodule commit before updating.")

    def check_files(self, item: SubmoduleInfo) -> None:
        """Check the real bytes, including edits masked by Git index flags or stat hits."""
        if not item.child_path:
            destination = self.root / item.path
            if destination.exists() and any(destination.iterdir()):
                raise DirtyWorkTreeError(_DIRTY)
            if item.git_dir:
                # Deinit leaves a private index behind. Recreating the working
                # directory must not reset a staged change or lose a local tip.
                self.run(
                    "diff-index", "--cached", "--quiet", "--no-ext-diff", "--no-textconv",
                    "--ignore-submodules=none", "HEAD", "--", child=item, failure=_DIRTY,
                )
                head = read_file(Path(item.git_dir) / "HEAD").decode().strip()
                if not head.startswith("ref: refs/heads/"):
                    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head):
                        raise GitError(_STALE)
                    self.check_detached(item, head)
            return
        root = Path(item.child_path)
        for row in self.run("ls-files", "-v", "--stage", "-z", child=item).split(b"\0"):
            if not row:
                continue
            header, name = row.split(b"\t", 1)
            flag, mode, oid, stage = header.split()
            if flag != b"H" or stage != b"0":
                raise DirtyWorkTreeError(_DIRTY)
            if mode == b"160000":
                continue  # validate_submodule checked any nested worktree separately.
            if mode not in (b"100644", b"100755"):
                raise GitError("Submodules containing symbolic links cannot be updated safely.")
            path = safe_patch_path(root, name.decode())
            try:
                _windows_delete_check(path)
                _verify_file(path, oid)
            except GitError:
                raise DirtyWorkTreeError(_DIRTY) from None
        if item.detached:
            self.check_detached(item, item.child_sha)

    def verify_index(self, item: SubmoduleInfo) -> Path:
        # Pin the reviewed gitlink in a private index. A concurrent git add in
        # the superproject must never change which commit this update selects.
        index = self.temp / "index"
        index.write_bytes(_read(self.admin / "index", 128 * 1024 * 1024))
        record = self.run("ls-files", "--stage", "-z", "--", item.path, index=index)
        if record != f"160000 {item.index_sha} 0\t{item.path}\0".encode():
            raise GitError(_STALE)
        return index

    def fetch_target(self, item: SubmoduleInfo) -> None:
        # Fetch just the approved object. Never follow a branch's configured
        # remote, write FETCH_HEAD or update the user's branch/refspecs.
        self.run(
            "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
            "--no-auto-maintenance", "--", item.config_url, item.index_sha,
            child=item, protocol=_transport(item.config_url),
            failure="Cannot fetch the pinned submodule commit. Check access and availability.",
        )

    def check_target(self, item: SubmoduleInfo) -> None:
        if self.run("cat-file", "-t", item.index_sha, child=item).strip() != b"commit":
            raise GitError("The gitlink target is not a commit.")
        files = self.run("ls-tree", "-r", "-z", item.index_sha, "--", child=item)
        for row in files.split(b"\0"):
            if row:
                metadata, path = row.split(b"\t", 1)
                if metadata.split()[0] not in (b"100644", b"100755", b"160000"):
                    raise GitError("Submodule target contains an unsupported file type.")
                validate_patch_path(path.decode())

    def prepare_clone(self, item: SubmoduleInfo, directory: Path) -> Path:
        # A plain submodule update creates a .git pointer even if the pinned
        # object is missing. Verify a private clone before exposing any checkout.
        self.run(
            "clone", "--no-checkout", "--no-recurse-submodules", "--no-local", "--",
            item.config_url, str(directory), standalone=True, protocol=_transport(item.config_url),
            failure="Cannot clone the submodule. Check access and availability.",
        )
        admin = directory / ".git"
        local = LocalGit(self.temp, directory, admin, admin)
        if setting(local.config, "remote.origin.url") != item.config_url:
            raise GitError("The cloned submodule URL differs from the approved URL.")
        pending = replace(item, git_dir=str(admin))
        if local.missing((item.index_sha,)):
            self.fetch_target(pending)
        self.check_target(pending)
        if local.head()[0]:
            self.run("read-tree", "HEAD", child=pending)
        return admin

    def install_clone(self, item: SubmoduleInfo, admin: Path) -> None:
        # Same-volume rename installs the repository like a deinitialized
        # submodule. Git then owns the pointer, worktree config and checkout.
        target, _ = safe_path(self.admin, f"modules/{item.name}", module=True)
        if target != Path(item.module_path) or os.path.lexists(target):
            raise GitError(_STALE)
        target.parent.mkdir(parents=True, exist_ok=True)
        admin.rename(target)


def _check_action(item: SubmoduleInfo, update: bool) -> None:
    if item.dirty or item.ignored:
        raise DirtyWorkTreeError(_DIRTY)
    if transport_issue(item.resolved_url or item.url):
        raise GitError(_URL_ERROR)
    if (item.operation or item.conflict or item.url_changed
            or not (item.can_update if update else item.can_init)):
        raise GitError(_BLOCKED)
    if update and item.git_dir and item.origin_url != item.config_url:
        raise GitError("The submodule remote differs from the registered URL.")


def _apply(repo: RepositoryManager, item: SubmoduleInfo, *, update: bool) -> None:
    with ExitStack() as stack:
        stack.enter_context(common_worktree_lock(repo))
        item = validate_submodule(repo, item)
        _check_action(item, update)
        if item.child_path:
            child = RepositoryManager(item.child_path)
            stack.callback(child.close)
            stack.enter_context(common_worktree_lock(child))
            child.release_handles()
        directory = Path(stack.enter_context(TemporaryDirectory(prefix="gp-sub-")))
        git = _Git(repo, directory)
        git.check_config(git.root / ".gitmodules")
        git.check_config(git.common / "config")
        if os.path.lexists(git.admin / "config.worktree"):
            git.check_config(git.admin / "config.worktree")
        child_keys = set()
        if item.git_dir:
            child_keys = git.check_config(Path(item.git_dir) / "config")
            if os.path.lexists(Path(item.git_dir) / "config.worktree"):
                child_keys.update(git.check_config(Path(item.git_dir) / "config.worktree"))
        if git.run("ls-files", "--unmerged", "-z"):
            raise GitError("Resolve the superproject's index conflicts first.")
        index = git.verify_index(item)
        clone = None
        if update:
            if "core.autocrlf" not in child_keys:
                git.options.append("core.autocrlf=" + default_autocrlf(directory))
            git.check_files(item)
            if not item.git_dir:
                work = stack.enter_context(TemporaryDirectory(prefix="gp-clone-", dir=git.admin))
                clone = git.prepare_clone(item, Path(work))
            else:
                if item.missing_target:
                    git.fetch_target(item)
                    # The pinned object may bring a previously missing parent
                    # gitlink with it. Permit only these availability changes.
                    missing = tuple(sha for sha in item.missing_shas if sha != item.index_sha)
                    if missing:
                        admin = Path(item.git_dir)
                        missing = LocalGit(directory, directory, admin, admin).missing(missing)
                    item = replace(item, target_exists=True, missing_shas=missing)
                git.check_target(item)
        repo.release_handles()
        validate_submodule(repo, item)
        for name in (*_OPERATIONS, "index.lock", "HEAD.lock"):
            if os.path.lexists(git.admin / name):
                raise GitError("Finish the current Git operation first.")
        if update:
            if clone:
                git.install_clone(item, clone)
            git.run(
                "submodule", "update", "--checkout", "--no-fetch", "--no-recommend-shallow",
                "--", item.path, index=index,
                failure="Cannot check out the pinned submodule commit. Check access and status.",
            )
        else:
            git.run("submodule", "init", "--", item.path, index=index,
                    failure="Cannot initialize the submodule. Check the parent configuration.")
        current = next((row for row in read_submodules(repo) if row.path == item.path), None)
        if (not current or current.index_sha != item.index_sha or current.url_changed
                or current.config_url != (item.resolved_url or item.url)
                or update and (current.child_sha != item.index_sha or not current.detached)):
            raise GitError("Submodule verification failed. Refresh and inspect the checkout.")


def _mutate(repo: RepositoryManager, item: SubmoduleInfo, *, update: bool) -> None:
    try:
        _apply(repo, item, update=update)
    except subprocess.TimeoutExpired:
        raise GitError("Submodule operation timed out. Refresh and retry.") from None
    except (OSError, ValueError, RuntimeError, pygit2.GitError):
        raise GitError("Cannot verify or change the submodule checkout.") from None


def init_submodule(repo: RepositoryManager, item: SubmoduleInfo) -> None:
    """Register the approved URL without cloning the submodule or following its branch."""
    _mutate(repo, item, update=False)


def update_submodule(repo: RepositoryManager, item: SubmoduleInfo) -> None:
    """Check out the approved index commit without updating URLs or nested modules."""
    _mutate(repo, item, update=True)
