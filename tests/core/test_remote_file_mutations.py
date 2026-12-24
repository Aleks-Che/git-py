"""Checked file publication on both real local Git and the complete SSH shell path."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from src.core.exceptions import GitError
from src.core.remote.file_operations import (
    add_to_gitignore,
    delete_file_from_disk,
    discard_changes,
    discard_file,
    ignore_pattern,
    review_delete,
    review_discard,
    save_file,
    set_tracking,
    stop_tracking,
)
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport, WorktreeFile


@pytest.fixture(params=["local", "shell"])
def repo(request, committed_repo, ssh_shell):
    path = committed_repo.path
    transport = LocalTransport(path) if request.param == "local" else SshTransport(
        SshTarget("example.invalid"), path, control_master=False,
    )
    with RemoteRepositoryManager(transport) as manager:
        manager.open()
        yield manager


def test_atomic_replace_delete_and_undo_binary_bytes(repo, ssh_shell):
    path = "вложенная папка/-Код $(touch UNEXPECTED) & 'ops'.txt"
    file = Path(repo.path) / path
    file.parent.mkdir()
    original = b"before\0\r\n\xff"
    data = b"\xef\xbb\xbfline\0$(touch UNEXPECTED)\n" * 2048
    file.write_bytes(original)
    if os.name == "posix":
        file.chmod(0o751)
    mode = file.stat().st_mode
    version = save_file(repo, path, original, data)
    assert file.read_bytes() == data and file.stat().st_mode == mode
    assert not (Path(repo.path) / "UNEXPECTED").exists()
    assert all("before" not in cmd and "line\0" not in cmd for cmd in ssh_shell)
    file.write_bytes(b"written externally")
    with pytest.raises(GitError, match="changed"):
        version.apply(repo, undo=True)
    assert file.read_bytes() == b"written externally"
    file.write_bytes(data)
    version.apply(repo, undo=True)
    assert file.read_bytes() == original
    version.apply(repo, undo=False)
    assert file.read_bytes() == data
    review = review_delete(repo, path)
    assert review.paths == (path,) and review.backup_bytes == len(data)
    file.write_bytes(b"new")
    with pytest.raises(GitError, match="changed"):
        delete_file_from_disk(repo, path, reviewed=review)
    assert file.read_bytes() == b"new"
    file.write_bytes(data)
    deletion = delete_file_from_disk(repo, path, reviewed=review)
    assert not file.exists()
    file.write_bytes(b"")
    with pytest.raises(GitError, match="changed"):
        deletion.apply(repo, undo=True)
    file.unlink()
    deletion.apply(repo, undo=True)
    assert file.read_bytes() == data and file.stat().st_mode == mode
    assert list(file.parent.iterdir()) == [file]


def test_transport_rechecks_content_including_empty_and_missing(repo):
    file = Path(repo.path) / "hello.txt"
    transport = repo.transport
    initial = transport.read_worktree_snapshot(file.name)
    empty = WorktreeFile(b"", initial.mode)
    with pytest.raises(GitError, match="changed"):
        transport.replace_worktree_file(file.name, empty, None)
    with pytest.raises(GitError, match="changed"):
        transport.replace_worktree_file(file.name, None, empty)
    assert file.read_bytes() == initial.data
    transport.replace_worktree_file(file.name, initial, empty)
    assert file.read_bytes() == b""
    transport.replace_worktree_file(file.name, empty, None)
    assert not file.exists()
    with pytest.raises(GitError):
        transport.replace_worktree_file(file.name, initial, None)
    transport.replace_worktree_file(file.name, None, initial)
    assert file.read_bytes() == initial.data
    assert not list(Path(repo.path).glob(".git-py-*"))


def test_transport_refuses_unsafe_targets(repo):
    root = Path(repo.path)
    target = WorktreeFile(b"text", 0o600)
    config = (root / ".git/config").read_bytes()
    (root / "nested").mkdir()
    (root / "nested/.git").mkdir()
    for path in ("", "a/../outside", "/absolute", "a//b", "C:/file.txt", ".Git/config",
                 "nested", "nested/external", "git~1/config", "x\\.git\\config"):
        with pytest.raises(GitError):
            repo.transport.replace_worktree_file(path, None, target)
    assert (root / ".git/config").read_bytes() == config
    assert not (root / "nested/external").exists()


def test_truncated_ssh_input_does_not_replace_a_file(committed_repo, ssh_shell, monkeypatch):
    root = Path(committed_repo.path)
    transport = SshTransport(
        SshTarget("example.invalid"), committed_repo.path, control_master=False,
    )
    file = root / "hello.txt"
    initial = transport.read_worktree_snapshot(file.name)
    execute = transport._execute

    def truncate(argv, seconds, data):
        return execute(argv, seconds, data[:-1])

    monkeypatch.setattr(transport, "_execute", truncate)
    with pytest.raises(GitError, match="complete file"):
        transport.replace_worktree_file(file.name, initial, WorktreeFile(b"edited", initial.mode))
    assert file.read_bytes() == initial.data
    assert not list(root.glob(".git-py-*"))


def test_transport_refuses_symlink_and_temporary_replacement(repo):
    root = Path(repo.path)
    other = root.parent / "outside"
    other.mkdir()
    outside = other / "file"
    outside.write_bytes(b"real")
    paths = ["link/file"]
    if os.name == "nt":
        # A junction needs no elevated symlink privilege on Windows.
        import _winapi

        _winapi.CreateJunction(str(other), str(root / "link"))
    else:
        (root / "link").symlink_to(other, target_is_directory=True)
        (root / "direct").symlink_to(outside)
        paths.append("direct")
    for path in paths:
        with pytest.raises(GitError):
            repo.transport.replace_worktree_file(path, None, WorktreeFile(b"new", 0o600))
        with pytest.raises(GitError):
            delete_file_from_disk(repo, path)
    assert outside.read_bytes() == b"real"


def test_create_and_remove_gitignore_exact_path_with_special_characters(repo):
    root = Path(repo.path)
    file = root / "#! file [a].txt"
    file.write_bytes(b"new")
    other = root / "#! file a.txt"
    other.write_bytes(b"other")
    ignore = root / ".gitignore"
    snapshot = add_to_gitignore(repo, ignore_pattern(file.name))
    ignored = repo.transport.run(["check-ignore", "-z", "--stdin"],
                                 stdin_bytes=f"{file.name}\0{other.name}\0".encode())
    assert ignored.stdout == file.name.encode() + b"\0"
    snapshot.apply(repo, undo=True)
    assert not ignore.exists()
    snapshot.apply(repo, undo=False)
    assert ignore.read_text().strip() == ignore_pattern(file.name)
    with pytest.raises(GitError):
        add_to_gitignore(repo, "one\n!two")


def test_ignore_is_exact_and_stop_tracking_does_not_change_the_worktree(repo):
    root = Path(repo.path)
    path = "name [a].txt"
    file = root / path
    file.write_bytes(b"index")
    repo.transport.run(["--literal-pathspecs", "add", "--", path])
    file.write_bytes(b"worktree")
    with pytest.raises(GitError, match="ignored"):
        stop_tracking(repo, [path])
    ignore = root / ".gitignore"
    initial = b"first\r\nsecond"
    ignore.write_bytes(initial)
    pattern = ignore_pattern(path)
    snapshot = add_to_gitignore(repo, pattern)
    assert ignore.read_bytes() == initial + b"\r\n" + pattern.encode() + b"\r\n"
    assert add_to_gitignore(repo, pattern) is None
    tracking = stop_tracking(repo, [path])
    assert repo.transport.run(["ls-files", "-z", "--", "name*"]).stdout == b""
    assert file.read_bytes() == b"worktree"
    file.write_bytes(b"external")
    set_tracking(repo, tracking, tracked=True)
    assert repo.transport.run(["show", ":" + path]).stdout == b"index"
    assert file.read_bytes() == b"external"
    snapshot.apply(repo, undo=True)
    assert ignore.read_bytes() == initial
    with pytest.raises(GitError, match="ignored"):
        set_tracking(repo, tracking, tracked=False)
    ignore.write_bytes(b"other")
    with pytest.raises(GitError, match="changed"):
        snapshot.apply(repo, undo=False)
    assert ignore.read_bytes() == b"other"


def test_checked_discard_of_staged_plus_unstaged_and_deleted_files(repo):
    root = Path(repo.path)
    first, added = root / "hello.txt", root / "added.txt"
    original = first.read_bytes()
    first.write_bytes(b"staged")
    added.write_bytes(b"captured")
    repo.transport.run(["add", "--", first.name, added.name])
    first.write_bytes(b"worktree")
    added.write_bytes(b"draft")
    paths = (first.name, added.name)
    with pytest.raises(GitError, match="limit"):
        review_discard(repo, paths, max_backup_bytes=len(b"worktree"))
    review = review_discard(repo, paths)
    assert review.paths == paths and review.backup_bytes == len(b"worktreedraft")
    added.write_bytes(b"concurrent")
    with pytest.raises(GitError, match="changed"):
        discard_file(repo, paths, reviewed=review)
    assert added.read_bytes() == b"concurrent" and first.read_bytes() == b"worktree"
    added.write_bytes(b"draft")
    snapshot = discard_file(repo, paths, reviewed=review)
    assert first.read_bytes() == original and not added.exists()
    assert not repo.transport.run(["status", "--porcelain"]).stdout
    snapshot.apply(repo, undo=True)
    assert first.read_bytes() == b"worktree" and added.read_bytes() == b"draft"
    assert repo.transport.run(["show", ":hello.txt"]).stdout == b"staged"
    assert repo.transport.run(["show", ":added.txt"]).stdout == b"captured"
    snapshot.apply(repo, undo=False)
    assert not added.exists()
    first.unlink()
    deletion = discard_file(repo, first.name, max_backup_bytes=0)
    assert first.read_bytes() == original
    deletion.apply(repo, undo=True)
    assert not first.exists()


def test_discard_protects_hidden_replacement_and_deleted_intent_to_add(committed_repo):
    root = Path(committed_repo.path)
    git = LocalTransport(root)
    manager = RemoteRepositoryManager(git)
    manager.open()
    (root / ".gitignore").write_bytes(b"/hello.txt\n")
    git.run(["rm", "--cached", "hello.txt"])
    replacement = root / "hello.txt"
    replacement.write_bytes(b"ignored replacement")
    with pytest.raises(GitError, match="unlisted"):
        discard_file(manager, replacement.name)
    assert replacement.read_bytes() == b"ignored replacement"
    draft = root / "draft"
    draft.write_bytes(b"draft")
    git.run(["add", "--intent-to-add", draft.name])
    draft.unlink()
    before = git.run(["ls-files", "--stage"]).stdout
    with pytest.raises(GitError, match="intent-to-add"):
        discard_file(manager, draft.name)
    assert git.run(["ls-files", "--stage"]).stdout == before
    assert not draft.exists()


@pytest.mark.parametrize("algorithm", ["sha1", "sha256"])
def test_discard_all_skips_untracked_and_rolls_back_on_index_lock(algorithm, tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    git = LocalTransport(root)
    git.run(["init", "--object-format=" + algorithm, "-b", "main"])
    for filename in ("one", "two"):
        (root / filename).write_bytes(b"original")
    git.run(["add", "one", "two"])
    git.run(["-c", "user.name=Test", "-c", "user.email=t@example.org",
             "-c", "commit.gpgSign=false", "commit", "-m", "ok"])
    (root / "one").write_bytes(b"staged")
    git.run(["add", "one"])
    (root / "one").write_bytes(b"working")
    (root / "two").unlink()
    (root / "untracked").write_bytes(b"untouched")
    manager = RemoteRepositoryManager(git)
    manager.open()
    lock = root / ".git/index.lock"
    lock.write_bytes(b"locked")
    with pytest.raises(GitError):
        discard_changes(manager)
    assert lock.read_bytes() == b"locked"
    assert (root / "one").read_bytes() == b"working" and not (root / "two").exists()
    assert git.run(["show", ":one"]).stdout == b"staged"
    lock.unlink()
    snapshot = discard_changes(manager)
    assert (root / "one").read_bytes() == (root / "two").read_bytes() == b"original"
    assert (root / "untracked").read_bytes() == b"untouched"
    snapshot.apply(manager, undo=True)
    assert (root / "one").read_bytes() == b"working" and not (root / "two").exists()
    git.run(["add", "one"])
    with pytest.raises(GitError, match="index"):
        snapshot.apply(manager, undo=False)
    assert git.run(["show", ":one"]).stdout == b"working"


@pytest.mark.parametrize("marker", ["CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START", "sequencer"])
def test_new_operation_marker_blocks_file_write(tmp_git_repo, marker):
    git = LocalTransport(tmp_git_repo)
    manager = RemoteRepositoryManager(git)
    manager.open()
    path = tmp_git_repo / ".git" / marker
    if marker == "sequencer":
        path.mkdir()
    else:
        path.write_bytes(b"")
    with pytest.raises(GitError):
        add_to_gitignore(manager, "/ignored")
    assert not (tmp_git_repo / ".gitignore").exists()
