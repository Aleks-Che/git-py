"""Configuration loader/saver (JSON) and settings helpers.

Per ``docs/DEVELOPMENT_RULES.md`` (section 7), paths, hotkeys, theme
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
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING, Any

from src.core.operations import DEFAULT_PUSH_TIMEOUT_SECONDS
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
    "panel_layout": {},
    "hotkeys": {
        "undo": "Ctrl+Z",
        "redo": "Ctrl+Y",
        "save_file": "Ctrl+S",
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
    # Recent repositories shown in the tab bar (list of absolute paths).
    "recent_repos": [],
    # The active repository path (str or null).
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
    # Diff-view mode in the centre pane (``"changes_only"`` or
    # ``"full_document"``). Restored on launch, persisted on close.
    # See :class:`src.ui.widgets.diff_view_widget.DiffViewWidget`.
    "diff_view_mode": "changes_only",
    # Maximum number of commits the graph view shows at once.  The
    # full DAG is always walked for the search bar (lazily), but the
    # rendered graph is capped to keep the layout cheap on big repos.
    # R3.1 (P2): UI used to load every commit and freeze on >5k repos.
    "graph_history_limit": 500,
}

# Valid values of the ``"diff_view_mode"`` config key. Anything else
# (including a missing key) falls back to ``"changes_only"``.
_VALID_DIFF_VIEW_MODES = frozenset({"changes_only", "full_document"})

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
    "file_history_max_bytes": (1, _MAX_QT_INT),
    "blame_max_lines": (1, _MAX_QT_INT),
    "graph_history_limit": (1, _MAX_QT_INT),
    "push_timeout_seconds": (1, MAX_PUSH_TIMEOUT_SECONDS),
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
    except (OSError, ValueError):
        return defaults
    if not isinstance(data, dict):
        # Top-level JSON must be an object to merge with defaults; lists,
        # numbers, booleans, and ``null`` cannot be updated.
        return defaults
    return normalize_config(data)


def normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    """Validate known fields, retaining unknown keys for forward compatibility."""
    defaults = deepcopy(_DEFAULT_CONFIG)
    config = {**defaults, **deepcopy(data)}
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
    config["splitter_sizes"] = load_splitter_sizes(config)
    config["diff_view_mode"] = load_diff_view_mode(config)
    recent = config.get("recent_repos")
    config["recent_repos"] = (
        list(dict.fromkeys(p for p in recent if _is_path_string(p)))
        if isinstance(recent, list) else []
    )
    if not _is_path_string(config.get("active_repo")):
        config["active_repo"] = None
    # Validate known nested fields without discarding extension keys.
    config["ai"].update(AISettings.from_config(data).to_dict())
    for action, default in defaults["hotkeys"].items():
        config["hotkeys"][action] = load_hotkey(config, action, default)
    if not isinstance(config.get(GRAPH_CONFIGS_KEY, {}), dict):
        config[GRAPH_CONFIGS_KEY] = {}
    return config


def _is_path_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _repo_path_key(path: Any) -> str | None:
    """Canonical preference key; ignore malformed persisted path aliases."""
    if not _is_path_string(path):
        return None
    try:
        return os.path.normcase(str(Path(path).resolve())).replace("\\", "/")
    except (OSError, ValueError):
        return None


def save_config(path: Path | str, data: dict[str, Any]) -> None:
    """Write ``data`` as pretty-printed JSON to ``path`` atomically.

    Parent directories are created on demand. The payload is first
    written to a unique sibling ``.tmp`` file and then renamed over the
    destination via :func:`os.replace`; on POSIX (and on Python 3.3+ on
    Windows) the rename is atomic at the filesystem level, so a crash
    or power loss never leaves a half-written config behind. On any
    failure the temp file is removed.
    """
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
    if not isinstance(value, str) or not value.strip():
        return default
    return value.strip()


def load_diff_view_mode(config: dict[str, Any]) -> str:
    """Return the persisted diff-view mode; ``"changes_only"`` on bad / missing."""
    value = config.get("diff_view_mode")
    if isinstance(value, str) and value in _VALID_DIFF_VIEW_MODES:
        return value
    return "changes_only"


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
        )
    except OSError:
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


__all__ = [
    "DEFAULT_PUSH_TIMEOUT_SECONDS",
    "DEFAULT_WINDOW_HEIGHT",
    "DEFAULT_WINDOW_WIDTH",
    "GRAPH_CONFIGS_KEY",
    "MAX_PUSH_TIMEOUT_SECONDS",
    "SPLITTER_KEY_GRAPH",
    "SPLITTER_KEY_HORIZONTAL",
    "SPLITTER_KEY_RIGHT_VERTICAL",
    "default_config_path",
    "default_ssh_key_path",
    "get_int",
    "load_author_signature",
    "load_config",
    "load_diff_view_mode",
    "load_graph_column_widths",
    "load_hotkey",
    "load_push_timeout",
    "load_splitter_sizes",
    "normalize_config",
    "save_config",
    "save_graph_column_widths",
    "save_ssh_key_paths",
]
