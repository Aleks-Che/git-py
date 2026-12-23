"""Lossless local exports and safe delivery to a user-selected file."""
import os
import subprocess
from pathlib import Path

import pytest
from src.core import patches
from src.core.exceptions import GitError
from src.core.patches import PatchFileExistsError, export_patch, read_patch_file, save_patch_file
from src.core.repository import RepositoryManager


def _git(root, *args, data=b""):
    return subprocess.run(
        ["git", "-C", str(root), *args], input=data, capture_output=True, check=True,
    ).stdout


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_export_four_sources_without_touching_head_index_or_worktree(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    try:
        git("config", "diff.noprefix", "true")
        path = root / "one"
        path.write_bytes(b"stage\n")
        git("add", "one")
        path.write_bytes(b"local only\n")
        index = (root / ".git/index").read_bytes()
        head = git("rev-parse", "HEAD")
        staged = export_patch(repo, "staged")
        unstaged = export_patch(repo, "unstaged")
        assert b"-modify one\n+stage\n" in staged and b"local only" not in staged
        assert b"-stage\n+local only\n" in unstaged and b"modify one" not in unstaged
        assert staged.startswith(b"diff --git a/one b/one")
        assert export_patch(repo, "commit") == export_patch(repo, "compare", "HEAD^", head)
        first = git("rev-parse", "HEAD~3")
        empty = export_patch(repo, "commit", first)
        assert empty.count(b"new file mode") == 2
        assert empty == export_patch(repo, "compare", "", first)
        all_files = export_patch(repo, "compare", "", head)
        assert b"+modify two" in all_files and b"+modify one" in all_files
        assert git("rev-parse", "HEAD") == head
        assert (root / ".git/index").read_bytes() == index
        assert path.read_bytes() == b"local only\n"
    finally:
        repo.close()


def test_staged_on_unborn_and_raw_names_binaries_modes(tmp_git_repo, tmp_path):
    root = tmp_git_repo
    name = "данные [1].dat"
    content = b"\0\1\n" + bytes(range(256)) * 30
    (root / name).write_bytes(content)
    _git(root, "add", "--", name)
    _git(root, "update-index", "--chmod=+x", "--", name)
    repo = RepositoryManager(str(root))
    data = export_patch(repo, "staged")
    assert b"GIT binary patch" in data and b"100755" in data
    other = tmp_path / "other"
    _git(tmp_path, "init", "-b", "main", str(other))
    _git(other, "apply", "--cached", "-", data=data)
    assert _git(other, "show", f":{name}") == content
    repo.close()


def test_unabridged_export_with_rename_and_no_final_newline(committed_repo, tmp_path):
    root = Path(committed_repo.path)
    name = "длинный текст.txt"
    _git(root, "mv", "hello.txt", name)
    data = export_patch(committed_repo, "staged")
    assert b"rename from hello.txt" in data
    raw = b"abc" * 740_000 + "конец".encode()
    (root / name).write_bytes(raw)
    patch = export_patch(committed_repo, "unstaged")
    assert raw in patch and b"No newline at end of file" in patch
    dest = tmp_path / "полный патч.patch"
    save_patch_file(committed_repo, str(dest), patch)
    assert read_patch_file(str(dest)) == patch
    _git(root, "apply", "--cached", "-", data=patch)
    assert _git(root, "show", f":{name}") == raw


def test_reject_empty_and_unsafe_revisions(committed_repo):
    for source, a, b in (
        ("staged", "", ""), ("unstaged", "", ""), ("compare", "HEAD", "HEAD"),
        ("commit", "--help", ""), ("commit", "HEAD\n", ""), ("commit", "HEAD\0", ""),
        ("compare", "HEAD", ""), ("commit", "unknown", ""), ("other", "", ""),
    ):
        with pytest.raises(GitError):
            export_patch(committed_repo, source, a, b)


def test_confirmed_overwrite_rechecks_original_and_avoids_project_files(committed_repo, tmp_path):
    root = Path(committed_repo.path)
    data = export_patch(committed_repo, "commit", "HEAD")
    file = tmp_path / "existing.patch"
    file.write_bytes(b"user data")
    with pytest.raises(PatchFileExistsError) as old:
        save_patch_file(committed_repo, str(file), data)
    file.write_bytes(b"different user data")
    with pytest.raises(GitError, match="changed"):
        save_patch_file(committed_repo, str(file), data, overwrite=True,
                        expected_version=old.value.version)
    assert file.read_bytes() == b"different user data"
    with pytest.raises(PatchFileExistsError) as new:
        save_patch_file(committed_repo, str(file), data)
    save_patch_file(committed_repo, str(file), data, overwrite=True,
                    expected_version=new.value.version)
    assert file.read_bytes() == data
    for target in (root / "hello.txt", root / ".git/HEAD", root / ".git/new.patch", root):
        with pytest.raises(GitError):
            save_patch_file(committed_repo, str(target), data, overwrite=True)
    assert (root / "hello.txt").read_text() == "hello, world\n"


def test_failed_publish_preserves_file_and_cleans_temporary(committed_repo, tmp_path, monkeypatch):
    file = tmp_path / "output.patch"
    file.write_bytes(b"keep")

    def fail(*args):
        raise OSError("locked")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(GitError, match="locked"):
        save_patch_file(committed_repo, str(file), b"patch", overwrite=True)
    assert not list(tmp_path.glob(".git-py-*"))
    assert file.read_bytes() == b"keep"


def test_file_bounds_and_missing_input(committed_repo, tmp_path, monkeypatch):
    file = tmp_path / "input.patch"
    monkeypatch.setattr(patches, "MAX_PATCH_BYTES", 64)
    with pytest.raises(GitError):
        read_patch_file(str(file))
    for raw in (b"", b"x" * 65):
        file.write_bytes(raw)
        with pytest.raises(GitError):
            read_patch_file(str(file))
        with pytest.raises(GitError):
            save_patch_file(committed_repo, str(file), raw, overwrite=True)
    with pytest.raises(GitError):
        export_patch(committed_repo, "commit")
