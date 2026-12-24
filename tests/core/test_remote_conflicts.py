"""Real Git conflicts, transport framing, and stale resolution guards."""
from __future__ import annotations

import subprocess
from contextlib import contextmanager

import pytest
from src.core.exceptions import GitError
from src.core.remote.conflicts import (
    conflicting_paths,
    load_conflict,
    read_conflict_state,
    resolve_conflict,
    write_resolution,
)
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


@contextmanager
def _server(root, shell=False):
    transport = (SshTransport(SshTarget("example.invalid"), root, control_master=False)
                 if shell else LocalTransport(root))
    with RemoteRepositoryManager(transport) as manager:
        manager.open()
        yield manager


def _operation(history, operation="merge", *, path="two", binary=False, delete=False):
    root, git = history
    ours, theirs = b"current\n", b"incoming\n"
    if binary:
        ours, theirs = b"\0\xffours", b"theirs\0\x01"
    file = root / path
    file.write_bytes(b"ancestor\n")
    git("add", "--", path)
    git("commit", "-qm", "base")
    git("checkout", "-qb", "side")
    if delete:
        file.unlink()
    else:
        file.write_bytes(theirs)
    git("add", "-u")
    git("commit", "-qm", "side")
    source = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    file.write_bytes(ours)
    git("add", "-u")
    git("commit", "-qm", "ours")
    target = git("rev-parse", "HEAD")
    args = [operation, "side"] if operation != "revert" else ["revert", "--no-edit", "HEAD~"]
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    assert result.returncode == 1 and git("ls-files", "-u"), result.stderr
    return source, target


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
@pytest.mark.parametrize("shell", [False, True])
def test_three_immutable_stages_and_literal_stdin_resolution(
    interactive_history, shell, ssh_shell,
):
    root, git = interactive_history
    path = "кириллица '$(touch UNEXPECTED)' [1].txt"
    source, target = _operation(interactive_history, path=path)
    with _server(root, shell) as repo:
        state = read_conflict_state(repo)
        assert state["operation"] == "merge" and not state["unsupported"]
        assert state["source_oid"] == source and state["target_oid"] == target
        assert state["target_branch"] == "main" and state["conflicting_paths"] == [path]
        snapshot = load_conflict(repo, path)
        assert not snapshot.ours_missing and not snapshot.theirs_missing
        assert (snapshot.base, snapshot.ours, snapshot.theirs) == (
            b"ancestor\n", b"current\n", b"incoming\n",
        )
        write_resolution(repo, snapshot, "resolved $(touch UNEXPECTED)\n")
        assert not conflicting_paths(repo) and not git("ls-files", "-u")
        assert git("show", ":" + path) == "resolved $(touch UNEXPECTED)"
        assert read_conflict_state(repo)["identity"] == state["identity"]
        assert not (root / "UNEXPECTED").exists()
        assert all("resolved $(" not in c for c in ssh_shell)
        with pytest.raises(GitError, match="no longer conflicted"):
            resolve_conflict(repo, snapshot, b"stale")
        git("commit", "-qm", "resolved")
        assert read_conflict_state(repo) is None


@pytest.mark.parametrize("operation", ["cherry-pick", "rebase", "revert"])
def test_restart_or_external_resolution(interactive_history, operation):
    root, git = interactive_history
    source, target = _operation(interactive_history, operation)
    with _server(root) as repo:
        state = read_conflict_state(repo)
        assert not state["unsupported"], state
        assert state["operation"] == operation and state["target_oid"] == target
        assert state["target_branch"] == "main"
        if operation == "rebase":
            assert state["source_oid"] == target and state["onto_oid"] == source
            assert state["safe_rebase"]
        draft = load_conflict(repo, "two")
        (root / "two").write_bytes(b"resolved elsewhere\n")
        git("add", "two")
        assert not conflicting_paths(repo)
        assert state["identity"] == read_conflict_state(repo)["identity"]
        with pytest.raises(GitError):
            resolve_conflict(repo, draft, "lost")
        assert git("show", ":two") == "resolved elsewhere"
    with _server(root) as repo:
        assert state["identity"] == read_conflict_state(repo)["identity"]


@pytest.mark.parametrize("shell", [False, True])
def test_binary_and_missing_stage(interactive_history, shell, ssh_shell):
    root, git = interactive_history
    _operation(interactive_history, binary=True, delete=True)
    with _server(root, shell) as repo:
        snapshot = load_conflict(repo, "two")
        assert snapshot.binary and snapshot.theirs_missing and not snapshot.ours_missing
        resolve_conflict(repo, snapshot, side="theirs")
        assert not (root / "two").exists()
        assert not git("ls-files", "--", "two") and not conflicting_paths(repo)


@pytest.mark.parametrize("side", ["ours", "theirs"])
def test_choose_binary_side(interactive_history, side):
    root, git = interactive_history
    _operation(interactive_history, binary=True)
    with _server(root) as repo:
        snapshot = load_conflict(repo, "two")
        assert snapshot.binary
        resolve_conflict(repo, snapshot, side=side)
        assert not conflicting_paths(repo) and not git("ls-files", "-u")
        data = (root / "two").read_bytes()
        assert data == getattr(snapshot, side)
        assert subprocess.check_output(["git", "-C", str(root), "show", ":two"]) == data


def test_stale_worktree_and_index_lock_rollback(interactive_history):
    root, git = interactive_history
    _operation(interactive_history)
    with _server(root) as repo:
        snapshot = load_conflict(repo, "two")
        file = root / "two"
        file.write_bytes(b"external draft")
        with pytest.raises(GitError, match="changed"):
            resolve_conflict(repo, snapshot, b"new")
        assert file.read_bytes() == b"external draft"
        current = load_conflict(repo, "two")
        lock = root / ".git/index.lock"
        lock.touch()
        try:
            with pytest.raises(GitError):
                resolve_conflict(repo, current, b"unpublished")
            assert file.read_bytes() == b"external draft" and git("ls-files", "-u")
        finally:
            lock.unlink()
        (root / ".git/MERGE_HEAD").write_text(git("rev-parse", "HEAD") + "\n")
        with pytest.raises(GitError, match="changed"):
            resolve_conflict(repo, current, b"another draft")
        assert file.read_bytes() == b"external draft"


@pytest.mark.parametrize("shell", [False, True])
def test_unsafe_or_damaged_rebase_is_read_only(interactive_history, shell, ssh_shell):
    root, git = interactive_history
    _operation(interactive_history, "rebase")
    with _server(root, shell) as repo:
        snapshot = load_conflict(repo, "two")
        directory = root / ".git/rebase-merge"
        todo = directory / "git-rebase-todo"
        todo.write_bytes(b"exec touch UNEXPECTED\n")
        state = read_conflict_state(repo)
        assert state["unsupported"] and not state["safe_rebase"]
        assert not (root / "UNEXPECTED").exists()
        with pytest.raises(GitError):
            resolve_conflict(repo, snapshot, "blocked")
        todo.write_bytes(b"")
        (directory / "orig-head").unlink()
        assert not read_conflict_state(repo)["safe_rebase"]
        assert git("ls-files", "-u")


def test_clean_checkout_and_ambiguous_marker(interactive_history):
    root, git = interactive_history
    with _server(root) as repo:
        assert read_conflict_state(repo) is None
        (root / ".git/MERGE_HEAD").write_text(
            git("rev-parse", "HEAD") + "\n" + git("rev-parse", "HEAD~") + "\n",
        )
        assert read_conflict_state(repo)["unsupported"]
        (root / ".git/MERGE_HEAD").write_bytes(b"0" * 40 + b"\n")
        assert read_conflict_state(repo)["unsupported"]


@pytest.mark.parametrize("shell", [False, True])
def test_choose_side_restores_missing_file_with_worktree_conversion(
    interactive_history, shell, ssh_shell,
):
    root, git = interactive_history
    (root / ".gitattributes").write_bytes(b"two text eol=crlf\n")
    git("add", ".gitattributes")
    git("commit", "-qm", "CRLF checkout")
    _operation(interactive_history)
    (root / "two").unlink()
    with _server(root, shell) as repo:
        expected = git("rev-parse", ":3:two")
        snapshot = load_conflict(repo, "two")
        assert snapshot.worktree is None and not snapshot.theirs_missing
        resolve_conflict(repo, snapshot, side="theirs")
        assert git("rev-parse", ":two") == expected
        assert not conflicting_paths(repo) and (root / "two").read_bytes() == b"incoming\r\n"


def test_lost_reply_does_not_restore_markers_over_staged_result(
    interactive_history, monkeypatch,
):
    root, git = interactive_history
    _operation(interactive_history)
    with _server(root) as repo:
        snapshot = load_conflict(repo, "two")
        real = repo.transport.run_guarded

        def disconnected(args, **kwargs):
            result = real(args, **kwargs)
            if "update-index" in args:
                raise GitError("reply lost")
            return result

        monkeypatch.setattr(repo.transport, "run_guarded", disconnected)
        with pytest.raises(GitError, match="Cannot confirm"):
            resolve_conflict(repo, snapshot, "resolved\n")
        assert git("show", ":two") == "resolved"
        assert (root / "two").read_bytes() == b"resolved\n"


def test_resolution_cannot_modify_a_different_path(interactive_history):
    root, git = interactive_history
    _operation(interactive_history)
    with _server(root) as repo:
        untouched = (root / "one").read_bytes()
        for path in ["one", ".git/config", "../outside", "two/../one"]:
            with pytest.raises(GitError):
                resolve_conflict(repo, path, "rejected")
        assert (root / "one").read_bytes() == untouched and git("ls-files", "-u")
