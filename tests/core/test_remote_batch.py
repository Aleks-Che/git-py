"""Batch protocol tests. The SSH command is intercepted and run on a local POSIX sh."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from src.core.exceptions import AuthError, GitError, GitNotInstalledError, RemoteTransportError
from src.core.remote import transport as transport_module
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import MARKERS, CompletedRemoteCommand, LocalTransport, SshTransport


def _ssh(repo):
    return SshTransport(SshTarget("example.invalid"), str(repo), control_master=False)


def test_ssh_reads_separate_binary_frames_stderr_exit_codes_and_stdin(tmp_git_repo, ssh_shell):
    path = tmp_git_repo.parent / "project 'quoted' $(echo literal)"
    tmp_git_repo.rename(path)
    local = LocalTransport(path)
    data = b"abc\0def\0\xff\n\r" * 1000
    oid = local.run(["hash-object", "-w", "--stdin"], stdin_bytes=data).stdout.strip().decode()
    with _ssh(path) as remote:
        results = remote.run_batch([
            ["cat-file", "blob", oid],
            ["rev-parse", "--verify", "missing"],
            MARKERS,
            ["config", "--get", "missing.option"],
            ["cat-file", "blob", oid],
        ])
        assert len(ssh_shell) == 1
        assert results[0] == results[4] == CompletedRemoteCommand(data, b"", 0)
        assert results[1].returncode and results[1].stderr and not results[1].stdout
        assert results[2] == CompletedRemoteCommand(b"", b"", 0)
        assert results[3] == CompletedRemoteCommand(b"", b"", 1)
        assert remote.read(["hash-object", "--stdin"], stdin_bytes=data).stdout.strip() == (
            oid.encode()
        )
        assert len(ssh_shell) == 2
        with pytest.raises(GitError):
            remote.read(["rev-parse", "--verify", "missing"])
        assert remote.run_batch([]) == []
        assert len(ssh_shell) == 3
    with pytest.raises(RemoteTransportError, match="closed"):
        remote.run_batch([MARKERS])


def test_ssh_manager_open_history_and_count_take_at_most_three_calls(committed_repo, ssh_shell):
    path = Path(committed_repo.path)
    with RemoteRepositoryManager(_ssh(path)) as manager:
        manager.open()
        assert manager.get_all_history()[0].sha == committed_repo.head_commit.sha
        assert manager.count_all_history() == 2
        assert manager.branches and not manager.get_status()
        assert not manager.is_merge_in_progress() and not manager.is_rebase_in_progress()
        assert len(ssh_shell) <= 3
        assert manager.get_commit_changes("HEAD")[0].path == "hello.txt"
        assert "+hello, world" in manager.get_commit_file_diff_text("HEAD", "hello.txt")
        name = "Код $(touch UNEXPECTED) & 'ops'"
        data = b"test\r\n\0\xff\r\n"
        (path / name).write_bytes(data)
        assert manager.read_file_content(name).data == data
        assert "Binary files" in manager.get_workdir_file_diff_text(name)
        assert not (path / "UNEXPECTED").exists()
        assert manager.transport.read_worktree_file("missing") is None
        with pytest.raises(RemoteTransportError):
            manager.transport.read_worktree_file(".git/config")


def test_markers_are_worktree_specific_and_status_is_read_only(committed_repo, ssh_shell):
    root = Path(committed_repo.path)
    linked = root.parent / "linked checkout"
    local = LocalTransport(root)
    local.run(["worktree", "add", "--detach", str(linked), "HEAD"])
    folder = Path(LocalTransport(linked).run(["rev-parse", "--git-dir"]).stdout.strip().decode())
    (root / ".git" / "MERGE_HEAD").write_bytes(b"")
    (folder / "REBASE_HEAD").write_bytes(b"")
    (folder / "rebase-apply").mkdir()
    (folder / "rebase-merge").mkdir()
    try:
        index = (folder / "index").read_bytes()
        (linked / "hello.txt").write_bytes(b"updated\n")
        assert local.run_batch([MARKERS])[0].stdout == b"MERGE_HEAD\n"
        for transport in (LocalTransport(linked), _ssh(linked)):
            status, state = transport.run_batch([
                ["status", "--porcelain=v2", "--branch", "-z"], MARKERS,
            ])
            status.raise_for_status()
            state.raise_for_status()
            assert b"hello.txt\0" in status.stdout
            assert set(state.stdout.splitlines()) == {b"REBASE_HEAD", b"rebase-merge",
                                                       b"rebase-apply"}
            assert (folder / "index").read_bytes() == index
        assert len(ssh_shell) == 1
    finally:
        (root / ".git" / "MERGE_HEAD").unlink()
        (folder / "REBASE_HEAD").unlink()
        (folder / "rebase-apply").rmdir()
        (folder / "rebase-merge").rmdir()


def test_reads_disable_configured_filters_fsmonitor_diff_and_hooks(committed_repo, ssh_shell):
    path = Path(committed_repo.path)
    local = LocalTransport(path)
    (path / ".gitattributes").write_bytes(b"hello.txt diff=custom filter=custom\n")
    (path / "hello.txt").write_bytes(b"updated\n")
    for key in ("filter.custom.process", "filter.custom.clean", "filter.custom.smudge",
                "core.fsmonitor", "diff.external", "diff.custom.textconv", "diff.custom.command"):
        local.run(["config", key, "echo called >> UNEXPECTED"])
    local.run(["config", "filter.custom.required", "true"])
    for transport in (local, _ssh(path)):
        with RemoteRepositoryManager(transport) as manager:
            manager.open()
            assert "+updated" in manager.get_workdir_file_diff_text("hello.txt")
            assert "+hello, world" in manager.get_commit_diff_text("HEAD")
            assert not (path / "UNEXPECTED").exists()
    assert "echo called" not in repr(ssh_shell)


def test_ssh_rejects_bad_frames_invalid_args_and_credentials(monkeypatch):
    calls = []

    def broken(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"secret\0", b"secret")

    monkeypatch.setattr("src.core.remote.transport.subprocess.run", broken)
    with _ssh("/srv/project") as remote:
        for command in (["status", "--", "a\0b"], ["log", "https://secret@server/repo"], []):
            with pytest.raises(RemoteTransportError):
                remote.run_batch([command])
        assert not calls
        with pytest.raises(RemoteTransportError, match="Incomplete") as failure:
            remote.run_batch([["status"]])
        assert "secret" not in str(failure.value)
        monkeypatch.setattr(
            "src.core.remote.transport.subprocess.run",
            lambda *a, **kw: subprocess.CompletedProcess([], 255, b"", b"Permission denied"),
        )
        with pytest.raises(AuthError):
            remote.run_batch([MARKERS])


def test_missing_partial_clone_objects_never_trigger_upload_pack(tmp_git_repo, ssh_shell):
    root = tmp_git_repo
    local = LocalTransport(root)
    remote_path = root.parent / "origin"
    local.run(["init", "--bare", str(remote_path)])
    for key, value in {
        "core.repositoryformatversion": "1",
        "extensions.partialClone": "origin",
        "remote.origin.promisor": "true",
        "remote.origin.url": remote_path.as_posix(),
        "remote.origin.uploadpack": "echo called >> UNEXPECTED",
        "protocol.file.allow": "always",
    }.items():
        local.run(["config", key, value])
    for transport in (local, _ssh(root)):
        result = transport.read(["cat-file", "-t", "1" * 40], check=False)
        assert result.returncode
        assert not list(root.rglob("UNEXPECTED"))
        assert not (root / ".git" / "FETCH_HEAD").exists()
    assert len(ssh_shell) == 1


def test_missing_server_git_reports_executable_instead_of_filter_failure(
    tmp_git_repo, ssh_shell, monkeypatch,
):
    # Remove Git only inside the intercepted remote shell, after it has started.
    monkeypatch.setattr(transport_module, "_ENTER_REPO", transport_module._ENTER_REPO + "PATH=\n")
    with _ssh(tmp_git_repo) as remote, pytest.raises(GitNotInstalledError):
        remote.run_batch([["status"], MARKERS])
    assert len(ssh_shell) == 1
