"""The non-blocking status reader must preserve Git/index semantics."""
import os
import subprocess
from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import GitError, GitNotInstalledError
from src.core.line_stats import PanelLineStats, read_panel_line_stats
from src.core.repository import RepositoryManager
from src.core.status import _parse_status, read_status_git


@pytest.mark.parametrize("xy, expected", [
    ("??", pygit2.GIT_STATUS_WT_NEW),
    (" M", pygit2.GIT_STATUS_WT_MODIFIED),
    (" D", pygit2.GIT_STATUS_WT_DELETED),
    (" T", pygit2.GIT_STATUS_WT_TYPECHANGE),
    ("A ", pygit2.GIT_STATUS_INDEX_NEW),
    ("D ", pygit2.GIT_STATUS_INDEX_DELETED),
    ("T ", pygit2.GIT_STATUS_INDEX_TYPECHANGE),
    ("MM", pygit2.GIT_STATUS_INDEX_MODIFIED | pygit2.GIT_STATUS_WT_MODIFIED),
    *[(xy, pygit2.GIT_STATUS_CONFLICTED) for xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU")],
])
def test_status_codes_preserve_staging_and_conflicts(xy, expected):
    assert _parse_status(f"{xy} file\0".encode()) == {"file": expected}


def test_staged_deletion_and_recreated_path_keep_both_sides():
    flags = pygit2.GIT_STATUS_INDEX_DELETED | pygit2.GIT_STATUS_WT_NEW
    assert _parse_status(b"D  note.txt\0?? note.txt\0") == {"note.txt": flags}


def test_paths_are_not_split_on_whitespace_quotes_or_arrows():
    names = [" space.txt", "строка\nс табом\t.txt", 'quote".txt', "a -> b.txt"]
    data = b"".join(f"?? {name}\0".encode() for name in names)
    assert _parse_status(data) == dict.fromkeys(names, pygit2.GIT_STATUS_WT_NEW)


@pytest.mark.parametrize("repo_fixture", ["tmp_git_repo", "repo256"])
def test_line_stats_for_unborn_partial_and_binary_files(request, repo_fixture):
    root = request.getfixturevalue(repo_fixture)
    manager = RepositoryManager(str(root))
    try:
        git_dir = manager.storage.path
        name = "new [1] файл.txt"
        target = root / name
        target.write_bytes(b"old\n" * 343)
        subprocess.run(["git", "-C", str(root), "add", "--", name], check=True)
        index_file = Path(git_dir) / "index"
        before = index_file.read_bytes()
        target.write_bytes(b"new\n" * 5041)
        (root / "plain.txt").write_bytes(b"line without LF")
        (root / "empty").touch()
        (root / "image").write_bytes(b"binary\0\n")
        (root / "asset.dat").write_bytes(b"opaque\ndata")
        (root / "forced.txt").write_bytes(b"one\0line")
        (Path(git_dir) / "info" / "attributes").write_bytes(b"*.dat -diff\nforced.txt diff\n")
        (Path(git_dir) / "info" / "exclude").write_bytes(b"ignored.txt\n")
        (root / "ignored.txt").write_bytes(b"ignored\n")
        assert read_panel_line_stats(
            git_dir, str(root), manager.get_raw_status(),
        ) == PanelLineStats(
            unstaged=(5043, 343), staged=(343, 0),
            unstaged_by_path={
                name: (5041, 343), "plain.txt": (1, 0), "empty": (0, 0),
                "image": None, "asset.dat": None, "forced.txt": (1, 0),
            },
            staged_by_path={name: (343, 0)},
        )
        assert index_file.read_bytes() == before
    finally:
        manager.close()


def test_line_stats_cannot_rewrite_an_entry_restored_by_undo(committed_repo):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    repo.config["diff.autoRefreshIndex"] = True
    data = b"staged content\n"
    (root / "hello.txt").write_bytes(data)
    # Restoring a blob by OID, like Undo of Stop Tracking, leaves stat fields
    # empty. Git diff may otherwise take index.lock to update those fields.
    repo.index.add(pygit2.IndexEntry("hello.txt", repo.create_blob(data), pygit2.GIT_FILEMODE_BLOB))
    repo.index.write()
    (root / "other.txt").write_bytes(b"unstaged file\n")
    index = Path(repo.path) / "index"
    before = index.read_bytes()
    stats = read_panel_line_stats(repo.path, repo.workdir, committed_repo.get_raw_status())
    assert stats.staged_by_path == {"hello.txt": (1, 1)}
    assert stats.unstaged_by_path == {"other.txt": (1, 0)}
    assert index.read_bytes() == before


def test_line_stats_for_staged_rename_and_intent_to_add(committed_repo):
    root = Path(committed_repo.path)
    subprocess.run(["git", "-C", str(root), "mv", "hello.txt", "moved.txt"], check=True)
    new = "pending.txt"
    (root / new).write_bytes(b"first\nsecond")
    subprocess.run(["git", "-C", str(root), "add", "-N", new], check=True)
    stats = read_panel_line_stats(committed_repo.storage.path, str(root),
                                  committed_repo.get_raw_status())
    assert stats == PanelLineStats(
        unstaged=(2, 0), staged=(0, 0),
        unstaged_by_path={new: (2, 0)},
        staged_by_path={"hello.txt": (0, 0), "moved.txt": (0, 0)},
    )


def test_line_stats_keep_changed_rename_and_binary_rows_separate(committed_repo, make_commit):
    root = Path(committed_repo.path)
    original = "stable\n" * 10
    make_commit("base", {"old.txt": original + "old\n"}, parents=[committed_repo.repo.head.target])
    (root / "old.txt").rename(root / "new.txt")
    (root / "new.txt").write_text(original + "new\nmore\n")
    (root / "binary").write_bytes(b"\0index")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    (root / "binary").write_bytes(b"\0working copy")
    stats = read_panel_line_stats(
        committed_repo.storage.path, str(root), committed_repo.get_raw_status(),
    )
    assert stats.staged_by_path == {"old.txt": (0, 1), "new.txt": (2, 0), "binary": None}
    assert stats.staged == (2, 1)
    assert stats.unstaged_by_path == {"binary": None}
    assert stats.unstaged == (0, 0)


def test_line_stats_change_when_files_trade_lines_with_equal_totals(committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    a, b = root / "a.txt", root / "b.txt"
    a.write_bytes(b"one\n")
    b.write_bytes(b"two\nthree\n")
    status = committed_repo.get_raw_status()
    calls = []

    def record(git_dir, workdir, *args, **kwargs):
        calls.append(args[0])
        return read_status_git(git_dir, workdir, *args, **kwargs)

    monkeypatch.setattr("src.core.line_stats.read_status_git", record)
    first = read_panel_line_stats(committed_repo.storage.path, str(root), status)
    a.write_bytes(b"one\ntwo\n")
    b.write_bytes(b"three\n")
    second = read_panel_line_stats(committed_repo.storage.path, str(root), status)
    assert first.unstaged == second.unstaged == (3, 0)
    assert first != second  # The view model must publish new per-file counts.
    assert second.unstaged_by_path == {"a.txt": (2, 0), "b.txt": (1, 0)}
    assert calls == ["diff", "check-attr"] * 2


@pytest.mark.parametrize("data", [b"?? missing terminator", b"??\0", b"ZZ bad\0", b"??!bad\0"])
def test_invalid_output_is_not_presented_as_a_clean_checkout(data):
    with pytest.raises(GitError):
        _parse_status(data)


@pytest.mark.parametrize("state", ["clean", "partial", "rename", "conflict", "untracked"])
def test_reader_matches_pygit2_and_never_rewrites_index(committed_repo, state):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    index = repo.index
    if state == "partial":
        (root / "hello.txt").write_bytes(b"staged\n")
        index.add("hello.txt")
        index.write()
        (root / "hello.txt").write_bytes(b"unstaged\n")
    elif state == "rename":
        (root / "hello.txt").rename(root / "renamed файл.txt")
        index.remove("hello.txt")
        index.add("renamed файл.txt")
        index.write()
        # User settings must not enable expensive rename/copy detection.
        repo.config["status.renames"] = "copies"
    elif state == "conflict":
        entry = index["hello.txt"]
        index.add_conflict(entry, entry, entry)
        index.write()
    elif state == "untracked":
        (root / "nested").mkdir()
        (root / "nested" / "файл с пробелами.txt").write_bytes(b"new\n")
        (root / ".git" / "info" / "exclude").write_text("ignored.txt\n")
        (root / "ignored.txt").write_bytes(b"ignored\n")
        repo.config["status.showUntrackedFiles"] = "no"
    before = (Path(repo.path) / "index").read_bytes()
    assert committed_repo.get_raw_status() == dict(repo.status())
    assert (Path(repo.path) / "index").read_bytes() == before


def test_reader_uses_linked_index_despite_inherited_git_environment(
    committed_repo, linked_worktree, monkeypatch,
):
    (Path(linked_worktree.path) / "linked-only.txt").write_bytes(b"new\n")
    monkeypatch.setenv("GIT_DIR", committed_repo.repo.path)
    monkeypatch.setenv("GIT_WORK_TREE", committed_repo.path)
    monkeypatch.setenv("GIT_INDEX_FILE", str(Path(committed_repo.repo.path) / "index"))
    assert linked_worktree.get_raw_status() == {"linked-only.txt": pygit2.GIT_STATUS_WT_NEW}
    assert committed_repo.get_raw_status() == {}


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction regression")
def test_ignored_junction_does_not_create_false_wip(committed_repo, tmp_path):
    import _winapi

    target = tmp_path / "dependencies"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"dependency\n")
    link = Path(committed_repo.path) / "node_modules"
    exclude = Path(committed_repo.repo.path) / "info" / "exclude"
    exclude.write_text("node_modules/\n")
    _winapi.CreateJunction(str(target), str(link))
    try:
        assert committed_repo.get_raw_status() == {}
        assert (target / "keep.txt").read_bytes() == b"dependency\n"
    finally:
        link.rmdir()


def test_reader_disables_index_writes_and_console_windows(committed_repo, monkeypatch):
    original = subprocess.run
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return original(args, **kwargs)

    monkeypatch.setattr("src.core.status.subprocess.run", run)
    assert committed_repo.get_raw_status() == {}
    args, kwargs = calls[0]
    assert "--no-optional-locks" in args
    assert "--no-renames" in args
    assert "--untracked-files=all" in args
    assert kwargs["timeout"] > 0
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW


@pytest.mark.parametrize("failure, expected", [
    (FileNotFoundError("git missing"), GitNotInstalledError),
    (OSError("access denied"), GitError),
    (subprocess.TimeoutExpired("git", 30), GitError),
    (subprocess.CompletedProcess([], 128, b"", b"bad index"), GitError),
    (subprocess.CompletedProcess([], 128, b"", b"fatal: config: Permission denied"), GitError),
])
def test_failures_surface_without_falling_back_to_blocking_status(
    committed_repo, monkeypatch, failure, expected,
):
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr("src.core.status.subprocess.run", run)
    with pytest.raises(expected):
        committed_repo.get_raw_status()
    assert len(calls) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows index sharing")
@pytest.mark.parametrize("release_after_first_read", [True, False])
def test_index_read_sharing_violation_is_bounded(
    committed_repo, monkeypatch, release_after_first_read,
):
    import _winapi

    from src.core.status import read_status

    repo = committed_repo.repo
    (Path(repo.workdir) / "pending.txt").write_bytes(b"keep")
    index = Path(repo.path) / "index"
    before = index.read_bytes()
    handle = _winapi.CreateFile(
        str(index), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0,
    )
    original = subprocess.run
    results = []

    def run(args, **kwargs):
        nonlocal handle
        result = original(args, **kwargs)
        results.append(result.returncode)
        if release_after_first_read and handle is not None:
            _winapi.CloseHandle(handle)
            handle = None
        return result

    try:
        monkeypatch.setattr("src.core.status.subprocess.run", run)
        if release_after_first_read:
            assert read_status(repo) == {"pending.txt": pygit2.GIT_STATUS_WT_NEW}
            assert results == [128, 0]
        else:
            with pytest.raises(GitError, match="index file open failed"):
                read_status(repo)
            assert results == [128, 128, 128]
    finally:
        if handle is not None:
            _winapi.CloseHandle(handle)
    assert index.read_bytes() == before
