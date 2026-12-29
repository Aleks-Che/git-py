"""Configuration loader/saver (JSON) and settings helpers.

Per ``docs/architecture/DEVELOPMENT_RULES.md`` (section 7), paths, hotkeys, theme
parameters, and panel layout live in JSON/YAML configs and are
persisted on exit / restored on launch. The helpers here intentionally
tolerate missing or malformed files: a fresh install should never fail
because the config is absent.

Stage 9 extensions
------------------
Window geometry and splitter sizes are persisted to the same JSON
file (under the ``window_size`` and ``splitter_sizes`` keys). Two
specialised helpers (:func:`load_window_size`,
:func:`load_splitter_sizes`) do the coercion; :func:`default_config_path`
returns the per-user path Qt recommends for app config.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING, Any

from src.core.exceptions import GitError
from src.core.graph_v2 import BRANCH_PALETTE
from src.core.history_query import HistoryQuery
from src.core.operations import DEFAULT_PUSH_TIMEOUT_SECONDS
from src.core.remote.clone import looks_like_remote_url, validate_remote_path
from src.core.remote.target import SshTarget
from src.utils.ai_config import AISettings

if TYPE_CHECKING:
    import pygit2

# Default window size used when no config exists yet or when the
# saved value is unusable. Matches the historical hard-coded value
# in :class:`src.ui.main_window.MainWindow.__init__` so users who
# upgrade keep the same starting geometry.
DEFAULT_WINDOW_WIDTH = 1280
DEFAULT_WINDOW_HEIGHT = 800
MAX_PUSH_TIMEOUT_SECONDS = 24 * 60 * 60
MAX_REMOTE_TIMEOUT_SECONDS = 24 * 60 * 60
REMOTE_SETTINGS_KEYS = (
    "remote_call_timeout_s", "remote_op_timeout_s",
    "remote_control_master", "remote_auto_reconnect",
)
DEFAULT_COMMIT_HOOK_TIMEOUT_SECONDS = 120
MAX_COMMIT_HOOK_TIMEOUT_SECONDS = 3600
COMMIT_HOOK_SETTINGS_KEYS = ("commit_hooks_trusted_paths", "commit_hook_timeout_seconds")

# ``splitter_sizes`` is a ``{name: [int, ...]}`` mapping; this constant
# lists the splitter names :class:`MainWindow` writes. The two
# splitters the user explicitly asked to persist are
# ``"horizontal"`` (left panel | graph | right panel) and
# ``"right_vertical"`` (commit panel | commit detail).
SPLITTER_KEY_HORIZONTAL = "horizontal"
SPLITTER_KEY_RIGHT_VERTICAL = "right_vertical"
SPLITTER_KEY_GRAPH = "graph"

# Key in the top-level config dict holding per-repo graph column widths.
# Value is ``{repo_path: [branch_lbl_w, graph_w, commit_msg_w]}``.
GRAPH_CONFIGS_KEY = "graph_configs"

# Concurrent MoveFileEx calls targeting the same JSON can fail with WinError 5.
# Serialize only replacement; independent temporary files can still be prepared in parallel.
_CONFIG_REPLACE_LOCK = Lock()

_DEFAULT_CONFIG: dict[str, Any] = {
    "ai": AISettings().to_dict(),
    "theme": "dark",
    "repo_tab_layout": "inline",
    "branch_view_mode": "folders",
    "branch_colors": [],  # Empty selects the current theme's default palette.
    "graph_font_size": 0,  # 0 inherits the default point size.
    "diff_font_size": 0,
    "panel_layout": {},
    "bottom_panel_visible": True,
    "hotkeys": {
        "undo": "Ctrl+Z",
        "redo": "Ctrl+Y",
        "save_file": "Ctrl+S",
        "commit": "Ctrl+Return",
        "command_palette": "Ctrl+K",
        "find_commits": "Ctrl+F",
        "rebase_earlier": "Alt+Up",
        "rebase_later": "Alt+Down",
        "fetch": "Ctrl+Shift+F",
        "pull": "Ctrl+Shift+P",
        "push": "Ctrl+Shift+U",
        "stash_push": "Ctrl+Shift+S",
        "stash_pop": "Ctrl+Shift+O",
    },
    # Merge operations touching more than this many files are routed
    # through :class:`AsyncWorker` so the UI stays responsive.
    # Rebase is always async regardless of size.
    "merge_async_threshold": 50,
    # Auto-fetch every N milliseconds when a repository is open. Set
    # to 0 (or any non-positive value) to disable. Default is 60 s.
    "auto_fetch_interval_ms": 60_000,
    # Whether the auto-fetch timer is enabled. Default off; the UI
    # toggle (Stage 9) will flip this on first launch.
    "auto_fetch_enabled": False,
    # Local filesystem polling, independent of network auto-fetch.
    "worktree_refresh_interval_ms": 1000,
    # Total duration of a push through the SSH CLI transport, in seconds.
    "push_timeout_seconds": DEFAULT_PUSH_TIMEOUT_SECONDS,
    # Git on an SSH server. Short probes and long operations have separate budgets.
    "remote_call_timeout_s": 30,
    "remote_op_timeout_s": 300,
    "remote_control_master": os.name == "posix",
    "remote_auto_reconnect": False,
    # Local, explicit grants for individual working copies. Never portable.
    "commit_hooks_trusted_paths": [],
    "commit_hook_timeout_seconds": DEFAULT_COMMIT_HOOK_TIMEOUT_SECONDS,
    # Persisted window size. Filled in by :class:`MainWindow` on
    # close; restored on next launch. Missing / invalid → use
    # :data:`DEFAULT_WINDOW_WIDTH` / :data:`DEFAULT_WINDOW_HEIGHT`.
    "window_size": [DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT],
    # Persisted ``QSplitter`` sizes. Keys are
    # :data:`SPLITTER_KEY_HORIZONTAL` and
    # :data:`SPLITTER_KEY_RIGHT_VERTICAL`; values are ``[int, ...]``.
    "splitter_sizes": {},
    # Author identity for commits (overridden by Git config when
    # ``use_default_git_credentials`` is ``True``).
    "author_name": "",
    "author_email": "",
    # SSH key paths for remotes that use SSH transport.
    "ssh_private_key": "",
    "ssh_public_key": "",
    # When ``True``, read author name/email from ``git config`` instead of
    # the ``author_name`` / ``author_email`` keys above.
    "use_default_git_credentials": True,
    # Ordered tab descriptors. Only the active one is opened on startup.
    "repo_tabs": [],
    "active_repo_tab": -1,
    # Compatibility projection for versions supporting local paths only.
    "recent_repos": [],
    "active_repo": None,
    # ``command_processor_history_size`` and
    # ``discard_file_max_backup_bytes`` are intentionally ordinary config
    # values so deployments can tune safety/performance without code changes.
    "command_processor_history_size": 100,
    "discard_file_max_backup_bytes": 1024 * 1024,
    "file_editor_max_bytes": 2 * 1024 * 1024,
    "file_history_page_size": 100,
    "file_history_max_bytes": 2 * 1024 * 1024,
    "blame_max_lines": 20000,
    "file_history_window_size": [1100, 700],
    "revision_compare_window_size": [1060, 660],
    "worktree_window_size": [960, 650],
    "submodule_window_size": [980, 600],
    "reflog_window_size": [980, 600],
    "reflog_page_size": 100,
    "interactive_rebase_count": 5,
    "interactive_rebase_window_size": [980, 600],
    "patch_window_size": [1000, 660],
    "last_patch_directory": "",
    # Diff-view mode in the centre pane (``"changes_only"`` or
    # ``"full_document"``). Restored on launch, persisted on close.
    # See :class:`src.ui.widgets.diff_view_widget.DiffViewWidget`.
    "diff_view_mode": "changes_only",
    "diff_split": False,
    "image_diff_mode": "two_up",
    # Initial graph page. Search scans independent HistoryQuery pages and
    # reveals older matches by expanding the graph with their real parents.
    "graph_history_limit": 500,
    "history_search_presets": {},
    "favorite_branches": {},
}

# Valid values of the ``"diff_view_mode"`` config key. Anything else
# (including a missing key) falls back to ``"changes_only"``.
_VALID_DIFF_VIEW_MODES = frozenset({"changes_only", "full_document"})
IMAGE_DIFF_MODES = ("two_up", "swipe", "onion_skin")

# Bounds are checked before passing values to Qt or using them as page sizes.
_MAX_QT_INT = 2**31 - 1
_INT_RANGES = {
    "merge_async_threshold": (0, _MAX_QT_INT),
    "auto_fetch_interval_ms": (-_MAX_QT_INT, _MAX_QT_INT),
    "worktree_refresh_interval_ms": (100, 60_000),
    "command_processor_history_size": (1, _MAX_QT_INT),
    "discard_file_max_backup_bytes": (0, _MAX_QT_INT),
    "file_editor_max_bytes": (1, _MAX_QT_INT),
    "file_history_page_size": (1, 1000),
    "reflog_page_size": (1, 500),
    "interactive_rebase_count": (1, 500),
    "file_history_max_bytes": (1, _MAX_QT_INT),
    "blame_max_lines": (1, _MAX_QT_INT),
    "graph_history_limit": (1, _MAX_QT_INT),
    "push_timeout_seconds": (1, MAX_PUSH_TIMEOUT_SECONDS),
    "remote_call_timeout_s": (1, MAX_REMOTE_TIMEOUT_SECONDS),
    "remote_op_timeout_s": (1, MAX_REMOTE_TIMEOUT_SECONDS),
    "commit_hook_timeout_seconds": (1, MAX_COMMIT_HOOK_TIMEOUT_SECONDS),
}


def default_ssh_key_path() -> Path:
    """Default location for keys generated by the app."""
    return Path.home() / ".ssh" / "git-py-ed25519"


def save_ssh_key_paths(path: Path | str, private_key: str, public_key: str) -> None:
    """Activate a generated key without overwriting other current settings."""
    config = load_config(path)
    config["ssh_private_key"] = private_key
    config["ssh_public_key"] = public_key
    save_config(path, config)


def get_int(config: dict[str, Any], key: str, default: int) -> int:
    """Read an int-valued config key, returning ``default`` on bad / missing values."""
    value = config.get(key)
    if isinstance(value, bool):  # bool is a subclass of int, reject explicitly
        return default
    if isinstance(value, int):
        return value
    return default


def load_push_timeout(config: dict[str, Any]) -> int:
    """Return the SSH push timeout in seconds (1 s–24 h); default to 30 min."""
    timeout = get_int(config, "push_timeout_seconds", DEFAULT_PUSH_TIMEOUT_SECONDS)
    if not 1 <= timeout <= MAX_PUSH_TIMEOUT_SECONDS:
        return DEFAULT_PUSH_TIMEOUT_SECONDS
    return timeout


def load_config(path: Path | str) -> dict[str, Any]:
    """Read the config from ``path``; return defaults on any failure.

    A missing file, a file containing invalid JSON, *or* a file holding
    a JSON value that is not a mapping (e.g. a list, number, scalar,
    ``null``) is treated as "no config" and the function returns a fresh
    copy of :data:`_DEFAULT_CONFIG`. The returned dict is always a
    *copy* so the caller can mutate it freely without affecting other
    callers.
    """
    defaults = deepcopy(_DEFAULT_CONFIG)
    p = Path(path)
    if not p.is_file():
        return defaults
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return normalize_config(data)
    except (OSError, ValueError, RecursionError):
        return defaults
    return defaults


def normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    """Validate known fields, retaining unknown keys for forward compatibility."""
    defaults = deepcopy(_DEFAULT_CONFIG)
    settings = deepcopy(data)
    _normalize_repository_settings(settings)
    config = {**defaults, **settings}
    for key, default in defaults.items():
        value = config[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                config[key] = default
        elif isinstance(default, str):
            if not isinstance(value, str) or "\0" in value:
                config[key] = default
        elif isinstance(default, dict):
            config[key] = {**default, **value} if isinstance(value, dict) else default
    for key, (minimum, maximum) in _INT_RANGES.items():
        value = config[key]
        if type(value) is not int or not minimum <= value <= maximum:
            config[key] = defaults[key]
    if config["auto_fetch_interval_ms"] <= 0:
        config["auto_fetch_enabled"] = False
        config["auto_fetch_interval_ms"] = 0
    config["window_size"] = list(load_window_size(config))
    config["file_history_window_size"] = list(
        _coerce_window_size(config.get("file_history_window_size")) or (1100, 700),
    )
    config["revision_compare_window_size"] = list(
        _coerce_window_size(config.get("revision_compare_window_size")) or (1060, 660),
    )
    config["worktree_window_size"] = list(
        _coerce_window_size(config.get("worktree_window_size")) or (960, 650),
    )
    config["submodule_window_size"] = list(
        _coerce_window_size(config.get("submodule_window_size")) or (980, 600),
    )
    config["reflog_window_size"] = list(
        _coerce_window_size(config.get("reflog_window_size")) or (980, 600),
    )
    config["interactive_rebase_window_size"] = list(
        _coerce_window_size(config.get("interactive_rebase_window_size")) or (980, 600),
    )
    config["patch_window_size"] = list(
        _coerce_window_size(config.get("patch_window_size")) or (1000, 660),
    )
    if not isinstance(config.get("last_patch_directory"), str):
        config["last_patch_directory"] = ""
    config["splitter_sizes"] = load_splitter_sizes(config)
    config["commit_hooks_trusted_paths"] = [
        str(path) for path in _trusted_hook_paths(config["commit_hooks_trusted_paths"])
    ]
    if config["theme"] not in ("dark", "light"):
        config["theme"] = defaults["theme"]
    if config["repo_tab_layout"] not in ("inline", "stacked"):
        config["repo_tab_layout"] = defaults["repo_tab_layout"]
    if config["branch_view_mode"] not in ("folders", "flat"):
        config["branch_view_mode"] = defaults["branch_view_mode"]
    colors = config["branch_colors"]
    if (not isinstance(colors, list) or len(colors) not in (0, len(BRANCH_PALETTE))
            or any(not isinstance(c, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}", c)
                   for c in colors)):
        config["branch_colors"] = []
    for key in ("graph_font_size", "diff_font_size"):
        size = config[key]
        if type(size) is not int or not (size == 0 or 8 <= size <= 24):
            config[key] = defaults[key]
    config["diff_view_mode"] = load_diff_view_mode(config)
    if config["image_diff_mode"] not in IMAGE_DIFF_MODES:
        config["image_diff_mode"] = defaults["image_diff_mode"]
    presets = {}
    for name, value in config["history_search_presets"].items():
        if not _is_path_string(name):
            continue
        try:
            query = HistoryQuery.from_dict(value)
        except GitError:
            continue
        if query.text or query.has_filters:
            presets[name] = query.to_dict()
    config["history_search_presets"] = presets
    # Validate known nested fields without discarding extension keys.
    config["ai"].update(AISettings.from_config(data).to_dict())
    config["hotkeys"].update(_known_hotkeys(config["hotkeys"], strict=False))
    if not isinstance(config.get(GRAPH_CONFIGS_KEY, {}), dict):
        config[GRAPH_CONFIGS_KEY] = {}
    return config


def _is_path_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _is_repository_path(value: Any) -> bool:
    # A pasted clone URL can carry credentials, including in an old local list.
    return (
        _is_path_string(value) and value.isprintable()
        and "://" not in value
        and not looks_like_remote_url(value.lstrip().replace("\\", "/"))
    )


def load_repo_tabs(config: Mapping[str, Any]) -> tuple[list[tuple[str, SshTarget | None]], int]:
    """Validate metadata without probing repositories, SSH or the local filesystem."""
    records = config.get("repo_tabs")
    if not isinstance(records, list) or not records:
        recent = config.get("recent_repos")
        if not isinstance(recent, list):
            return [], -1
        paths = list(dict.fromkeys(p for p in recent if _is_repository_path(p)))
        active = config.get("active_repo")
        index = len(paths) - 1
        if _is_repository_path(active):
            index = next((i for i, p in enumerate(paths) if Path(p) == Path(active)), index)
        return [(p, None) for p in paths], index

    selected = config.get("active_repo_tab")
    entries: list[tuple[str, SshTarget | None]] = []
    positions: dict[tuple[Path | str, SshTarget | None], int] = {}
    active_index = last_local = -1
    for i, record in enumerate(records):
        if not isinstance(record, dict) or not _is_repository_path(record.get("path")):
            continue
        path = record["path"]
        if record.get("kind") == "local":
            target = None
        elif record.get("kind") == "remote":
            try:
                validate_remote_path(path)
                target = SshTarget(
                    record.get("host"), record.get("user", ""), record.get("port", 22),
                    from_config=record.get("from_config", False),
                )
            except GitError:
                continue
        else:
            continue
        # Local case/slash rules must never apply to a path on the server.
        key = (path if target else Path(path), target)
        index = positions.setdefault(key, len(entries))
        if index == len(entries):
            entries.append((path, target))
            if target is None:
                last_local = index
        if type(selected) is int and i == selected:
            active_index = index
    # Never pick an arbitrary server when the saved selection was corrupt.
    if active_index < 0 and not (type(selected) is int and selected == -1):
        active_index = last_local
    return entries, active_index


def save_repo_tabs(
    config: dict[str, Any], entries: list[tuple[str, SshTarget | None]], active_index: int,
) -> None:
    """Write an allowlist of connection metadata, excluding keys and clone URLs."""
    records = []
    local_paths = []
    active_path = None
    selected = -1
    for i, (path, target) in enumerate(entries):
        if not _is_repository_path(path):
            continue
        if i == active_index:
            selected = len(records)
        if target is None:
            records.append({"kind": "local", "path": path})
            local_paths.append(path)
            if i == active_index:
                active_path = path
        else:
            records.append({
                "kind": "remote", "path": path, "host": target.host, "port": target.port,
                "user": target.user, "from_config": target.from_config,
            })
    config.update(
        repo_tabs=records, active_repo_tab=selected,
        recent_repos=local_paths, active_repo=active_path,
    )


def _normalize_repository_settings(config: dict[str, Any]) -> None:
    """Keep unknown app settings, but never round-trip arbitrary tab fields."""
    records = config.get("repo_tabs")
    if isinstance(records, list) and records:
        save_repo_tabs(config, *load_repo_tabs(config))
        return
    if "repo_tabs" in config:
        config["repo_tabs"] = []
    if "active_repo_tab" in config:
        config["active_repo_tab"] = -1
    if "recent_repos" in config:
        recent = config["recent_repos"]
        config["recent_repos"] = (
            list(dict.fromkeys(p for p in recent if _is_repository_path(p)))
            if isinstance(recent, list) else []
        )
    if "active_repo" in config and not _is_repository_path(config["active_repo"]):
        config["active_repo"] = None


def _trusted_hook_paths(value: Any) -> list[Path]:
    # Never resolve persisted paths. A moved symlink must not silently transfer
    # a grant to its new target, or cause network access when loading config.
    if not isinstance(value, list):
        return []
    paths = {}
    for raw in value:
        if _is_path_string(raw) and raw.isprintable():
            path = Path(raw)
            if path.is_absolute() and ".." not in path.parts:
                paths[path] = None
    return list(paths)


def commit_hook_worktree(repo_path: str | None) -> Path | None:
    """Canonical active working directory for a local commit-hook decision."""
    if not _is_path_string(repo_path) or not repo_path.isprintable():
        return None
    try:
        path = Path(repo_path)
        if not path.is_absolute():
            return None
        root = path.resolve(strict=True)
        return root if root.is_dir() and str(root).isprintable() else None
    except (OSError, RuntimeError, ValueError):
        return None


def commit_hooks_enabled(config: dict[str, Any], repo_path: str | None) -> bool:
    """Only an exact, explicitly trusted worktree may run commit and amend hooks."""
    root = commit_hook_worktree(repo_path)
    trusted = _trusted_hook_paths(config.get("commit_hooks_trusted_paths"))
    return root is not None and root in trusted


def set_commit_hooks_enabled(
    config: dict[str, Any], repo_path: str | None, enabled: bool,
) -> None:
    """Grant or revoke one local path without changing trust for other worktrees."""
    root = commit_hook_worktree(repo_path)
    if root is None or type(enabled) is not bool:
        return
    paths = _trusted_hook_paths(config.get("commit_hooks_trusted_paths"))
    if enabled and root not in paths:
        paths.append(root)
    elif not enabled and root in paths:
        paths.remove(root)
    config["commit_hooks_trusted_paths"] = [str(path) for path in paths]


def _repo_path_key(path: Any) -> str | None:
    """Canonical preference key; ignore malformed persisted path aliases."""
    if not _is_path_string(path):
        return None
    try:
        return os.path.normcase(str(Path(path).resolve())).replace("\\", "/")
    except (OSError, ValueError):
        return None


def load_favorite_branches(config: Mapping[str, Any], repo_path: str) -> set[str]:
    """Local branch names for one working directory, outside Git metadata."""
    entries = config.get("favorite_branches")
    key = _repo_path_key(repo_path)
    if not isinstance(entries, dict) or key is None:
        return set()
    names = entries.get(key)
    return {name for name in names if _is_path_string(name)} if isinstance(names, list) else set()


def save_favorite_branches(config: dict[str, Any], repo_path: str, names: set[str]) -> None:
    """Replace only this working directory's favorites in the current settings."""
    key = _repo_path_key(repo_path)
    if key is None:
        return
    entries = config.setdefault("favorite_branches", {})
    if not isinstance(entries, dict):
        config["favorite_branches"] = entries = {}
    if names:
        entries[key] = sorted(names)
    else:
        entries.pop(key, None)


def save_config(path: Path | str, data: dict[str, Any]) -> None:
    """Write ``data`` as pretty-printed JSON to ``path`` atomically.

    Parent directories are created on demand. The payload is first
    written to a unique sibling ``.tmp`` file and then renamed over the
    destination via :func:`os.replace`; on POSIX (and on Python 3.3+ on
    Windows) the rename is atomic at the filesystem level, so a crash
    or power loss never leaves a half-written config behind. On any
    failure the temp file is removed.
    """
    data = dict(data)
    _normalize_repository_settings(data)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=p.parent,
            prefix=p.name + ".", suffix=".tmp", delete=False,
        ) as f:
            tmp = Path(f.name)
            json.dump(data, f, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                # fsync isn't supported on some filesystems (e.g. some FUSE
                # mounts); the rename is still atomic, so swallow.
                pass
        with _CONFIG_REPLACE_LOCK:
            os.replace(tmp, p)
    except Exception:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


def default_config_path() -> Path:
    """Return the per-user config path the app uses in production.

    Uses Qt's :class:`QStandardPaths.AppConfigLocation`, which on
    common platforms resolves to:

    * **Windows:** ``%APPDATA%\\git-py\\config.json``
    * **macOS:**   ``~/Library/Preferences/git-py/config.json``
    * **Linux:**   ``~/.config/git-py/config.json``

    The directory is created lazily by :func:`save_config`; this
    function only computes the path. Tests should pass a ``tmp_path``
    explicitly to :class:`MainWindow` to avoid touching the real
    user config.
    """
    from PySide6.QtCore import QStandardPaths

    base = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppConfigLocation,
    )
    return Path(base) / "git-py" / "config.json"


def _coerce_window_size(value: Any) -> tuple[int, int] | None:
    """Coerce ``value`` to ``(width, height)`` or ``None`` on any failure.

    Both components must be positive integers. A boolean is rejected
    explicitly (``bool`` is a subclass of ``int`` in Python and would
    otherwise slip through the ``int`` check).
    """
    if not isinstance(value, list | tuple) or len(value) != 2:
        return None
    raw_w, raw_h = value
    if isinstance(raw_w, bool) or isinstance(raw_h, bool):
        return None
    if not isinstance(raw_w, int) or not isinstance(raw_h, int):
        return None
    if not 0 < raw_w <= _MAX_QT_INT or not 0 < raw_h <= _MAX_QT_INT:
        return None
    return raw_w, raw_h


def load_window_size(config: dict[str, Any]) -> tuple[int, int]:
    """Return ``(width, height)`` from ``config``; defaults if missing / invalid."""
    size = _coerce_window_size(config.get("window_size"))
    if size is None:
        return (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)
    return size


def _coerce_splitter_sizes(value: Any) -> dict[str, list[int]]:
    """Coerce ``value`` to a ``{name: [int, ...]}`` mapping; ``{}`` on failure.

    Each entry's values must be non-negative integers. A boolean in
    the list is rejected (same rationale as :func:`_coerce_window_size`).
    """
    if not isinstance(value, dict):
        return {}
    result: dict[str, list[int]] = {}
    for key, sizes in value.items():
        if not isinstance(key, str) or not isinstance(sizes, list | tuple):
            continue
        coerced: list[int] = []
        for s in sizes:
            if isinstance(s, bool) or not isinstance(s, int):
                coerced = []
                break
            if not 0 <= s <= _MAX_QT_INT:
                coerced = []
                break
            coerced.append(s)
        if not coerced:
            continue
        result[key] = coerced
    return result


def load_splitter_sizes(config: dict[str, Any]) -> dict[str, list[int]]:
    """Return the persisted splitter sizes from ``config``; ``{}`` on failure."""
    return _coerce_splitter_sizes(config.get("splitter_sizes"))


HOTKEY_LABELS = {
    "undo": "Undo", "redo": "Redo", "save_file": "Save file", "commit": "Commit",
    "command_palette": "Command palette", "find_commits": "Find commits",
    "rebase_earlier": "Move earlier in rebase", "rebase_later": "Move later in rebase",
    "fetch": "Fetch", "pull": "Pull", "push": "Push",
    "stash_push": "Stash changes", "stash_pop": "Pop stash",
}


@lru_cache(maxsize=256)
def _shortcut(text: str) -> tuple[str, tuple[int, ...]]:
    """Canonical Qt PortableText and the exact strokes used for prefix checks."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeySequence

    if not text or len(text) > 256 or not text.isprintable():
        raise ValueError("Enter a valid shortcut.")
    fmt = QKeySequence.SequenceFormat.PortableText
    sequence = QKeySequence.fromString(text.strip(), fmt)
    canonical = sequence.toString(fmt)
    # Qt silently drops a fifth stroke and folds repeated modifiers. Count
    # separators on both sides so that literal comma and plus keys still work.
    if (not canonical or canonical.count(",") != text.count(",")
            or canonical.count("+") != text.count("+")):
        raise ValueError("Enter one to four valid shortcut strokes.")
    strokes = []
    for pos in range(sequence.count()):
        stroke = sequence[pos]
        key = stroke.key()
        if key in (Qt.Key.Key_unknown, Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt,
                   Qt.Key.Key_Meta, Qt.Key.Key_AltGr, Qt.Key.Key_Super_L, Qt.Key.Key_Super_R,
                   Qt.Key.Key_Hyper_L, Qt.Key.Key_Hyper_R):
            raise ValueError("A shortcut needs a key other than a modifier.")
        modifiers = Qt.KeyboardModifier
        if not pos and key.value <= 0x10FFFF and not stroke.keyboardModifiers() & (
            modifiers.ControlModifier | modifiers.AltModifier | modifiers.MetaModifier
        ):
            raise ValueError("Use Ctrl, Alt or Meta with a printable key.")
        strokes.append(stroke.toCombined())
    return canonical, tuple(strokes)


def _fixed_shortcuts() -> dict[str, tuple[int, ...]]:
    from PySide6.QtGui import QGuiApplication, QKeySequence

    # StandardKey queries require a GUI application. Config loading before
    # startup must still reject conflicts with the portable Open/Quit keys.
    reserved = {"Open": _shortcut("Ctrl+O")[1], "Quit": _shortcut("Ctrl+Q")[1]}
    if isinstance(QGuiApplication.instance(), QGuiApplication):
        for key in (QKeySequence.StandardKey.Open, QKeySequence.StandardKey.Quit):
            sequence = QKeySequence(key)
            if not sequence.isEmpty():
                reserved[f"system {key.name}"] = tuple(
                    sequence[i].toCombined() for i in range(sequence.count())
                )
    return reserved


def _known_hotkeys(mapping: Mapping[str, str], *, strict: bool) -> dict[str, str]:
    """Normalize known bindings. Local files recover, editor/import fail explicitly."""
    defaults = _DEFAULT_CONFIG["hotkeys"]
    if not isinstance(mapping, Mapping) or strict and not mapping.keys() <= defaults.keys():
        raise ValueError("Expected a mapping of known shortcut actions.")
    parsed = {}
    for action, default in defaults.items():
        text = mapping.get(action, default)
        try:
            if not isinstance(text, str):
                raise ValueError("Expected a shortcut string.")
            parsed[action] = _shortcut(text)
        except ValueError as exc:
            if strict:
                raise ValueError(f"Invalid shortcut for {HOTKEY_LABELS[action]}. {exc}") from None
            parsed[action] = _shortcut(default)

    # Restoring a broken pair can reveal a third conflict with a default.
    # Every pass recovers at least one shortcut or exits.
    while True:
        seen = _fixed_shortcuts()
        conflicts = set()
        for action, (_, strokes) in parsed.items():
            for other, previous in seen.items():
                n = min(len(previous), len(strokes))
                if strokes[:n] == previous[:n]:
                    if strict:
                        title = HOTKEY_LABELS.get(other, other)
                        raise ValueError(
                            f"Shortcut conflict between {HOTKEY_LABELS[action]} and {title}."
                        )
                    conflicts.update((action, other))
            seen[action] = strokes
        reset = {key for key in parsed if key in conflicts and parsed[key][0] != defaults[key]}
        if not reset:
            return {key: pair[0] for key, pair in parsed.items()}
        for action in reset:
            parsed[action] = _shortcut(defaults[action])


def load_hotkey(
    config: dict[str, Any], action_key: str, default: str,
) -> str:
    """Return the hotkey for *action_key* from *config*; fall back to *default*.

    Reads from the ``"hotkeys"`` sub-dict.  Returns *default* when the
    key is missing, not a string, or the config has no ``"hotkeys"``
    mapping at all.
    """
    hotkeys = config.get("hotkeys")
    if not isinstance(hotkeys, dict):
        return default
    value = hotkeys.get(action_key)
    if not isinstance(value, str):
        return default
    try:
        return _shortcut(value)[0]
    except ValueError:
        return default


def load_diff_view_mode(config: dict[str, Any]) -> str:
    """Return the persisted diff-view mode; ``"changes_only"`` on bad / missing."""
    value = config.get("diff_view_mode")
    if isinstance(value, str) and value in _VALID_DIFF_VIEW_MODES:
        return value
    return "changes_only"


def load_ssh_graph_dividers(config: Mapping[str, Any], key: str) -> list[int] | None:
    """Look up a session by its exact SSH key, never via local path normalization."""
    layouts = config.get("ssh_graph_dividers")
    values = layouts.get(key) if isinstance(layouts, dict) else None
    if (isinstance(values, list) and len(values) == 2
            and all(type(value) is int and 0 < value <= _MAX_QT_INT for value in values)
            and values[0] >= 80 and values[0] + 60 <= values[1]):
        return values.copy()
    return None


def load_graph_column_widths(
    config: dict[str, Any], repo_path: str | None,
) -> list[int] | None:
    """Return ``[branch_lbl_w, graph_w, commit_msg_w]`` for *repo_path*.

    Returns ``None`` when no per-repo entry exists — callers should
    fall back to the graph panel's built-in defaults.
    """
    if not _is_path_string(repo_path):
        return None
    graph_configs = config.get(GRAPH_CONFIGS_KEY)
    if not isinstance(graph_configs, dict):
        return None
    widths = graph_configs.get(repo_path)
    if widths is None:
        repo_key = _repo_path_key(repo_path)
        if repo_key is None:
            return None
        widths = next(
            (value for key, value in graph_configs.items()
             if _repo_path_key(key) == repo_key),
            None,
        )
    if not isinstance(widths, list) or len(widths) != 3:
        return None
    result: list[int] = []
    for w in widths:
        if type(w) is not int or not 0 < w <= _MAX_QT_INT:
            return None
        result.append(w)
    return result


def save_graph_column_widths(
    config: dict[str, Any], repo_path: str, widths: list[int],
) -> None:
    """Write per-repo graph column widths into *config* (mutates in-place)."""
    graph_configs: dict[str, Any] = config.setdefault(GRAPH_CONFIGS_KEY, {})
    if not isinstance(graph_configs, dict):
        graph_configs = {}
        config[GRAPH_CONFIGS_KEY] = graph_configs
    repo_key = _repo_path_key(repo_path)
    if repo_key is None:
        return
    for key in list(graph_configs):
        if _repo_path_key(key) == repo_key:
            del graph_configs[key]
    graph_configs[repo_key] = list(widths)


def load_author_signature(
    config: dict[str, Any] | None = None,
) -> pygit2.Signature:
    """Return a :class:`pygit2.Signature` from app config.

    When ``config`` is ``None`` or the ``use_default_git_credentials``
    flag is ``True``, the signature is read from ``git config``
    (``user.name`` / ``user.email``).  Otherwise the ``author_name``
    and ``author_email`` keys are used.  Falls back to ``("git-py",
    "git-py@localhost")`` when neither source provides a value.
    """
    import time

    import pygit2

    if config is None:
        config = {}
    config = normalize_config(config)

    use_default = config.get("use_default_git_credentials", True)
    if use_default:
        try:
            name = _git_config_get("user.name")
            email = _git_config_get("user.email")
            if name and email:
                return pygit2.Signature(name, email, int(time.time()), 0)
        except Exception:
            pass
        return pygit2.Signature("git-py", "git-py@localhost", int(time.time()), 0)

    name = (config.get("author_name") or "").strip()
    email = (config.get("author_email") or "").strip()
    if not name or not email:
        return pygit2.Signature("git-py", "git-py@localhost", int(time.time()), 0)
    return pygit2.Signature(name, email, int(time.time()), 0)


def _git_config_get(key: str) -> str:
    """Read a single ``git config --global`` key, returning ``""`` on failure."""
    import subprocess

    try:
        completed = subprocess.run(
            ["git", "config", "--global", key],
            capture_output=True,
            text=True,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError:
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


__all__ = [
    "COMMIT_HOOK_SETTINGS_KEYS",
    "DEFAULT_COMMIT_HOOK_TIMEOUT_SECONDS",
    "DEFAULT_PUSH_TIMEOUT_SECONDS",
    "DEFAULT_WINDOW_HEIGHT",
    "DEFAULT_WINDOW_WIDTH",
    "GRAPH_CONFIGS_KEY",
    "MAX_COMMIT_HOOK_TIMEOUT_SECONDS",
    "MAX_PUSH_TIMEOUT_SECONDS",
    "MAX_REMOTE_TIMEOUT_SECONDS",
    "REMOTE_SETTINGS_KEYS",
    "SPLITTER_KEY_GRAPH",
    "SPLITTER_KEY_HORIZONTAL",
    "SPLITTER_KEY_RIGHT_VERTICAL",
    "commit_hook_worktree",
    "commit_hooks_enabled",
    "default_config_path",
    "default_ssh_key_path",
    "get_int",
    "load_author_signature",
    "load_config",
    "load_diff_view_mode",
    "load_favorite_branches",
    "load_graph_column_widths",
    "load_hotkey",
    "load_push_timeout",
    "load_repo_tabs",
    "load_splitter_sizes",
    "load_ssh_graph_dividers",
    "normalize_config",
    "save_config",
    "save_favorite_branches",
    "save_graph_column_widths",
    "save_repo_tabs",
    "save_ssh_key_paths",
    "set_commit_hooks_enabled",
]
