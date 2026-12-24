"""Server-side remote management with guarded Undo/Redo of settings and tracking refs."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

import pygit2

from src.core.exceptions import GitError
from src.core.models import RemoteInfo
from src.core.remote.clone import _valid_source
from src.core.remote.mutation import ensure_writable, run
from src.core.remote.parsers import parse_remote_config
from src.core.remote.repository import REMOTE_CONFIG, RemoteRepositoryManager

_CHANGED = "Remote settings or tracking branches changed. Refresh and review the remote again."
_UNSAFE = "This remote cannot be safely restored. Manage its configuration on the server."
_URL = "Enter a repository URL or server path without credentials, tokens or custom helpers."


def validate_remote_name(name: str) -> None:
    if (not isinstance(name, str) or not name or not name.isprintable()
            or name in ("@", "HEAD") or name.startswith("-") or "\ufffd" in name or "=" in name
            or not pygit2.reference_is_valid_name(f"refs/remotes/{name}")):
        raise GitError("Enter a valid Git remote name.")


def validate_remote_url(url: str) -> None:
    """Only accept ordinary repositories. Never include a rejected address in diagnostics."""
    if (not isinstance(url, str) or not url or url != url.strip() or not url.isprintable()
            or url.startswith(("-", "//", "\\")) or "?" in url or "#" in url or "\ufffd" in url):
        raise GitError(_URL)
    if url.startswith("file://"):
        try:
            parts = urlsplit(url)
        except ValueError:
            raise GitError(_URL) from None
        path = unquote(parts.path)
        if (parts.netloc not in ("", "localhost") or not path.startswith("/")
                or path.startswith("//") or not path.isprintable() or "\\" in path):
            raise GitError(_URL)
        return
    if re.match(r"^[A-Za-z]:[\\/](?![\\/])", url) or ":" not in url:
        return
    if not _valid_source(re.sub(r"^(?:http|git)://", "https://", url)):
        raise GitError(_URL)


def list_remotes(repo: RemoteRepositoryManager) -> list[RemoteInfo]:
    """Read live effective addresses and configured refspecs in a single trip."""
    if not repo.is_open:
        raise GitError("Open the SSH repository before listing remotes.")
    config, verbose = repo._batch([REMOTE_CONFIG, ("remote", "-v")])
    if config.returncode != 1 or config.stdout:
        config.raise_for_status()
    verbose.raise_for_status()
    return parse_remote_config(config.stdout, verbose.stdout).remotes


_Settings = tuple[tuple[str, str], ...]
_Refs = tuple[tuple[str, str, str], ...]
_Tracking = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _State:
    settings: _Settings = field(repr=False)
    refs: _Refs
    rewrites: bytes

    @property
    def tracking(self) -> _Tracking:
        return tuple((ref.removeprefix("refs/remotes/"), oid) for ref, oid, _ in self.refs)


def _settings(data: bytes, name: str, protected: _Settings) -> _Settings:
    """Capture only keys that git remote remove can affect, including branch upstreams."""
    if data and not data.endswith(b"\0"):
        raise GitError(_UNSAFE)
    items = []
    keys = {key for key, _ in protected}
    section = "remote." + name
    for item in data.split(b"\0"):
        if not item:
            continue
        key, sep, raw = item.partition(b"\n")
        option = key.decode("utf-8", "replace")
        prefix, _, field_name = option.rpartition(".")
        if prefix == section:
            keys.add(option)
        elif option == "remote.pushdefault" or prefix.startswith("branch."):
            if field_name in ("remote", "pushremote", "pushdefault") and raw == name.encode():
                keys.add(option)
                if field_name == "remote":
                    keys.add(prefix + ".merge")
        else:
            continue
        items.append((option, raw.decode("utf-8", "replace") if sep else "true"))
    selected = []
    for key, value in items:
        if key not in keys:
            continue
        if not key.isprintable() or "\ufffd" in key + value or value and not value.isprintable():
            raise GitError(_UNSAFE)
        field_name = key.rpartition(".")[2]
        if field_name in ("url", "pushurl"):
            validate_remote_url(value)
        elif field_name == "fetch":
            # Never let remote remove prune a different remote's namespace.
            dest = value.partition(":")[2]
            if dest and not dest.startswith(f"refs/remotes/{name}/"):
                raise GitError(_UNSAFE)
        elif field_name not in (
            "push", "mirror", "prune", "prunetags", "tagopt", "skipdefaultupdate",
            "skipfetchall", "partialclonefilter", "promisor", "followremotehead",
            "remote", "merge", "pushremote", "pushdefault",
        ) or "://" in value:
            # Unknown or credential-bearing values must not enter Undo or SSH argv.
            raise GitError(_UNSAFE)
        selected.append((key, value))
    # Order matters for multivars, not for the relative placement of sections.
    return tuple(sorted(selected, key=lambda x: x[0]))


def _capture(
    repo: RemoteRepositoryManager, name: str, protected: _Settings = (), *,
    expected: bytes | None = None,
) -> _State:
    prefix = f"refs/remotes/{name}/"
    local, effective, tips = repo._batch((
        ("config", "--local", "--no-includes", *REMOTE_CONFIG[1:]),
        REMOTE_CONFIG,
        ("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", prefix),
    ))
    for result in (local, effective):
        if result.returncode != 1 or result.stdout:
            result.raise_for_status()
    tips.raise_for_status()
    parsed = parse_remote_config(effective.stdout, b"")
    if expected is not None and parsed.signatures.get(name) != expected:
        raise GitError(_CHANGED)
    config = _settings(effective.stdout, name, protected)
    if _settings(local.stdout, name, protected) != config:
        raise GitError("This remote uses inherited settings. Manage it on the server.")
    refs = []
    for line in tips.stdout.splitlines():
        fields = line.decode("utf-8", "replace").split("\0")
        if len(fields) != 3 or "\ufffd" in fields[0] + fields[2]:
            raise GitError(_UNSAFE)
        ref, oid, target = fields
        if (not ref.startswith(prefix) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid)
                or target and not target.startswith(prefix)):
            raise GitError(_UNSAFE)
        refs.append((ref, oid, target))
    return _State(config, tuple(sorted(refs)), parsed.rewrites)


def _check_name(repo: RemoteRepositoryManager, name: str) -> None:
    for remote in repo.list_remotes():
        if remote.name != name and (remote.name.startswith(name + "/")
                                    or name.startswith(remote.name + "/")):
            raise GitError("Remote names must have separate tracking namespaces.")


def _remove(repo: RemoteRepositoryManager, name: str, saved: _State) -> None:
    # Git removes branch config, refs and the remote section in separate steps.
    # Detect existing locks before the first change. The inverted pattern matches
    # no value, so git config takes and releases its lock without changing a key.
    if saved.refs:
        probe = run(repo, [
            "config", "--local", "--unset-all", f"remote.{name}.gitpylockcheck", "!.*",
        ], check=False)
        if probe.returncode != 5:
            raise GitError("Cannot lock the Git configuration. Check the server and retry.")
        args = ["update-ref", "--no-deref", "--stdin", "-z"]
        rows = [f"{ref}\0{oid}\0" for ref, oid, _ in saved.refs]
        # Prepare, then abort explicitly. This also probes the packed-refs lock.
        commands = "start\0" + "".join("delete " + row for row in rows) + "prepare\0abort\0"
        result = run(repo, args, stdin_bytes=commands.encode(), check=False)
        if result.returncode and b"unknown command: start" in result.stderr:
            # Older Git only supports verify-only transactions.
            checks = "".join("verify " + row for row in rows)
            result = run(repo, args, stdin_bytes=checks.encode(), check=False)
        if result.returncode:
            raise GitError("A tracking ref changed or is locked. Check the server and retry.")
        if _capture(repo, name) != saved:
            raise GitError(_CHANGED)
    run(repo, ["remote", "remove", "--", name])


def _restore(
    repo: RemoteRepositoryManager, name: str, saved: _State, remaining: _State,
) -> None:
    """Recreate only the keys and refs actually deleted by remote remove."""
    refs = [row for row in saved.refs if row not in remaining.refs]
    if refs:
        checks = "".join(f"verify {ref}\0\0" for ref, _, _ in refs)
        run(repo, ["update-ref", "--no-deref", "--stdin", "-z"], stdin_bytes=checks.encode())
    direct = [(ref, sha) for ref, sha, target in refs if not target]
    if direct:
        objects = "".join(f"{sha}\n" for _, sha in direct).encode()
        kinds = repo._git(["cat-file", "--batch-check=%(objecttype)"], stdin_bytes=objects)
        rows = kinds.stdout.splitlines()
        if len(rows) != len(direct) or set(rows) - {b"commit", b"tag", b"tree", b"blob"}:
            raise GitError("A tracking object is no longer available on the server.")
    existing = {key for key, _ in remaining.settings}
    for key, value in saved.settings:
        if key not in existing:
            run(repo, ["config", "--local", "--add", key, value])
    if direct:
        commands = "".join(f"create {ref}\0{sha}\0" for ref, sha in direct)
        run(repo, ["update-ref", "--no-deref", "--stdin", "-z"], stdin_bytes=commands.encode())
    for ref, _, target in refs:
        if target:
            run(repo, ["symbolic-ref", ref, target])
    if _capture(repo, name) != saved:
        raise GitError("Check the restored settings and tracking branches on the server.")


@dataclass(frozen=True)
class RemoteChange:
    name: str
    added: bool
    saved: _State
    remaining: _State
    path: str
    target: object = field(repr=False)

    def replay(self, repo: RemoteRepositoryManager, *, undo: bool) -> None:
        if (self.path != repo.path or self.target != getattr(repo.transport, "target", None)):
            raise GitError("This remote belongs to another SSH checkout.")
        ensure_writable(repo)
        _check_name(repo, self.name)
        removing = self.added == undo
        expected = self.saved if removing else self.remaining
        if _capture(repo, self.name, self.saved.settings) != expected:
            raise GitError(_CHANGED)
        if removing:
            _remove(repo, self.name, self.saved)
            if _capture(repo, self.name, self.saved.settings) != self.remaining:
                raise GitError(_CHANGED)
        else:
            _restore(repo, self.name, self.saved, self.remaining)
        repo.refresh_after_write()


def add_remote(repo: RemoteRepositoryManager, name: str, url: str) -> RemoteChange:
    validate_remote_name(name)
    validate_remote_url(url)
    ensure_writable(repo)
    _check_name(repo, name)
    before = _capture(repo, name)
    if before.settings or before.refs:
        raise GitError("Remote settings or tracking branches already exist for this name.")
    # Apply the server's insteadOf and pushInsteadOf rules without writing yet.
    verbose = repo._git(["-c", f"remote.{name}.url={url}", "remote", "-v"])
    locations = [
        line.partition("\t")[2].rpartition(" (")[0]
        for line in verbose.stdout.decode("utf-8", "replace").splitlines()
        if line.startswith(name + "\t")
    ]
    if len(locations) != 2:
        raise GitError(_URL)
    for location in locations:
        validate_remote_url(location)
    run(repo, ["remote", "add", "--", name, url])
    saved = _capture(repo, name)
    expected = ((f"remote.{name}.fetch", f"+refs/heads/*:refs/remotes/{name}/*"),
                (f"remote.{name}.url", url))
    if saved.settings != expected or saved.refs or saved.rewrites != before.rewrites:
        raise GitError("Remote added. Its settings changed during the operation. Check the server.")
    repo.refresh_after_write()
    return RemoteChange(
        name, True, saved, before, repo.path, getattr(repo.transport, "target", None),
    )


def remove_remote(
    repo: RemoteRepositoryManager, name: str, *, expected: bytes | None = None,
    expected_refs: _Tracking | None = None,
) -> RemoteChange:
    validate_remote_name(name)
    if expected is None:
        expected = repo.remote_signature(name)
    if expected_refs is None:
        expected_refs = repo.remote_tracking(name)
    ensure_writable(repo)
    _check_name(repo, name)
    if not expected or repo.remote_signature(name) != expected:
        raise GitError(_CHANGED)
    saved = _capture(repo, name, expected=expected)
    if saved.tracking != expected_refs or not any(
        key == f"remote.{name}.url" for key, _ in saved.settings
    ):
        raise GitError(_CHANGED)
    _remove(repo, name, saved)
    remaining = _capture(repo, name, saved.settings)
    if (saved.rewrites != remaining.rewrites
            or any(row not in saved.refs for row in remaining.refs)
            or any(row not in saved.settings for row in remaining.settings)
            or any(key.rpartition(".")[0] == "remote." + name for key, _ in remaining.settings)):
        raise GitError("Remote removed. Check other changes on the server before continuing.")
    repo.refresh_after_write()
    return RemoteChange(
        name, False, saved, remaining, repo.path, getattr(repo.transport, "target", None),
    )
