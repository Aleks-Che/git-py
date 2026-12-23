"""Real Git format-patch/am mailboxes, including resumptions across processes."""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.patch_series import (
    MAX_SERIES_BYTES,
    STATE_FILENAME,
    abort_patch_series,
    check_patch_series,
    continue_patch_series,
    export_patch_series,
    read_patch_series,
    start_patch_series,
)
from src.core.repository import RepositoryManager


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_round_trip(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    expected_tree = git("rev-parse", "HEAD^{tree}")
    first, last = git("rev-parse", "HEAD~1"), git("rev-parse", "HEAD")
    data = export_patch_series(repo, first, last)
    assert data.startswith(f"From {first} ".encode())
    git("switch", "-c", "destination", "HEAD~2")
    index = (root / ".git/index").read_bytes()
    before = git("count-objects")
    git("config", "commit.gpgSign", "true")
    hook = root / ".git/hooks/applypatch-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    plan = check_patch_series(repo, data)
    assert plan.branch == "destination"
    assert plan.original_sha == git("rev-parse", "HEAD")
    assert plan.subjects == ("modify one", "modify two")
    assert plan.paths == ("one", "two")
    assert not plan.notice
    assert (root / ".git/index").read_bytes() == index
    assert git("count-objects") == before
    result = start_patch_series(repo, data, plan)
    assert result.result_sha == git("rev-parse", "HEAD")
    assert git("rev-parse", "HEAD^{tree}") == expected_tree
    assert not git("status", "--short")
    assert read_patch_series(repo) is None


def _conflict(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    data = export_patch_series(repo, git("rev-parse", "HEAD~"), git("rev-parse", "HEAD"))
    git("switch", "-c", "local", "HEAD~3")
    plan = check_patch_series(repo, data)
    assert "conflict" in plan.notice.lower()
    state = start_patch_series(repo, data, plan)
    assert not state.result_sha and not state.error and state.step == 1
    assert git("status", "--short") == "UU one"
    assert read_patch_series(repo) == state
    return repo, state


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_continue_through_two_conflicts_and_reopen(interactive_history):
    root, git = interactive_history
    repo, first = _conflict(interactive_history)
    with pytest.raises(GitError, match="Resolve"):
        continue_patch_series(repo, first)
    (root / "one").write_bytes(b"first resolution\n")
    git("add", "one")
    second = continue_patch_series(repo, first)
    assert second.step == 2 and not second.result_sha
    assert git("status", "--short") == "UU two"
    repo.close()
    repo = RepositoryManager(str(root))
    assert read_patch_series(repo) == second
    with pytest.raises(GitError):
        abort_patch_series(repo, first)
    (root / "two").write_bytes(b"second resolution\n")
    git("add", "two")
    result = continue_patch_series(repo, second)
    assert result.result_sha == git("rev-parse", "HEAD")
    assert git("rev-parse", "HEAD~2") == first.plan.original_sha
    assert git("log", "-2", "--format=%s") == "modify two\nmodify one"
    assert git("show", "HEAD:one") == "first resolution"
    assert git("show", "HEAD:two") == "second resolution"
    assert read_patch_series(repo) is None


def test_abort_restores_earlier_steps_without_losing_other_edits(interactive_history):
    root, git = interactive_history
    repo, first = _conflict(interactive_history)
    (root / "one").write_bytes(b"resolved\n")
    git("add", "one")
    second = continue_patch_series(repo, first)
    (root / "one").write_bytes(b"more\n")
    with pytest.raises(GitError, match="outside"):
        abort_patch_series(repo, second)
    assert (root / "one").read_bytes() == b"more\n"
    git("add", "one")
    with pytest.raises(GitError, match="outside"):
        continue_patch_series(repo, second)
    with pytest.raises(GitError, match="outside"):
        abort_patch_series(repo, second)
    git("restore", "--staged", "--worktree", "one")
    abort_patch_series(repo, second)
    assert git("rev-parse", "HEAD") == first.plan.original_sha
    assert not git("status", "--short")
    assert read_patch_series(repo) is None


def _git(root: Path, *args: str, **env: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args], env={**os.environ, **env}, check=True, capture_output=True,
    ).stdout


def test_root_series_to_another_repo_with_unicode_and_rename(tmp_git_repo, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    _git(dest, "init", "-b", "main")
    for folder in (tmp_git_repo, dest):
        for name, value in (("user.name", "Receiver"), ("user.email", "receiver@example.com"),
                            ("core.autocrlf", "false"), ("commit.gpgSign", "false")):
            _git(folder, "config", name, value)
    _git(dest, "commit", "--allow-empty", "-m", "unrelated")
    source = RepositoryManager(str(tmp_git_repo))
    receiver = RepositoryManager(str(dest))
    author = {
        "GIT_AUTHOR_NAME": "Автор", "GIT_AUTHOR_EMAIL": "author@example.org",
        "GIT_AUTHOR_DATE": "2021-06-03T14:12:34-0330",
    }
    (tmp_git_repo / "тест 1.txt").write_bytes("первая строка\n".encode())
    _git(tmp_git_repo, "add", "--", "тест 1.txt")
    _git(tmp_git_repo, "commit", "-m", "[ui] первый\n\nbody", **author)
    first = _git(tmp_git_repo, "rev-parse", "HEAD").decode().strip()
    _git(tmp_git_repo, "mv", "тест 1.txt", "тест 2.txt")
    _git(tmp_git_repo, "commit", "-m", "второй", **author)
    last = _git(tmp_git_repo, "rev-parse", "HEAD").decode().strip()
    data = export_patch_series(source, first, last)
    plan = check_patch_series(receiver, data)
    assert plan.paths == ("тест 1.txt", "тест 2.txt")
    assert plan.subjects == ("[ui] первый", "второй")
    assert _git(dest, "count-objects").split()[0] == b"2"
    result = start_patch_series(receiver, data, plan)
    assert result.result_sha
    assert (dest / "тест 2.txt").read_bytes() == "первая строка\n".encode()
    assert not (dest / "тест 1.txt").exists()
    fmt = ("log", "-2", "--format=%an %ae %aI %B")
    assert _git(dest, *fmt) == _git(tmp_git_repo, *fmt)


def test_missing_three_way_base_allows_manual_staging(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    # Default format-patch, including diffstat, footer and abbreviated index IDs.
    data = _git(root, "format-patch", "--stdout", "-1")
    old_blob = git("rev-parse", "HEAD~:two")
    data = data.replace(b"index " + old_blob[:7].encode(), b"index 1234567")
    git("switch", "-c", "destination", "HEAD~3")
    plan = check_patch_series(repo, data)
    assert plan.notice
    state = start_patch_series(repo, data, plan)
    assert state.error and state.step == 1 and not git("status", "--short")
    assert read_patch_series(repo) == state
    with pytest.raises(GitError, match="Stage"):
        continue_patch_series(repo, state)
    (root / "two").write_bytes(b"manual\n")
    git("add", "two")
    result = continue_patch_series(repo, state)
    assert result.result_sha and git("show", "HEAD:two") == "manual"
    assert git("log", "-1", "--format=%s") == "modify two"


def test_invalid_later_patch_never_applies_first(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    data = _git(root, "format-patch", "--stdout", "-2")
    git("switch", "-c", "destination", "HEAD~2")
    original = git("rev-parse", "HEAD")
    for bad in (
        data.replace(b"/two", b"/../two"), data.replace(b"/two", b"/.Git/config"),
        data.replace(b"/two", b"/file:meta"), data.replace(b"/two", b"/NUL"),
        data.replace(b"+modify two", b"").rstrip(), b"not a series", b"", data + b"\0",
    ):
        with pytest.raises(GitError):
            check_patch_series(repo, bad)
        assert not (root / ".git/rebase-apply").exists()
    assert git("rev-parse", "HEAD") == original
    assert not git("status", "--short")


def test_stale_preview_and_dirty_or_busy_checkout(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    data = _git(root, "format-patch", "--stdout", "-1")
    git("switch", "-c", "destination", "HEAD~")
    original = git("rev-parse", "HEAD")
    plan = check_patch_series(repo, data)
    with pytest.raises(GitError):
        start_patch_series(repo, data.replace(b"+modify two", b"+other text"), plan)
    with pytest.raises(GitError):
        start_patch_series(repo, data, replace(plan, paths=()))
    (root / "untracked").write_bytes(b"untracked")
    with pytest.raises(DirtyWorkTreeError):
        start_patch_series(repo, data, plan)
    git("add", "untracked")
    with pytest.raises(DirtyWorkTreeError):
        start_patch_series(repo, data, plan)
    git("restore", "--staged", "--", "untracked")
    (root / "untracked").unlink()
    git("switch", "-c", "different-name")
    with pytest.raises(GitError):
        start_patch_series(repo, data, plan)
    git("switch", "destination")
    folder = root / ".git/rebase-apply"
    folder.mkdir()
    assert read_patch_series(repo) is None
    with pytest.raises(GitError):
        start_patch_series(repo, data, plan)
    assert git("rev-parse", "HEAD") == original
    assert not git("status", "--short")


def test_tampering_and_stale_state_do_not_move_head(interactive_history):
    root, git = interactive_history
    repo, state = _conflict(interactive_history)
    with pytest.raises(GitError):
        abort_patch_series(repo, replace(state, token="stale"))
    for relative in (
        STATE_FILENAME, "rebase-apply/0002", "rebase-apply/author-script",
        "rebase-apply/apply-opt", "ORIG_HEAD", "HEAD", "rebase-apply/git-py-series-owner",
    ):
        path = root / ".git" / relative
        old = path.read_bytes()
        path.write_bytes(b"corrupted")
        for action in (read_patch_series, abort_patch_series, continue_patch_series):
            with pytest.raises(GitError):
                action(repo) if action is read_patch_series else action(repo, state)
        path.write_bytes(old)
    assert git("rev-parse", "HEAD") == state.plan.original_sha
    assert git("status", "--short") == "UU one"
    abort_patch_series(repo, state)


def test_refuse_binary_empty_and_invalid_ranges(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    tip, first = git("rev-parse", "HEAD"), git("rev-parse", "HEAD~3")
    with pytest.raises(GitError):
        export_patch_series(repo, tip, first)
    with pytest.raises(GitError):
        export_patch_series(repo, first[:7], tip)
    git("commit", "--allow-empty", "-m", "empty")
    empty = git("rev-parse", "HEAD")
    with pytest.raises(GitError):
        export_patch_series(repo, empty, empty)
    (root / "binary").write_bytes(b"binary\0data")
    git("add", "binary")
    git("commit", "-m", "binary")
    binary = git("rev-parse", "HEAD")
    with pytest.raises(GitError, match="Binary"):
        export_patch_series(repo, binary, binary)
    git("switch", "-c", "other", tip)
    git("commit", "--allow-empty", "-m", "new branch")
    git("merge", "--no-edit", "main")
    with pytest.raises(GitError, match="merge"):
        export_patch_series(repo, first, git("rev-parse", "HEAD"))


def test_empty_resolution_can_abort(interactive_history):
    root, git = interactive_history
    repo, first = _conflict(interactive_history)
    git("checkout", "--ours", "--", "one")
    git("add", "one")
    with pytest.raises(GitError, match="empty.*abort"):
        continue_patch_series(repo, first)
    assert read_patch_series(repo) == first
    abort_patch_series(repo, first)
    assert git("rev-parse", "HEAD") == first.plan.original_sha
    assert not git("status", "--short")
    assert read_patch_series(repo) is None


def test_revalidate_checkout_head_and_pending_email(interactive_history, tmp_path):
    root, git = interactive_history
    repo, first = _conflict(interactive_history)
    (root / "one").write_bytes(b"resolution\n")
    git("add", "one")
    # A copy with identical Git bytes is still a different checkout.
    copy = tmp_path / "copy"
    shutil.copytree(root, copy)
    other = RepositoryManager(str(copy))
    with pytest.raises(GitError):
        continue_patch_series(other, first)
    assert _git(copy, "rev-parse", "HEAD").strip() == first.plan.original_sha.encode()
    git("update-ref", "refs/heads/local", "main")
    with pytest.raises(GitError):
        continue_patch_series(repo, first)
    git("update-ref", "refs/heads/local", first.head_sha)
    for name in ("0001", "author-script", "final-commit"):
        path = root / ".git/rebase-apply" / name
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with pytest.raises(GitError):
            continue_patch_series(repo, first)
        path.write_bytes(original)
    assert git("rev-parse", "HEAD") == first.plan.original_sha
    abort_patch_series(repo, first)
    assert not git("status", "--short")


def test_large_message_and_invalid_metadata(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    (root / "one").write_bytes(b"large message\n")
    message = b"subject\n\n" + ("long body текст\n" * 65000).encode()
    subprocess.run(
        ["git", "-C", str(root), "commit", "-a", "-F", "-"], input=message, check=True,
    )
    tip = git("rev-parse", "HEAD")
    data = export_patch_series(repo, tip, tip)
    assert len(data) > 1024 * 1024
    git("switch", "-c", "destination", "HEAD~")
    original = git("rev-parse", "HEAD")
    date = next(line for line in data.splitlines() if line.startswith(b"Date: "))
    subject = next(line for line in data.splitlines() if line.startswith(b"Subject: "))
    for bad in (
        data.replace(date, b"Date: invalid"), data.replace(b"From: ", b"Missing: "),
        data.replace(subject, b"Subject: =?non-existent-charset?B?YWJjZA==?="),
        data.replace(b"Subject: ", b"Missing: "), b" " * (MAX_SERIES_BYTES + 1),
    ):
        with pytest.raises(GitError):
            check_patch_series(repo, bad)
        assert git("rev-parse", "HEAD") == original
        assert not git("status", "--short")
    plan = check_patch_series(repo, data)
    result = start_patch_series(repo, data, plan)
    assert result.result_sha
    assert _git(root, "log", "-1", "--format=format:%B") == message


def test_ignored_destination_and_linked_checkout(interactive_history, tmp_path):
    root, git = interactive_history
    (root / "new").write_bytes(b"series\n")
    git("add", "new")
    git("commit", "-m", "new")
    data = _git(root, "format-patch", "--stdout", "-1")
    checkout = tmp_path / "linked"
    git("worktree", "add", "-b", "destination", str(checkout), "HEAD~")
    linked = RepositoryManager(str(checkout))
    (root / ".git/info/exclude").write_bytes(b"new\n")
    (checkout / "new").write_bytes(b"ignored local contents\n")
    with pytest.raises(DirtyWorkTreeError):
        check_patch_series(linked, data)
    assert (checkout / "new").read_bytes() == b"ignored local contents\n"
    (checkout / "new").unlink()
    plan = check_patch_series(linked, data)
    result = start_patch_series(linked, data, plan)
    assert result.result_sha and (checkout / "new").read_bytes() == b"series\n"
    assert not git("status", "--short")
