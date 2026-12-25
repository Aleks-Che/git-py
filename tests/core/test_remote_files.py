"""Remote file views use real Git objects and an isolated local transport."""
from __future__ import annotations

import os
import subprocess

import pytest
from src.core.exceptions import GitError
from src.core.models import FileChange, FileContent, FileStatus
from src.core.remote.files import _changes
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import FILE_LIMIT, LocalTransport


@pytest.fixture
def history(tmp_path, request):
    repo = tmp_path / "Проект с пробелами"
    repo.mkdir()

    def git(*args, data=None, code=0):
        result = subprocess.run(
            ["git", "-c", "user.name=User", "-c", "user.email=user@example.org",
             "-c", "commit.gpgsign=false", "-C", str(repo), *args],
            input=data, capture_output=True, check=False,
        )
        assert result.returncode == code, result.stderr
        return result.stdout.strip().decode("utf-8")

    fmt = getattr(request, "param", "sha1")
    git("init", "--initial-branch=main", f"--object-format={fmt}")
    git("config", "core.autocrlf", "false")
    return repo, git


@pytest.mark.parametrize("history", ("sha1", "sha256"), indirect=True)
def test_root_literal_names_binary_rename_and_deletion(history):
    repo, git = history
    name = "Код [1].txt"
    raw = "первая\r\nвторая\r\n".encode()
    (repo / name).write_bytes(raw)
    (repo / "Код 1.txt").write_bytes(b"other\n")
    (repo / "binary").write_bytes(b"\0\xffdata")
    git("add", ".")
    git("commit", "-m", "root")
    root = git("rev-parse", "HEAD")
    git("mv", "--", name, "-renamed")
    git("commit", "-m", "move")
    moved = git("rev-parse", "HEAD")
    git("rm", "--", "-renamed")
    git("commit", "-m", "delete")
    with RemoteRepositoryManager(LocalTransport(repo)) as manager:
        manager.open()
        assert len(manager.get_commit_changes(root)) == 3
        assert all(c.status == FileStatus.NEW for c in manager.get_commit_changes(root))
        assert "Binary files" in manager.get_commit_diff_text(root)
        patch = manager.get_commit_file_diff_text(root, name)
        assert "первая\r\n" in patch and "other" not in patch
        assert manager.read_file_content(name, sha=root) == FileContent(raw)
        assert manager.read_file_content("binary", sha=root).data == b"\0\xffdata"
        assert manager.get_commit_changes(moved) == [FileChange("-renamed", FileStatus.RENAMED)]
        patch = manager.get_commit_file_diff_text(moved, "-renamed")
        assert f"rename from {name}" in patch and "rename to -renamed" in patch
        assert manager.get_commit_file_diff_text(moved, "binary") == ""
        assert manager.get_commit_changes("HEAD") == [FileChange("-renamed", FileStatus.DELETED)]
        assert manager.read_file_content("-renamed", sha="HEAD") == FileContent(raw, True)
        assert manager.head_contains_file("binary")
        assert not manager.head_contains_file("-renamed")


def test_double_wip_untracked_ignored_and_deleted_versions(history):
    repo, git = history
    tracked = repo / "work"
    tracked.write_bytes(b"base\n")
    (repo / ".gitignore").write_bytes(b"ignored\n")
    git("add", ".")
    git("commit", "-m", "base")
    tracked.write_bytes(b"index\r\n")
    git("add", "work")
    tracked.write_bytes(b"unstaged\n")
    new = "новый файл"
    (repo / new).write_bytes(b"a\r\nb")
    (repo / "bin").write_bytes(b"\0\xff")
    (repo / "ignored").write_bytes(b"secret")
    index = repo / ".git" / "index"
    snapshot = index.read_bytes()
    with RemoteRepositoryManager(LocalTransport(repo)) as manager:
        manager.open()
        assert manager.read_file_content("work", staged=True).data == b"index\r\n"
        assert manager.read_file_content("work").data == b"unstaged\n"
        staged = manager.get_workdir_file_diff_text("work", staged=True)
        unstaged = manager.get_workdir_file_diff_text("work")
        assert "-base\n+index\r\n" in staged and "unstaged" not in staged
        assert "-index\r\n+unstaged" in unstaged
        assert "-base\n+unstaged" in manager.get_workdir_diff_text()
        assert manager.read_file_content(new).data == b"a\r\nb"
        assert "+a\r\n+b\n\\ No newline" in manager.get_workdir_file_diff_text(new)
        assert "Binary files" in manager.get_workdir_file_diff_text("bin")
        assert manager.get_workdir_file_diff_text("ignored") == ""
        assert manager.get_workdir_file_diff_text(new, staged=True) == ""
        assert index.read_bytes() == snapshot
        tracked.unlink()
        assert manager.read_file_content("work") == FileContent(b"index\r\n", True)
        assert "-index\r\n" in manager.get_workdir_file_diff_text("work")
        git("add", "-u")
        assert manager.read_file_content("work", staged=True) == FileContent(b"base\n", True)
        assert "-base\n" in manager.get_workdir_file_diff_text("work", staged=True)


def test_staged_file_replaced_by_directory_has_only_deletion_patch(history):
    root, git = history
    file = root / "file [1]"
    file.write_bytes(b"before\n")
    git("add", ".")
    git("commit", "-m", "file")
    file.unlink()
    file.mkdir()
    (file / "other").write_bytes(b"unrelated\n")
    git("add", "-A")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        patch = repo.get_workdir_file_diff_text(file.name, staged=True)
        assert "-before\n" in patch and "unrelated" not in patch
        assert repo.read_file_content(file.name, staged=True) == FileContent(b"before\n", True)


def test_first_parent_in_merge_stash_and_file_views(history):
    repo, git = history
    (repo / "file").write_bytes(b"base\n")
    git("add", ".")
    git("commit", "-m", "root")
    git("checkout", "-b", "side")
    (repo / "file").write_bytes(b"side\n")
    git("commit", "-am", "side edit")
    git("checkout", "main")
    (repo / "main").write_bytes(b"main\n")
    git("add", ".")
    git("commit", "-m", "main edit")
    git("merge", "--no-ff", "side", "-m", "merge")
    (repo / "file").write_bytes(b"stashed\n")
    git("stash", "push", "-m", "stash")
    stash = git("rev-parse", "refs/stash")
    with RemoteRepositoryManager(LocalTransport(repo)) as manager:
        manager.open()
        for revision, expected in (("HEAD", "-base\n+side"), (stash, "-side\n+stashed")):
            assert manager.get_commit_changes(revision) == [FileChange("file", FileStatus.MODIFIED)]
            assert expected in manager.get_commit_file_diff_text(revision, "file")
            assert expected in manager.get_commit_diff_text(revision, context_lines=0)
        assert manager.get_stash_diff_text(stash) == manager.get_commit_diff_text(stash)


def test_unborn_staged_changes_and_unmerged_paths(history):
    repo, git = history
    path = repo / "file"
    path.write_bytes(b"root\n")
    git("add", ".")
    with RemoteRepositoryManager(LocalTransport(repo)) as manager:
        manager.open()
        assert not manager.head_contains_file("file")
        assert manager.get_workdir_diff_text() == ""
        assert "+root" in manager.get_workdir_file_diff_text("file", staged=True)
        assert manager.read_file_content("file", staged=True) == FileContent(b"root\n")
        git("commit", "-m", "root")
        git("checkout", "-b", "other")
        path.write_bytes(b"other\n")
        git("commit", "-am", "other")
        git("checkout", "main")
        path.write_bytes(b"main\n")
        git("commit", "-am", "main")
        git("merge", "other", code=1)
        manager.refresh()
        patch = manager.get_workdir_file_diff_text("file")
        assert "@@@" not in patch and "+<<<<<<<" in patch and "+other" in patch
        assert manager.read_file_content("file").data == path.read_bytes()
        with pytest.raises(GitError):
            manager.read_file_content("file", staged=True)


def test_unsafe_paths_symlink_objects_and_limits(history):
    repo, git = history
    oid = git("hash-object", "-w", "--stdin", data=b"../outside")
    git("update-index", "--add", "--cacheinfo", f"120000,{oid},link")
    git("commit", "-m", "link")
    large = repo / "large"
    with large.open("wb") as stream:
        stream.truncate(FILE_LIMIT + 1)
    git("add", "large")
    with RemoteRepositoryManager(LocalTransport(repo)) as manager:
        manager.open()
        for bad in ("", ".", "../file", "a//b", "a/../b", "/tmp/file", "C:/file",
                    ".git/config", "folder/.GiT/config", r"..\file", "x\0y"):
            for operation in (manager.read_file_content, manager.head_contains_file,
                              manager.get_workdir_file_diff_text):
                with pytest.raises(GitError):
                    operation(bad)
        for version in ({"sha": "HEAD"}, {"staged": True}):
            with pytest.raises(GitError, match="symbolic link"):
                manager.read_file_content("link", **version)
        for staged in (False, True):
            with pytest.raises(GitError, match="16 MiB"):
                manager.read_file_content("large", staged=staged)
        manager.close()
        with pytest.raises(GitError):
            manager.read_file_content("large")


def test_worktree_symlink_and_symlinked_parent_are_never_followed(history):
    repo, _ = history
    outside = repo.parent / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"private")
    paths = ["dir/file"]
    try:
        os.symlink(outside / "file", repo / "leaf")
        os.symlink(outside, repo / "dir", target_is_directory=True)
        paths.append("leaf")
    except OSError:
        # Windows without Developer Mode supports directory junctions.
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(outside), str(repo / "dir"))
    with RemoteRepositoryManager(LocalTransport(repo)) as manager:
        manager.open()
        for path in paths:
            with pytest.raises(GitError):
                manager.read_file_content(path)
            try:
                assert "private" not in manager.get_workdir_file_diff_text(path)
            except GitError:
                pass


def test_autocrlf_and_staged_rename(history):
    repo, git = history
    git("config", "core.autocrlf", "true")
    (repo / "old").write_bytes(b"one\r\ntwo\r\n")
    git("add", "old")
    git("commit", "-m", "root")
    git("mv", "old", "new")
    with RemoteRepositoryManager(LocalTransport(repo)) as manager:
        manager.open()
        assert manager.read_file_content("new").data == b"one\r\ntwo\r\n"
        assert manager.read_file_content("new", staged=True).data == b"one\ntwo\n"
        assert manager.get_workdir_file_diff_text("new") == ""
        for path in ("old", "new"):
            patch = manager.get_workdir_file_diff_text(path, staged=True)
            assert "rename from old\nrename to new" in patch


@pytest.mark.parametrize("data", [b"R100\0a\0", b"M\0a", b"???\0x\0", b"M\0\xff\0",
                                  b"R999\0a\0b\0", b"Aother\0a\0"])
def test_invalid_file_lists_are_errors(data):
    with pytest.raises(GitError):
        _changes(data)
