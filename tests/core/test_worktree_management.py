"""Reversible worktree operations only touch checkouts in temporary repositories."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from src.core import worktree_operations as operations
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git
from src.core.worktree_inventory import list_worktrees
from src.core.worktree_operations import (
    add_worktree,
    common_worktree_lock,
    lock_worktree,
    remove_worktree,
    unlock_worktree,
)


@pytest.mark.parametrize("branch", ["feature/task", None])
def test_add_lock_unlock_and_remove(committed_repo, tmp_path, branch):
    repo = committed_repo
    sha = str(repo.repo.head.target)
    if branch:
        repo.repo.create_branch(branch, repo.repo.head.peel())
    target = tmp_path / "новая папка [1]"
    entry = add_worktree(repo, str(target), branch, sha)
    assert entry.clean and not entry.locked and entry.branch == branch and entry.sha == sha
    assert (target / "hello.txt").read_bytes() == repo.repo.head.peel().tree["hello.txt"].data
    locked = lock_worktree(repo, entry, "внешний диск")
    assert locked.locked and locked.lock_reason == "внешний диск"
    with pytest.raises(GitError):
        remove_worktree(repo, locked)
    unlocked = unlock_worktree(repo, locked)
    remove_worktree(repo, unlocked)
    assert not target.exists()
    assert len(list_worktrees(repo)) == 1
    if branch:
        assert repo.repo.branches.local[branch].target == repo.repo.head.target


def test_main_current_and_common_lock(committed_repo, linked_worktree):
    main, linked = list_worktrees(linked_worktree)
    assert main.is_main and linked.is_current
    assert common_worktree_lock(committed_repo) is common_worktree_lock(linked_worktree)
    for row in (main, linked):
        with pytest.raises(GitError):
            remove_worktree(linked_worktree, row)
    with pytest.raises(GitError):
        lock_worktree(linked_worktree, main)
    assert Path(main.path, "hello.txt").exists()
    assert Path(linked.path, "hello.txt").exists()


def test_common_lock_excludes_writer_from_another_checkout(committed_repo, linked_worktree):
    def try_write(path):
        manager = RepositoryManager(path)
        try:
            lock = common_worktree_lock(manager)
            if not lock.acquire(blocking=False):
                return False
            lock.release()
            return True
        finally:
            manager.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with common_worktree_lock(committed_repo):
            assert not pool.submit(try_write, linked_worktree.path).result(timeout=5)
        assert pool.submit(try_write, linked_worktree.path).result(timeout=5)


def test_crlf_checkout_spanning_read_chunks(committed_repo, tmp_path):
    repo = committed_repo.repo
    repo.config["core.autocrlf"] = True
    content = b"x" * (256 * 1024 - 1) + b"\nend\n"
    (Path(repo.workdir) / "hello.txt").write_bytes(content)
    repo.index.add("hello.txt")
    repo.index.write()
    sig = repo.head.peel().author
    sha = repo.create_commit("HEAD", sig, sig, "large", repo.index.write_tree(), [repo.head.target])
    entry = add_worktree(committed_repo, str(tmp_path / "large"), None, str(sha))
    assert Path(entry.path, "hello.txt").read_bytes() == content.replace(b"\n", b"\r\n")
    remove_worktree(committed_repo, entry)
    assert not Path(entry.path).exists()


def test_removal_rejects_intervening_checkout(committed_repo, linked_worktree):
    entry = list_worktrees(committed_repo)[1]
    linked_worktree.repo.set_head(linked_worktree.repo.head.target)
    with pytest.raises(GitError, match="changed"):
        remove_worktree(committed_repo, entry)
    assert Path(entry.path, "hello.txt").exists()


def test_ignored_file_appearing_during_scan_is_preserved(
    committed_repo, linked_worktree, monkeypatch,
):
    entry = list_worktrees(committed_repo)[1]
    linked_worktree.close()
    exclude = Path(entry.common_dir, "info", "exclude")
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_bytes(b"backup\n")
    target = Path(entry.path, "backup")
    check = operations._check_files

    def race(row):
        check(row)
        target.write_bytes(b"saved while scanning")

    monkeypatch.setattr(operations, "_check_files", race)
    with pytest.raises(GitError, match="changed"):
        remove_worktree(committed_repo, entry)
    assert target.read_bytes() == b"saved while scanning"


@pytest.mark.parametrize("kind", [
    "tracked", "staged", "untracked", "ignored", "empty-directory", "local-config",
    "index-lock", "assume-unchanged", "skip-worktree", "submodule", "missing", "replaced",
    "operation", "admin-module", "foreign", "locked",
])
def test_refuse_removal_after_external_change(committed_repo, linked_worktree, kind):
    repo = committed_repo
    entry = list_worktrees(repo)[1]
    root = Path(entry.path)
    target = root / "hello.txt"
    admin = Path(entry.git_dir)
    linked_worktree.close()
    if kind in ("tracked", "staged", "untracked", "ignored"):
        if kind in ("untracked", "ignored"):
            target = root / "scratch.txt"
        if kind == "ignored":
            exclude = Path(entry.common_dir, "info", "exclude")
            exclude.parent.mkdir(exist_ok=True)
            exclude.write_bytes(b"scratch.txt\n")
        target.write_bytes(b"local")
        if kind == "staged":
            _git(entry.path, ["add", "hello.txt"])
    elif kind == "empty-directory":
        (root / "empty").mkdir()
    elif kind == "local-config":
        (admin / "config.worktree").write_bytes(b"# local\n")
    elif kind == "index-lock":
        (admin / "index.lock").write_bytes(b"writer")
    elif kind == "operation":
        (admin / "CHERRY_PICK_HEAD").write_bytes(entry.sha.encode() + b"\n")
    elif kind == "admin-module":
        (admin / "modules").mkdir()
        (admin / "modules" / "data").write_bytes(b"local")
    elif kind in ("assume-unchanged", "skip-worktree"):
        _git(entry.path, ["update-index", "--" + kind, "hello.txt"])
        target.write_bytes(b"hidden edits")
    elif kind == "submodule":
        _git(entry.path, ["update-index", "--add", "--cacheinfo", f"160000,{entry.sha},module"])
    elif kind in ("missing", "replaced", "foreign"):
        saved = root.with_name("original")
        root.rename(saved)
        if kind == "missing":
            target = saved / "hello.txt"
        else:
            root.mkdir()
            target.write_bytes((saved / "hello.txt").read_bytes())
            if kind == "replaced":
                # Even copied, valid .git pointers must not authorize another directory.
                (root / ".git").write_bytes((saved / ".git").read_bytes())
    elif kind == "locked":
        lock_worktree(repo, entry, "remote volume")
    before = target.read_bytes()
    with pytest.raises(GitError):
        remove_worktree(repo, entry)
    assert admin.is_dir() and target.read_bytes() == before


def test_remove_existing_pygit_checkout_after_closing_it(committed_repo, linked_worktree):
    entry = list_worktrees(committed_repo)[1]
    linked_worktree.close()
    remove_worktree(committed_repo, entry)
    assert not Path(entry.path).exists()
    assert not Path(entry.git_dir).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows delete sharing")
def test_open_windows_handle_blocks_before_any_file_is_removed(committed_repo, linked_worktree):
    entry = list_worktrees(committed_repo)[1]
    linked_worktree.close()
    target = Path(entry.path) / "hello.txt"
    with target.open("rb"):
        with pytest.raises(GitError, match="Close files"):
            remove_worktree(committed_repo, entry)
    assert target.exists() and (target.parent / ".git").exists()
    assert Path(entry.git_dir, "index").exists()


@pytest.mark.parametrize("kind", [
    "same", "other", "missing-branch", "stale", "existing-path", "nested", "short",
])
def test_add_refuses_occupied_branch_or_changed_target(
    committed_repo, linked_worktree, tmp_path, kind,
):
    repo = committed_repo
    sha = str(repo.repo.head.target)
    branch = None
    target = tmp_path / "proposed"
    if kind == "same":
        branch = "main"
    elif kind == "other":
        branch = linked_worktree.repo.head.shorthand
    elif kind == "missing-branch":
        branch = "unknown"
    elif kind == "stale":
        repo.repo.create_branch("moved", repo.repo.head.peel().parents[0])
        branch = "moved"
    elif kind == "existing-path":
        target.mkdir()
    elif kind == "nested":
        target = Path(repo.path) / "nested"
    elif kind == "short":
        sha = sha[:8]
    with pytest.raises(GitError):
        add_worktree(repo, str(target), branch, sha)
    assert target.exists() == (kind == "existing-path")
    assert len(list_worktrees(repo, inspect=False)) == 2
    assert repo.repo.branches.local.get("unknown") is None


@pytest.mark.parametrize("after", ["before-checkout", "clean", "dirty"])
def test_failure_rolls_back_only_the_clean_checkout_we_created(
    committed_repo, tmp_path, after, monkeypatch,
):
    repo = committed_repo
    target = tmp_path / "new"
    sha = str(repo.repo.head.target)

    def failing_hook(cwd, args, **kwargs):
        if "add" in args:
            if after != "before-checkout":
                _git(cwd, args, **kwargs)
                if after == "dirty":
                    (target / "new.txt").write_bytes(b"must survive")
            raise GitError("checkout failed")
        return _git(cwd, args, **kwargs)

    monkeypatch.setattr(operations, "_git", failing_hook)
    with pytest.raises(GitError, match="checkout failed"):
        add_worktree(repo, str(target), None, sha)
    rows = list_worktrees(repo, inspect=False)
    if after == "dirty":
        assert len(rows) == 2 and not rows[1].locked
        assert (target / "new.txt").read_bytes() == b"must survive"
    else:
        assert len(rows) == 1 and not target.exists()


def test_sha256_checkout_roundtrip(tmp_path):
    root = tmp_path / "sha256"
    _git(str(tmp_path), ["init", "--object-format=sha256", "--initial-branch=main", str(root)])
    (root / "demo").write_bytes(b"data\n")
    _git(str(root), ["add", "demo"])
    _git(str(root), ["-c", "user.name=Test", "-c", "user.email=t@example.org",
                     "commit", "-m", "init"])
    repo = RepositoryManager(str(root))
    try:
        sha = repo.head_info()[0]
        assert len(sha) == 64
        entry = add_worktree(repo, str(tmp_path / "another"), None, sha)
        assert entry.sha == sha and entry.detached
        remove_worktree(repo, entry)
    finally:
        repo.close()
