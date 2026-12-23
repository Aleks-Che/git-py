"""Read-only inventory of primary, linked, absent and replaced checkouts."""
import subprocess
from dataclasses import replace
from pathlib import Path

import pygit2
import pytest
from src.core import worktree_inventory
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import (
    common_git_dir,
    list_worktrees,
    read_worktree_diff,
    read_worktree_files,
    read_worktree_inventory,
    validate_worktree,
)
from src.core.worktree_status import read_other_worktree_changes


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args]).decode("utf-8").strip()


def _state(manager):
    admin = Path(manager.storage.path)
    return tuple((admin / name).read_bytes() for name in ("HEAD", "index"))


def test_clean_current_main_locked_and_available_branches(committed_repo, linked_worktree):
    root = Path(committed_repo.path)
    linked = Path(linked_worktree.path)
    _git(root, "branch", "свободная/ветка")
    _git(root, "worktree", "lock", "--reason", "Важная задача\nподробности", str(linked))
    states = _state(committed_repo), _state(linked_worktree)
    inventory = read_worktree_inventory(linked_worktree)
    assert inventory.common_dir == str(root / ".git") == common_git_dir(committed_repo)
    main, current = inventory.worktrees
    assert main.is_main and not main.is_current and main.clean and main.available
    assert current.is_current and not current.is_main and current.clean
    assert current.locked and current.lock_reason == "Важная задача\nподробности"
    assert current.root_id and current.git_dir_id and current.root_id != main.root_id
    assert current.git_dir == str(Path(linked_worktree.repo.path))
    assert current.sha == main.sha == str(committed_repo.repo.head.target)
    assert {branch.name: branch.path for branch in inventory.branches} == {
        "main": str(root), "свободная/ветка": None, "agents-ide/run/test-worktree": str(linked),
    }
    assert all(branch.sha == main.sha for branch in inventory.branches)
    assert read_worktree_files(linked_worktree, main) == ()
    assert states == (_state(committed_repo), _state(linked_worktree))


def test_staged_unstaged_untracked_binary_and_ignored_are_isolated(
    committed_repo, linked_worktree, monkeypatch,
):
    root = Path(linked_worktree.path)
    file = root / "hello.txt"
    file.write_bytes(b"selected\n")
    linked_worktree.stage_file(file.name)
    file.write_bytes(b"worktree only\n")
    name = "новый файл [1].txt"
    (root / name).write_bytes(b"untracked\n")
    (root / "image").write_bytes(b"\0binary")
    (Path(committed_repo.repo.path) / "info" / "exclude").write_bytes(b"cache/\n")
    (root / "cache").mkdir()
    (root / "cache" / "generated").write_bytes(b"preserve me")
    states = _state(committed_repo), _state(linked_worktree)
    sibling = read_other_worktree_changes(committed_repo)[0]
    monkeypatch.setenv("GIT_DIR", str(Path(committed_repo.repo.path)))
    monkeypatch.setenv("GIT_WORK_TREE", str(Path(committed_repo.path)))
    monkeypatch.setenv("GIT_INDEX_FILE", str(Path(committed_repo.repo.path) / "index"))
    main, info = list_worktrees(committed_repo)
    assert main.clean and not main.ignored
    assert info.dirty and info.ignored and info.count == sibling.count == 3
    files = read_worktree_files(committed_repo, info)
    assert files == read_worktree_files(committed_repo, sibling)
    assert {(f.path, f.staged, f.status) for f in files} == {
        ("hello.txt", True, "M"), ("hello.txt", False, "M"),
        (name, False, "?"), ("image", False, "?"),
    }
    patches = {
        (f.path, f.staged): read_worktree_diff(committed_repo, sibling, f) for f in files
    }
    staged = patches[("hello.txt", True)]
    assert "+selected" in staged and "-hello, world" in staged and "worktree only" not in staged
    assert "-selected" in patches[("hello.txt", False)]
    assert "+worktree only" in patches[("hello.txt", False)]
    assert "+untracked" in patches[(name, False)] and name in patches[(name, False)]
    assert "Binary" in patches[("image", False)]
    assert states == (_state(committed_repo), _state(linked_worktree))
    assert file.read_bytes() == b"worktree only\n"
    assert not (Path(linked_worktree.storage.path) / "index.lock").exists()


def test_ignored_only_is_not_safe_to_remove_and_fast_list_never_claims_clean(
    committed_repo, linked_worktree, monkeypatch,
):
    (Path(committed_repo.repo.path) / "info" / "exclude").write_bytes(b"build/\n")
    build = Path(linked_worktree.path) / "build"
    build.mkdir()
    for i in range(50):
        (build / f"part-{i}").write_bytes(b"data")
    main, info = list_worktrees(committed_repo, inspect_path=linked_worktree.path)
    assert main.available and main.count == -1 and not main.clean
    assert info.ignored and not info.dirty and not info.clean and info.count == 0
    assert not read_worktree_files(committed_repo, info)

    def forbidden(*args):
        raise AssertionError("Fast worktree metadata must not read status")

    monkeypatch.setattr(worktree_inventory, "_files", forbidden)
    assert all(row.count == -1 for row in list_worktrees(committed_repo, inspect=False))


def test_missing_prunable_and_unavailable_index_do_not_hide_other_worktrees(
    committed_repo, linked_worktree,
):
    path = Path(linked_worktree.path)
    admin = Path(linked_worktree.repo.path)
    reviewed = list_worktrees(committed_repo)[1]
    linked_worktree.close()
    (admin / "index").unlink()
    with pytest.raises(GitError, match="index"):
        validate_worktree(committed_repo, reviewed)
    main, unavailable = list_worktrees(committed_repo)
    assert main.clean and not unavailable.available and "index" in unavailable.error
    path.rename(path.with_name("moved away"))
    inventory = read_worktree_inventory(committed_repo)
    main, missing = inventory.worktrees
    assert missing.missing and missing.prunable and missing.prune_reason
    assert not missing.available and not missing.clean and main.clean
    assert any(branch.path == str(path) for branch in inventory.branches)
    assert admin.exists() and not path.exists()
    with pytest.raises(GitError):
        validate_worktree(committed_repo, missing)


@pytest.mark.parametrize("change", ["detach", "foreign", "subfolder", "recreate", "wrong-admin"])
def test_replaced_or_retargeted_checkout_rejected_before_open_and_preview(
    committed_repo, linked_worktree, change,
):
    path = Path(linked_worktree.path)
    (path / "hello.txt").write_bytes(b"working")
    info = list_worktrees(committed_repo)[1]
    sibling = read_other_worktree_changes(committed_repo)[0]
    file = read_worktree_files(committed_repo, info)[0]
    if change == "detach":
        linked_worktree.repo.set_head(linked_worktree.repo.head.target)
        assert list_worktrees(committed_repo)[1].detached
    elif change == "wrong-admin":
        (path / ".git").write_text(f"gitdir: {committed_repo.repo.path}\n", encoding="utf-8")
    else:
        linked_worktree.close()
        backup = path.with_name("original")
        path.rename(backup)
        if change == "foreign":
            pygit2.init_repository(str(path)).free()
        else:
            path.mkdir()
            if change == "recreate":
                (path / ".git").write_bytes((backup / ".git").read_bytes())
    with pytest.raises(GitError):
        validate_worktree(committed_repo, info)
    with pytest.raises(GitError):
        validate_worktree(committed_repo, sibling)
    with pytest.raises(GitError):
        read_worktree_files(committed_repo, info)
    with pytest.raises(GitError):
        read_worktree_diff(committed_repo, info, file)


def test_revalidate_after_read_and_refuse_arbitrary_paths(
    committed_repo, linked_worktree, monkeypatch,
):
    (Path(linked_worktree.path) / "visible").write_bytes(b"visible\n")
    info = list_worktrees(committed_repo)[1]
    file = read_worktree_files(committed_repo, info)[0]
    with pytest.raises(GitError):
        read_worktree_diff(committed_repo, info, replace(file, path="../outside"))
    original = worktree_inventory._run

    def read_then_retarget(*args, **kwargs):
        data = original(*args, **kwargs)
        if "diff" in args:
            linked_worktree.repo.set_head(linked_worktree.repo.head.target)
        return data

    monkeypatch.setattr(worktree_inventory, "_run", read_then_retarget)
    with pytest.raises(GitError, match="HEAD changed"):
        read_worktree_diff(committed_repo, info, file)


def test_sha256_unicode_worktree_from_linked_and_unborn(repo256, tmp_path_factory):
    manager = RepositoryManager(str(repo256))
    unborn, = list_worktrees(manager)
    assert unborn.branch == "main" and not unborn.sha and not unborn.detached
    (repo256 / "doc").write_bytes(b"root\n")
    _git(repo256, "add", "doc")
    _git(repo256, "commit", "-m", "root")
    path = tmp_path_factory.mktemp("дополнительная с пробелами")
    _git(repo256, "worktree", "add", "--detach", str(path))
    sibling = RepositoryManager(str(path))
    (repo256 / "doc").write_bytes(b"revised\n")
    main, linked = read_worktree_inventory(sibling).worktrees
    assert not main.is_current and main.dirty and main.is_main
    assert linked.is_current and linked.detached and linked.clean and len(linked.sha) == 64
    assert main.common_dir == linked.common_dir == common_git_dir(manager)
    file, = read_worktree_files(sibling, main)
    assert "+revised" in read_worktree_diff(sibling, main, file)


def test_status_limit_fails_closed_for_inspection(committed_repo, linked_worktree, monkeypatch):
    (Path(linked_worktree.path) / "extra").write_bytes(b"new")
    monkeypatch.setattr(worktree_inventory, "_MAX_CHANGES", 0)
    main, row = list_worktrees(committed_repo)
    assert main.clean and not row.clean and not row.available and "Too many" in row.error


def test_preview_does_not_run_external_clean_diff_or_textconv(committed_repo, linked_worktree):
    root = Path(linked_worktree.path)
    (root / ".gitattributes").write_bytes(b"hello.txt filter=probe diff=probe\n")
    (root / "hello.txt").write_bytes(b"modified content\n")
    for key in ("filter.probe.clean", "diff.probe.textconv", "diff.external"):
        _git(root, "config", key, "false")
    _git(root, "config", "filter.probe.required", "true")
    before = _state(linked_worktree)
    info = list_worktrees(committed_repo)[1]
    assert info.available and info.dirty
    files = read_worktree_files(committed_repo, info)
    file = next(item for item in files if item.path == "hello.txt")
    assert "+modified content" in read_worktree_diff(committed_repo, info, file)
    assert _state(linked_worktree) == before


def test_staged_deletion_then_recreated_file_and_operation_marker(
    committed_repo, linked_worktree,
):
    root = Path(linked_worktree.path)
    (Path(linked_worktree.repo.path) / "REVERT_HEAD").write_bytes(b"operation")
    info = list_worktrees(committed_repo)[1]
    assert info.operation == "revert" and not info.dirty and not info.clean
    _git(root, "rm", "--cached", "hello.txt")
    (root / "hello.txt").write_bytes(b"recreated file\n")
    info = list_worktrees(committed_repo)[1]
    files = read_worktree_files(committed_repo, info)
    assert info.count == 1 and len(files) == 2
    removed = next(f for f in files if f.staged)
    recreated = next(f for f in files if not f.staged)
    assert removed.status == "D" and recreated.status == "?"
    assert "-hello, world" in read_worktree_diff(committed_repo, info, removed)
    assert "+recreated file" in read_worktree_diff(committed_repo, info, recreated)
