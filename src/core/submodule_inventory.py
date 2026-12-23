"""Reconcile .gitmodules, parent gitlinks and verified local child checkouts."""
from __future__ import annotations

import os
import unicodedata
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.exceptions import GitError
from src.core.patch_paths import patch_parents
from src.core.repository import RepositoryManager
from src.core.submodule_inventory_git import (
    Config,
    LocalGit,
    digest,
    directory_id,
    metadata,
    parse_config,
    read_file,
    safe_path,
    setting,
)
from src.core.submodules import SubmoduleInfo
from src.core.worktree_inventory import WorktreeInfo, _locate, common_git_dir

_UNSAFE = "The child checkout does not belong to this submodule."
_INVALID = "Cannot safely inspect the submodule checkout or its configuration."
_NESTED = "Update or preserve the nested submodules separately before switching commits."
_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, pygit2.GitError)
_OPERATIONS = {
    "rebase-apply": "rebase/am", "rebase-merge": "rebase", "MERGE_HEAD": "merge",
    "CHERRY_PICK_HEAD": "cherry-pick", "REVERT_HEAD": "revert", "sequencer": "sequencer",
    "BISECT_LOG": "bisect", "BISECT_START": "bisect", "index.lock": "index locked",
    "HEAD.lock": "HEAD locked", "config.lock": "config locked",
}


def _operation(admin: Path) -> str:
    return next((value for name, value in _OPERATIONS.items()
                 if os.path.lexists(admin / name)), "")


def _relative(git: LocalGit, branch: str, url: str) -> str:
    if not url.startswith(("./", "../")):
        return url
    remote = setting(git.config, f"branch.{branch}.remote") if branch else ""
    base = setting(git.config, f"remote.{remote or 'origin'}.url") or git.root.as_posix()
    base = base.rstrip("/")
    # Treat Git's base repository as a directory. Never let ../ consume the
    # host, or allow a malformed relative URL to turn into a different host.
    prefix = ""
    if "://" in base:
        scheme, _, rest = base.partition("://")
        host, _, base = rest.partition("/")
        prefix = f"{scheme}://{host}/"
    elif ":" in base:
        host, _, base = base.partition(":")
        prefix = host + ":"
    if base.startswith("/"):
        prefix += "/"
        base = base[1:]
    while url.startswith(("./", "../")):
        if url.startswith("../"):
            if not base:
                raise GitError("Cannot resolve the relative submodule URL.")
            base = base.rpartition("/")[0]
        url = url.split("/", 1)[1]
    return prefix + (base + "/" if base else "") + url


def _active(git: LocalGit) -> set[str] | None:
    specs = git.config.get("submodule.active", [])
    if not specs:
        return None
    return set(map(os.fsdecode, git.query("ls-files", "-z", "--", *specs).split(b"\0")))


def _enabled(config: Config, key: str, path: str, active: set[str] | None) -> bool:
    if key not in config:
        return active is None or path in active
    value = setting(config, key).lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off", ""):
        return False
    raise GitError("Invalid submodule activation setting.")


def _pointer(root: Path, raw: str, expected: Path) -> bool:
    # Compare lexically first, without accessing an attacker-controlled target.
    path = Path(raw)
    if path.is_absolute():
        return path == expected
    return (raw.replace("\\", "/") == os.path.relpath(expected, root).replace("\\", "/")
            and Path(os.path.abspath(root / path)) == expected)


def _probe_child(
    parent: LocalGit, item: SubmoduleInfo, root: Path, admin: Path, depth: int,
) -> SubmoduleInfo:
    pointer = root / ".git"
    attached = os.path.lexists(pointer)
    if not attached and root.is_dir() and any(root.iterdir()):
        return replace(item, dirty=True, issue="Local files occupy the submodule directory.")
    if not attached and not admin.exists():
        return item
    if depth > 1:
        return replace(item, issue=_NESTED)
    if attached:
        raw = read_file(pointer).decode("utf-8").rstrip("\r\n")
        if not raw.startswith("gitdir: ") or not _pointer(root, raw[8:], admin):
            raise GitError(_UNSAFE)
    else:
        raw = ""
    for folder in (admin, admin / "objects", admin / "refs"):
        metadata(folder, directory=True)
    for folder in ("objects/info", "objects/pack", "refs/heads", "refs/remotes", "info"):
        if os.path.lexists(admin / folder):
            metadata(admin / folder, directory=True)
    for file in ("packed-refs", "config.worktree", "info/attributes"):
        if os.path.lexists(admin / file):
            metadata(admin / file)
    if any(os.path.lexists(admin / path) for path in (
        "commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates",
    )):
        raise GitError(_UNSAFE)
    git = LocalGit(parent.cwd, root, admin, admin)
    location = setting(git.config, "core.worktree")
    if (location and not _pointer(admin, location, root)) or (attached and not location):
        raise GitError(_UNSAFE)
    if setting(git.config, "core.bare").lower() not in ("", "false", "no", "0"):
        raise GitError(_UNSAFE)
    origin = setting(git.config, "remote.origin.url")
    missing = git.missing((item.head_sha, item.index_sha, item.base_sha,
                           item.ours_sha, item.theirs_sha))
    result = replace(
        item, git_dir=str(admin), origin_url=origin, missing_shas=missing,
        target_exists=item.index_sha not in missing if item.index_sha else None,
        identity=digest(item.identity, git.config_key, raw, read_file(admin / "HEAD")),
        operation=_operation(admin) or item.operation,
    )
    if not attached:
        return result
    metadata(admin / "index")
    sha, branch = git.head()
    if not sha or git.missing((sha,)):
        raise GitError("The child checkout has no valid HEAD commit.")
    entries, special, index = git.index()
    status = git.status()
    rows = [row for row in status.split(b"\0") if row]
    ignored = any(row.startswith(b"!! ") for row in rows)
    dirty = special or any(not row.startswith(b"!! ") for row in rows)
    result = replace(
        result, child_sha=sha, branch=branch, child_path=str(root), dirty=dirty, ignored=ignored,
        identity=digest(result.identity, sha, branch, index, status, _worktree_changes(root, rows)),
    )
    return _nested(git, result, entries, index, depth)


def _worktree_changes(root: Path, rows: list[bytes]) -> tuple:
    # A second edit to a file already marked M does not change porcelain output.
    versions = []
    for row in rows:
        path = root / os.fsdecode(row[3:]).rstrip("/")
        if os.path.lexists(path):
            info = path.lstat()
            versions.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
    return tuple(versions)


def _nested(
    git: LocalGit, item: SubmoduleInfo, entries: dict, index: str, depth: int,
) -> SubmoduleInfo:
    # Explicit, bounded inspection avoids Git recursing into unchecked worktrees
    # where different filters, filesystem monitors and hooks may be installed.
    children = _direct(git, item.child_sha, item.branch, entries, index, depth + 1)
    checked = [child for child in children if child.child_path]
    dirty = any(child.dirty or child.staged or child.conflict or
                (child.child_sha and child.child_sha != child.index_sha) for child in children)
    unsafe = any(child.issue or child.operation or child.ignored or child.url_changed
                 for child in children)
    if checked and item.index_sha != item.child_sha:
        if not item.target_exists:
            unsafe = True
        else:
            target = git.tree(item.index_sha)
            unsafe |= any(target.get(child.path) != child.index_sha for child in checked)
    return replace(
        item, nested=bool(children), nested_checked_out=bool(checked),
        dirty=item.dirty or bool(dirty), ignored=item.ignored or any(c.ignored for c in children),
        issue=_NESTED if unsafe else item.issue,
        identity=digest(item.identity, *(c.identity for c in children)),
    )


def _inspect(git: LocalGit, item: SubmoduleInfo, depth: int) -> SubmoduleInfo:
    root, ids = safe_path(git.root, item.path)
    if not item.name or item.name.startswith("-") or item.path.startswith("-"):
        return replace(item, issue="Missing or invalid submodule registration in .gitmodules.")
    admin, modules = safe_path(git.admin, f"modules/{item.name}", module=True)
    item = replace(item, module_path=str(admin), identity=digest(item.identity, ids, modules))
    item = _probe_child(git, item, root, admin, depth)
    if item.issue or item.conflict:
        return item
    if not item.index_sha:
        return replace(item, issue="The parent index has no gitlink at this path.")
    if not item.url:
        return replace(item, issue="The submodule URL is missing from .gitmodules.")
    if item.git_dir and not item.origin_url:
        return replace(item, issue="The child repository has no origin URL.")
    if item.url_changed:
        return replace(item, issue="Review the URL change and synchronize URLs before updating.")
    if not depth and (item.can_init or item.can_update):
        from src.core.submodule_operations import transport_issue

        return replace(item, issue=transport_issue(item.resolved_url))
    return item


def _ambiguous(values: list[str]) -> set[str]:
    if any(len(name) > 4096 or name.count("/") >= 256 for name in values):
        raise GitError("A submodule path is too long or too deeply nested.")
    keys = [unicodedata.normalize("NFC", value).casefold() for value in values]
    counts = Counter(keys)
    parents = {part for name in keys for part in patch_parents(name)}
    return {value for value, key in zip(values, keys, strict=True)
            if counts[key] > 1 or key in parents or any(p in counts for p in patch_parents(key))}


def _direct(
    git: LocalGit, sha: str, branch: str, entries: dict, index: str, depth: int = 0,
    *, only: str | None = None,
) -> tuple[SubmoduleInfo, ...]:
    versions = git.tree(sha)
    links = {path for path, stages in entries.items() if any(stages.values())}
    control = read_file(git.root / ".gitmodules", optional=True)
    config = parse_config(git.cwd, control)
    names = {}
    for key, values in config.items():
        if key.startswith("submodule.") and key.endswith(".path"):
            for path in values:
                names.setdefault(path, []).append(key[10:-5])
    paths = sorted(set(names) | set(versions) | links)
    if not paths:
        return ()
    active = _active(git)
    identity = digest(git.root, directory_id(git.root), git.admin, directory_id(git.admin),
                      git.config_key, sha, branch, index, control)
    parent_operation = _operation(git.admin)
    result = []
    bad_paths = _ambiguous(paths)
    bad_names = _ambiguous([name for registered in names.values() for name in registered])
    for path in paths:
        # Revalidate all parent metadata and aliases but only probe the selected
        # submodule's own checkout when confirming a single action.
        if only is not None and path != only:
            continue
        stages = entries.get(path, {})
        registered = names.get(path, [])
        name = registered[0] if registered else ""
        key = f"submodule.{name}."
        item = SubmoduleInfo(
            path, name, head_sha=versions.get(path, ""), index_sha=stages.get(0, ""),
            base_sha=stages.get(1, ""), ours_sha=stages.get(2, ""), theirs_sha=stages.get(3, ""),
            conflict=any(stages), operation=parent_operation, identity=identity,
        )
        try:
            if len(registered) > 1 or path in bad_paths or name in bad_names:
                raise GitError("Duplicate or overlapping submodule registrations.")
            if any(entries.get(".gitmodules", {})):
                raise GitError("Resolve the .gitmodules conflict before proceeding.")
            url = setting(config, key + "url")
            item = replace(
                item, url=url, config_url=setting(git.config, key + "url"),
                resolved_url=_relative(git, branch, url),
                enabled=_enabled(git.config, key + "active", path, active),
            )
            if any(setting(source, key + "update").lstrip().startswith("!") for source in (
                config, git.config,
            )):
                raise GitError("Custom submodule update commands are not supported.")
            item = _inspect(git, item, depth)
        except GitError as exc:
            item = replace(item, issue=str(exc))
        except _ERRORS:
            item = replace(item, issue=_INVALID)
        result.append(item)
    return tuple(result)


def inventory(repo: RepositoryManager, *, only: str | None = None) -> tuple[SubmoduleInfo, ...]:
    try:
        if not repo.storage.workdir:
            raise GitError("Submodules require a local working directory.")
        root = Path(repo.storage.workdir).resolve(strict=True)
        admin, common = Path(repo.storage.path), Path(common_git_dir(repo))
        row = _locate(WorktreeInfo(
            path=str(root), common_dir=str(common), is_main=admin == common,
        ), check_operation=False)
        if Path(row.git_dir) != admin:
            raise GitError(_UNSAFE)
        with TemporaryDirectory(prefix="git-py-modules-") as directory:
            git = LocalGit(Path(directory), root, admin, common)
            sha, branch = git.head()
            entries, _, index = git.index()
            return _direct(git, sha, branch, entries, index, only=only)
    except _ERRORS as exc:
        raise GitError(_INVALID) from exc
