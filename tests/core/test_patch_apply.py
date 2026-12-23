"""Plain patch checking, publication and restoration against real temporary repositories."""
import os
from pathlib import Path

import pytest
from src.core import patch_apply
from src.core.exceptions import GitError
from src.core.patch_apply import apply_patch, check_patch, restore_patch
from src.core.patch_paths import patch_paths
from src.core.patches import export_patch
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git


def _run(repo, *args):
    return _git(repo.path, ["-c", "user.name=Tester", "-c", "user.email=t@example.org",
                            "-c", "commit.gpgSign=false", *args])


def _new(name="new.txt"):
    return (f"diff --git a/{name} b/{name}\nnew file mode 100644\n"
            f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1 @@\n+new\n").encode()


def _change(name="old.txt"):
    return (f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-old\n+new\n").encode()


def _index(repo):
    return Path(repo.storage.path) / "index"


@pytest.fixture(params=["sha1", "sha256"])
def repo(request, tmp_path):
    path = tmp_path / "Тестовый репозиторий"
    _git(str(tmp_path), ["init", f"--object-format={request.param}", "-b", "main", str(path)])
    manager = RepositoryManager(str(path))
    try:
        _run(manager, "config", "core.autocrlf", "false")
        (path / "text.txt").write_bytes(b"first\nold\nlast")
        _run(manager, "add", ".")
        _run(manager, "commit", "-m", "base")
        yield manager
    finally:
        manager.close()


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_staged_roundtrip_with_unicode_and_no_final_lf(repo, target):
    root = Path(repo.path)
    text = root / "text.txt"
    new = root / "новый каталог" / "файл [1].txt"
    new.parent.mkdir()
    new.write_bytes("добавлен\n".encode())
    text.write_bytes(b"first\nchanged\nlast")
    _run(repo, "add", ".")
    patch = export_patch(repo, "staged")
    _run(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", ".")
    index = Path(repo.storage.path) / "index"
    original = index.read_bytes()
    check = check_patch(repo, patch, target)
    assert set(check.paths) == {"text.txt", "новый каталог/файл [1].txt"}
    assert index.read_bytes() == original and not new.exists()
    snapshot = apply_patch(repo, patch, check)

    def applied():
        if target == "index":
            assert _run(repo, "show", ":text.txt") == b"first\nchanged\nlast"
            assert _run(repo, "show", ":новый каталог/файл [1].txt") == "добавлен\n".encode()
            assert not new.exists() and text.read_bytes() == b"first\nold\nlast"
        else:
            assert text.read_bytes() == b"first\nchanged\nlast"
            assert new.read_bytes() == "добавлен\n".encode()
            assert index.read_bytes() == original

    applied()
    restore_patch(repo, snapshot, undo=True)
    assert not new.exists() and text.read_bytes() == b"first\nold\nlast"
    assert not _run(repo, "status", "--porcelain")
    restore_patch(repo, snapshot, undo=False)
    applied()


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_rename_and_delete_roundtrip(committed_repo, target):
    repo = committed_repo
    root = Path(repo.path)
    original = (root / "hello.txt").read_bytes()
    (root / "obsolete").write_bytes(b"obsolete")
    _run(repo, "add", ".")
    _run(repo, "commit", "-m", "obsolete")
    _run(repo, "mv", "hello.txt", "новое имя.txt")
    _run(repo, "rm", "obsolete")
    patch = export_patch(repo, "staged")
    assert b"rename from " in patch
    _run(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", ".")
    check = check_patch(repo, patch, target)
    assert set(check.paths) == {"hello.txt", "obsolete", "новое имя.txt"}
    snapshot = apply_patch(repo, patch, check)

    def applied():
        if target == "index":
            assert _run(repo, "ls-files", "-z") == "новое имя.txt\0".encode()
            assert (root / "hello.txt").read_bytes() == original
        else:
            assert not (root / "hello.txt").exists()
            assert not (root / "obsolete").exists()
            assert (root / "новое имя.txt").read_bytes() == original

    applied()
    restore_patch(repo, snapshot, undo=True)
    assert not _run(repo, "status", "--porcelain")
    restore_patch(repo, snapshot, undo=False)
    applied()


def test_executable_bit_in_index(committed_repo):
    repo = committed_repo
    patch = b"diff --git a/hello.txt b/hello.txt\nold mode 100644\nnew mode 100755\n"
    if os.name == "nt":
        with pytest.raises(GitError, match="executable"):
            check_patch(repo, patch, "worktree")
    snapshot = apply_patch(repo, patch, check_patch(repo, patch, "index"))
    assert _run(repo, "ls-files", "-s").startswith(b"100755")
    restore_patch(repo, snapshot, undo=True)
    assert _run(repo, "ls-files", "-s").startswith(b"100644")


@pytest.mark.parametrize("autocrlf", [True, False])
def test_crlf_normalized_in_git_and_preserved_on_disk(committed_repo, autocrlf):
    repo = committed_repo
    root = Path(repo.path)
    if autocrlf:
        _run(repo, "config", "core.autocrlf", "true")
    else:
        (root / ".gitattributes").write_bytes(b"*.txt text eol=crlf\n")
    text = root / "old.txt"
    text.write_bytes(b"old\r\n")
    _run(repo, "add", "old.txt")
    patch = _change() + _new()
    snapshot = apply_patch(repo, patch, check_patch(repo, patch, "worktree"))
    assert text.read_bytes() == b"new\r\n"
    assert (root / "new.txt").read_bytes() == b"new\r\n"
    assert _run(repo, "show", ":old.txt") == b"old\n"
    restore_patch(repo, snapshot, undo=True)
    assert text.read_bytes() == b"old\r\n"
    assert not (root / "new.txt").exists()


@pytest.mark.parametrize("name", [
    "../other", "x/../../file", "/absolute", "C:/outside", "x\\file", ".git/config",
    "git~1/hooks/pre-commit", "nested/.GiT/config", "AUX.txt", "x:stream", "name.",
])
def test_unsafe_paths_refused(name):
    with pytest.raises(GitError):
        patch_paths(_new(name))


@pytest.mark.parametrize("patch", [
    b"--- /absolute\n+++ /absolute\n@@ -1 +1 @@\n-old\n+new\n",
    b"diff --git a/file b/file\nGIT binary patch\nliteral 0\n",
    _new().replace(b"100644", b"120000"),
    _new().replace(b"100644", b"160000"),
    b"diff --git a/old b/new\ncopy from old\ncopy to new\n",
    b"\x00", b"", _new() + _new(), _new("name") + _new("NAME"),
    _new("parent") + _new("parent/file"),
])
def test_unsupported_patches_rejected(patch):
    with pytest.raises(GitError):
        patch_paths(patch)


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_untracked_files_and_invalid_second_hunk_block_entire_patch(committed_repo, target):
    repo = committed_repo
    root = Path(repo.path)
    original = _index(repo).read_bytes()
    (root / "existing").write_bytes(b"local")
    (root / "nested" / ".git").mkdir(parents=True)
    for second in (_new("existing"), _new("nested/file"), _change("hello.txt")):
        with pytest.raises(GitError):
            check_patch(repo, _new() + second, target)
    assert (root / "existing").read_bytes() == b"local"
    assert not (root / "new.txt").exists()
    assert _index(repo).read_bytes() == original


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_payload_head_and_index_must_still_match_preview(committed_repo, target):
    repo = committed_repo
    root = Path(repo.path)
    patch = _new()
    check = check_patch(repo, patch, target)
    with pytest.raises(GitError):
        apply_patch(repo, _new("different"), check)
    repo.repo.create_branch("other", repo.repo.head.peel())
    repo.repo.set_head("refs/heads/other")
    with pytest.raises(GitError):
        apply_patch(repo, patch, check)
    repo.repo.set_head("refs/heads/main")
    (root / "unrelated").write_bytes(b"local")
    _run(repo, "add", "unrelated")
    with pytest.raises(GitError):
        apply_patch(repo, patch, check)
    assert not (root / "new.txt").exists()
    assert _run(repo, "diff", "--cached", "--name-only") == b"unrelated\n"
    assert not _index(repo).with_suffix(".lock").exists()


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_restore_preserves_unrelated_staging_and_rejects_later_edits(committed_repo, target):
    repo = committed_repo
    root = Path(repo.path)
    patch = _new()
    snapshot = apply_patch(repo, patch, check_patch(repo, patch, target))
    (root / "unrelated").write_bytes(b"staged")
    _run(repo, "add", "unrelated")
    (root / "unrelated").write_bytes(b"local")
    restore_patch(repo, snapshot, undo=True)
    restore_patch(repo, snapshot, undo=False)
    assert _run(repo, "show", ":unrelated") == b"staged"
    assert (root / "unrelated").read_bytes() == b"local"
    (root / "new.txt").write_bytes(b"later")
    with pytest.raises(GitError):
        restore_patch(repo, snapshot, undo=True)
    assert (root / "new.txt").read_bytes() == b"later"


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_index_lock_or_publication_failure_no_partial_result(committed_repo, monkeypatch, target):
    repo = committed_repo
    root = Path(repo.path)
    patch = _new("one") + _new("dir/two")
    index = _index(repo)
    original = index.read_bytes()
    check = check_patch(repo, patch, target)
    lock = index.with_suffix(".lock")
    lock.write_bytes(b"another writer")
    with pytest.raises(GitError):
        apply_patch(repo, patch, check)
    assert lock.read_bytes() == b"another writer"
    lock.unlink()
    if target == "index":
        replace = os.replace

        def fail_replace(source, dest):
            if dest == index:
                raise PermissionError("locked")
            return replace(source, dest)

        monkeypatch.setattr(os, "replace", fail_replace)
    else:
        publish = patch_apply._publish

        def fail_publish(source, dest, **kwargs):
            if dest.name == "two":
                raise PermissionError("locked")
            return publish(source, dest, **kwargs)

        monkeypatch.setattr(patch_apply, "_publish", fail_publish)
    with pytest.raises(GitError, match="locked"):
        apply_patch(repo, patch, check)
    assert index.read_bytes() == original
    assert not lock.exists()
    assert not (root / "one").exists()
    assert not (root / "dir").exists()


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_unborn_repository_and_newly_created_file_blocks_redo(tmp_git_repo, target):
    repo = RepositoryManager(str(tmp_git_repo))
    try:
        patch = _new()
        snapshot = apply_patch(repo, patch, check_patch(repo, patch, target))
        restore_patch(repo, snapshot, undo=True)
        assert not _run(repo, "ls-files")
        assert repo.head_info()[0] is None
        name = tmp_git_repo / "new.txt"
        name.write_bytes(b"created after undo")
        with pytest.raises(GitError):
            restore_patch(repo, snapshot, undo=False)
        assert name.read_bytes() == b"created after undo"
    finally:
        repo.close()


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_linked_detached_checkout_uses_private_index(committed_repo, linked_worktree, target):
    repo = linked_worktree
    _run(repo, "checkout", "--detach")
    original = _index(committed_repo).read_bytes()
    patch = _new()
    snapshot = apply_patch(repo, patch, check_patch(repo, patch, target))
    assert _index(committed_repo).read_bytes() == original
    assert not (Path(committed_repo.path) / "new.txt").exists()
    restore_patch(repo, snapshot, undo=True)
    assert not _run(repo, "status", "--porcelain")


def test_special_entries_and_hardlinks_are_not_rewritten(committed_repo):
    repo = committed_repo
    root = Path(repo.path)
    file = root / "old.txt"
    file.write_bytes(b"old\n")
    _run(repo, "add", "-N", "old.txt")
    with pytest.raises(GitError, match="special index"):
        check_patch(repo, _change(), "worktree")
    _run(repo, "add", "old.txt")
    _run(repo, "update-index", "--skip-worktree", "old.txt")
    with pytest.raises(GitError, match="special index"):
        check_patch(repo, _change(), "index")
    _run(repo, "update-index", "--no-skip-worktree", "old.txt")
    external = root.parent / "other"
    os.link(file, external)
    with pytest.raises(GitError, match="regular file"):
        check_patch(repo, _change(), "worktree")
    assert external.read_bytes() == b"old\n"


def test_linked_path_retargeted_after_check_is_refused(linked_worktree, committed_repo):
    repo = linked_worktree
    pointer = Path(repo.path) / ".git"
    original = pointer.read_bytes()
    patch = _new()
    check = check_patch(repo, patch, "index")
    try:
        pointer.write_bytes(f"gitdir: {committed_repo.storage.path}\n".encode())
        with pytest.raises(GitError):
            apply_patch(repo, patch, check)
    finally:
        pointer.write_bytes(original)
    assert not _run(repo, "status", "--porcelain")
    assert not _run(committed_repo, "status", "--porcelain")


def test_custom_driver_and_post_index_hook_are_not_run(committed_repo):
    repo = committed_repo
    root = Path(repo.path)
    hooks = root / "hooks"
    hooks.mkdir()
    hook = hooks / "post-index-change"
    hook.write_bytes(b"#!/bin/sh\necho hook > marker\n")
    hook.chmod(0o755)
    _run(repo, "config", "core.hooksPath", str(hooks))
    _run(repo, "config", "filter.custom.clean", "echo driver > marker")
    (root / ".gitattributes").write_bytes(b"new.txt filter=custom\n")
    patch = _new()
    with pytest.raises(GitError, match="filter"):
        check_patch(repo, patch, "worktree")
    snapshot = apply_patch(repo, patch, check_patch(repo, patch, "index"))
    assert _run(repo, "show", ":new.txt") == b"new\n"
    restore_patch(repo, snapshot, undo=True)
    assert not (root / "marker").exists()


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_unverified_result_is_rolled_back(committed_repo, monkeypatch, target):
    repo = committed_repo
    root = Path(repo.path)
    text = root / "old.txt"
    text.write_bytes(b"old\n")
    _run(repo, "add", ".")
    patch = _change() + _new("dir/new")
    check = check_patch(repo, patch, target)
    original = _index(repo).read_bytes()
    verify = patch_apply._verify

    def fail_after_write(manager, preview, expected):
        result = verify(manager, preview, expected)
        if expected.key == check.after:
            raise GitError("verification failed")
        return result

    monkeypatch.setattr(patch_apply, "_verify", fail_after_write)
    with pytest.raises(GitError, match="verification failed"):
        apply_patch(repo, patch, check)
    assert _index(repo).read_bytes() == original
    assert not _index(repo).with_suffix(".lock").exists()
    assert not (root / "dir").exists()
    assert text.read_bytes() == b"old\n"
