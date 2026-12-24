"""Restore literal paths from stash trees without touching unrelated data."""
from __future__ import annotations

import pytest
from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.models import FileStatus
from src.core.remote import operations as ops
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_all_three_trees_and_restore_selected(interactive_history):
    root, git = interactive_history
    original = (root / "one").read_bytes()
    (root / "one").write_bytes(b"index only\n")
    git("add", "one")
    (root / "one").write_bytes(original)
    (root / "two").unlink()
    name = "new files/План [2] 'v1'"
    note = root / name
    note.parent.mkdir()
    note.write_bytes(b"new note\n")
    git("stash", "push", "-u", "-m", "selection")
    sha = git("rev-parse", "stash")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        changes = {f.change.path: f for f in ops.stash_files(repo, sha)}
        assert set(changes) == {name, "one", "two"}
        assert changes[name].change.status == FileStatus.NEW
        assert changes["two"].change.status == FileStatus.DELETED
        assert changes["one"].revision == git("rev-parse", "stash^2")
        patch = repo.get_stash_diff_text(sha)
        assert "+new note" in patch and "+index only" in patch
        result = ops.apply_files_from_stash(repo, sha, ["one", name, "two"])
        assert git("show", ":one") == "index only"
        assert not (root / "two").exists() and not git("ls-files", "two")
        assert git("show", f":{name}") == "new note" and note.read_bytes() == b"new note\n"
        assert git("rev-parse", "stash") == sha
        result.apply(repo, undo=True)
        assert not git("status", "--short") and not note.exists()
        assert (root / "one").read_bytes() == original
        result.apply(repo, undo=False)
        assert note.exists() and not (root / "two").exists()
        note.write_bytes(b"other edit")
        with pytest.raises(GitError, match="changed"):
            result.apply(repo, undo=True)
        assert note.read_bytes() == b"other edit" and not (root / "two").exists()


def test_stash_files_refuse_dirty_ignored_and_unlisted(ssh_diverged):
    file, git = ssh_diverged
    note = file.parent / "ignore-me"
    file.write_bytes(b"in stash\n")
    note.write_bytes(b"another\n")
    git("stash", "push", "-u", "-m", "files")
    sha = git("rev-parse", "stash")
    with RemoteRepositoryManager(LocalTransport(file.parent)) as repo:
        repo.open()
        for path in ["../other", "other", ".git/config"]:
            with pytest.raises(GitError):
                ops.apply_files_from_stash(repo, sha, [file.name, path])
        with pytest.raises(GitError, match="backup limit"):
            ops.apply_file_from_stash(repo, sha, file.name, max_backup_bytes=1)
        (file.parent / ".git/info/exclude").write_text("ignore-me\n")
        note.write_bytes(b"private\n")
        with pytest.raises(DirtyWorkTreeError):
            ops.apply_files_from_stash(repo, sha, [file.name, note.name])
        assert file.read_bytes() == b"main side\n" and note.read_bytes() == b"private\n"
        file.write_bytes(b"new changes\n")
        with pytest.raises(DirtyWorkTreeError):
            ops.apply_file_from_stash(repo, sha, file.name)
        assert file.read_bytes() == b"new changes\n" and not git("diff", "--cached")
        git("stash", "drop")
        with pytest.raises(GitError, match="no longer available"):
            ops.apply_file_from_stash(repo, sha, file.name)


def test_file_changed_between_status_and_backup_is_not_replaced(ssh_diverged, monkeypatch):
    file, git = ssh_diverged
    file.write_bytes(b"saved\n")
    git("stash", "push")
    with RemoteRepositoryManager(LocalTransport(file.parent)) as repo:
        repo.open()
        original_read = repo.transport.read_worktree_snapshot

        def late_read(*args, **kwargs):
            file.write_bytes(b"external edit\n")
            return original_read(*args, **kwargs)

        monkeypatch.setattr(repo.transport, "read_worktree_snapshot", late_read)
        with pytest.raises(DirtyWorkTreeError, match="changed"):
            ops.apply_file_from_stash(repo, repo.stash_list[0].sha, file.name)
        assert not repo.write_verified
        assert file.read_bytes() == b"external edit\n"
        assert not git("diff", "--cached")


def test_one_file_binary_shell_keeps_index_and_stash(ssh_diverged, ssh_shell):
    file, git = ssh_diverged
    name = "-файл [x].bin"
    blob = file.parent / name
    blob.write_bytes(b"\0private\xff\x01")
    git("stash", "push", "-u", "-m", "binary")
    sha = git("rev-parse", "stash")
    file.write_bytes(b"staged elsewhere\n")
    git("add", file.name)
    transport = SshTransport(SshTarget("example.invalid"), "~/repo", control_master=False)
    with RemoteRepositoryManager(transport) as repo:
        repo.open()
        result = ops.apply_file_from_stash(repo, sha, name)
        assert blob.read_bytes() == b"\0private\xff\x01"
        assert git("rev-parse", f":{name}") == git("rev-parse", f"stash^3:{name}")
        assert all("private" not in cmd for cmd in ssh_shell)
        result.apply(repo, undo=True)
        assert not blob.exists() and git("show", ":story.txt") == "staged elsewhere"
        assert git("rev-parse", "stash") == sha
