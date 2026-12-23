"""Restricted local Git queries and filesystem checks for the submodule inventory."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryFile

from src.core.exceptions import GitError
from src.core.patch_paths import validate_patch_path
from src.core.rebase_plan import rebase_git_env
from src.core.reflog import _is_link, _valid_ref

_LIMIT = 32 * 1024 * 1024
_CONFIG_LIMIT = 4 * 1024 * 1024
_UNSAFE = "A linked, missing or unsafe submodule path prevents verification."
_FAILED = "Git could not inspect the local submodule safely."
_CONFIG_ERROR = "Inspect the submodule configuration before proceeding."
Config = dict[str, list[str]]


def _run(
    cwd: Path, args: list[str], *, data: bytes = b"", allowed: tuple[int, ...] = (0,),
    read_defaults: bool = False,
) -> bytes:
    env = {
        **rebase_git_env(),
        "GIT_ATTR_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(cwd.parent),
    }
    if not read_defaults:
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        with TemporaryFile() as output:
            result = subprocess.run(
                ["git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
                 "-c", "core.untrackedCache=false", "-c", f"core.hooksPath={os.devnull}",
                 "-c", "submodule.recurse=false", "-c", "maintenance.auto=false", *args],
                cwd=cwd, env=env, input=data, timeout=30, stdout=output, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            output.seek(0)
            raw = output.read(_LIMIT + 1)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(_FAILED) from exc
    if result.returncode not in allowed or len(raw) > _LIMIT:
        # stderr can include the raw URL, credentials or sensitive config entries.
        raise GitError(_FAILED)
    return raw


def digest(*values: object) -> str:
    result = hashlib.sha256()
    for value in values:
        data = value if isinstance(value, bytes) else repr(value).encode("utf-8")
        result.update(len(data).to_bytes(8, "big"))
        result.update(data)
    return result.hexdigest()


def metadata(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    valid = (stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if not valid or _is_link(info):
        raise GitError(_UNSAFE)
    return info


def read_file(path: Path, *, optional: bool = False) -> bytes:
    if optional and not os.path.lexists(path):
        return b""
    before = metadata(path)
    if before.st_size > _CONFIG_LIMIT:
        raise GitError(_CONFIG_ERROR)
    raw = path.read_bytes()
    if not os.path.samestat(before, metadata(path)) or before.st_size != len(raw):
        raise GitError(_UNSAFE)
    return raw


def directory_id(path: Path) -> tuple:
    info = metadata(path, directory=True)
    return (info.st_dev, info.st_ino,
            getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else 0))


def safe_path(root: Path, name: str, *, module: bool = False) -> tuple[Path, tuple]:
    """Do not resolve or inspect targets through symlinks, junctions or nested repos."""
    validate_patch_path(name)
    target, identifiers = root, []
    for part in name.split("/"):
        if target != root and os.path.lexists(target / ("HEAD" if module else ".git")):
            raise GitError("A nested repository obstructs the submodule path.")
        target /= part
        if os.path.lexists(target):
            identifiers.append(directory_id(target))
    if target.resolve() != target:
        raise GitError(_UNSAFE)
    return target, tuple(identifiers)


def parse_config(cwd: Path, raw: bytes) -> Config:
    if not raw:
        return {}
    if b"\0" in raw:
        raise GitError(_CONFIG_ERROR)
    result = {}
    rows = _run(cwd, ["config", "--no-includes", "--file", "-", "-z", "--list"], data=raw)
    for row in rows.removesuffix(b"\0").split(b"\0"):
        if row:
            key, separator, value = row.decode("utf-8").partition("\n")
            if key.lower().startswith(("include.", "includeif.")):
                raise GitError("Included submodule configuration files are not supported.")
            if not separator and key.endswith(".active"):
                value = "true"
            result.setdefault(key, []).append(value)
    return result


def setting(config: Config, key: str) -> str:
    values = config.get(key, [])
    if len(values) > 1:
        raise GitError("Repeated submodule configuration values are ambiguous.")
    return values[0] if values else ""


def default_autocrlf(cwd: Path) -> str:
    """Ask Git for this setting only, from an empty directory outside any repository."""
    value = _run(cwd, ["config", "--no-includes", "--get", "core.autocrlf"],
                 allowed=(0, 1), read_defaults=True).strip().lower()
    if value == b"input":
        return "input"
    return "true" if value in (b"true", b"yes", b"on", b"1") else "false"


class LocalGit:
    """Use explicit roots even when the child worktree is absent or uninitialized."""

    def __init__(self, cwd: Path, root: Path, admin: Path, common: Path):
        self.cwd, self.root, self.admin = cwd, root, admin
        self.common = common
        metadata(admin / "HEAD")
        if os.path.lexists(admin / "index"):
            metadata(admin / "index")
        config = read_file(common / "config")
        self.config = parse_config(cwd, config)
        worktree = b""
        if setting(self.config, "extensions.worktreeconfig").lower() in ("true", "1", "yes"):
            worktree = read_file(admin / "config.worktree", optional=True)
            self.config.update(parse_config(cwd, worktree))
        self.config_key = digest(config, worktree)
        self.options = [f"--git-dir={admin}", f"--work-tree={root}"]
        filters = {name.rsplit(".", 1)[0] for name in self.config if name.startswith("filter.")}
        for driver in sorted(filters):
            if "=" in driver or "\n" in driver:
                raise GitError(_CONFIG_ERROR)
            for name in ("clean=", "process=", "smudge=", "required=false"):
                self.options.extend(("-c", f"{driver}.{name}"))

    def query(self, *args: str, **kwargs) -> bytes:
        return _run(self.cwd, [*self.options, *args], **kwargs)

    def status(self) -> bytes:
        # A Windows checkout made by regular Git may already contain CRLF. Read
        # just its normalization setting outside any repository, never its drivers.
        options = []
        if "core.autocrlf" not in self.config:
            options = ["-c", "core.autocrlf=" + default_autocrlf(self.cwd)]
        return self.query(*options, "status", "--porcelain=v1", "--no-ahead-behind",
                          "--no-renames", "--untracked-files=all", "--ignored=matching",
                          "--ignore-submodules=all", "-z")

    def head(self) -> tuple[str, str]:
        value = read_file(self.admin / "HEAD").decode("utf-8").strip()
        branch = ""
        if value.startswith("ref: refs/heads/"):
            branch = value.removeprefix("ref: refs/heads/")
            ref = f"refs/heads/{branch}"
            if not _valid_ref(ref):
                raise GitError(_UNSAFE)
            path = self.common
            for part in ref.split("/"):
                path /= part
                if not os.path.lexists(path):
                    break  # Packed or unborn branch
                metadata(path, directory=path != self.common / ref)
        elif not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", value):
            raise GitError("Cannot verify the submodule HEAD.")
        sha = self.query("rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1))
        return sha.strip().decode("ascii"), branch

    def tree(self, sha: str) -> dict[str, str]:
        if not sha:
            return {}
        result = {}
        for row in self.query("ls-tree", "-r", "-z", "--full-tree", sha, "--").split(b"\0"):
            if row.startswith(b"160000 "):
                meta, path = row.split(b"\t", 1)
                result[os.fsdecode(path)] = meta.split()[2].decode("ascii")
        return result

    def index(self) -> tuple[dict[str, dict[int, str]], bool, str]:
        data = self.query("ls-files", "-v", "--stage", "--full-name", "-z")
        entries = {}
        special = False
        for row in data.split(b"\0"):
            if not row:
                continue
            meta, name = row.split(b"\t", 1)
            flag, mode, sha, stage = meta.split()
            special |= flag != b"H" or stage != b"0"
            if mode == b"160000" or stage != b"0" or name == b".gitmodules":
                entries.setdefault(os.fsdecode(name), {})[int(stage)] = (
                    sha.decode("ascii") if mode == b"160000" else ""
                )
        return entries, special, digest(data)

    def missing(self, shas: tuple[str, ...]) -> tuple[str, ...]:
        ids = tuple(dict.fromkeys(sha for sha in shas if sha))
        if not ids:
            return ()
        data = "\n".join(ids).encode("ascii") + b"\n"
        types = self.query("cat-file", "--batch-check=%(objecttype)", data=data)
        return tuple(sha for sha, kind in zip(ids, types.splitlines(), strict=True)
                     if kind != b"commit")
