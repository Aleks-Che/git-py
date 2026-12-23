"""Local first-level submodule inventory against real, disposable repositories."""
import os
import subprocess
from pathlib import Path

import pytest
from src.core import submodule_operations
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.submodule_inventory_git import LocalGit
from src.core.submodules import display_url, read_submodules, validate_submodule

PATH = "deps/lib"


@pytest.fixture
def parent(submodule_history, monkeypatch):
    root, git, bare, first, second = submodule_history
    monkeypatch.setattr(submodule_operations, "_ALLOW_FILE_TRANSPORT", True)
    repo = RepositoryManager(str(root))
    try:
        yield repo, root, git, bare, first, second
    finally:
        repo.close()


def _update(git):
    git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", PATH)


def _one(repo):
    item, = read_submodules(repo)
    return item


@pytest.mark.parametrize("submodule_history", ["sha1", "sha256"], indirect=True)
def test_uninitialized_active_detached_staged_deinitialized(parent):
    repo, root, git, bare, first, second = parent
    empty = _one(repo)
    assert empty.path == empty.name == PATH
    assert empty.url == empty.resolved_url == bare.as_posix()
    assert empty.index_sha == empty.head_sha == first
    assert empty.can_init and not empty.initialized and not empty.issue
    assert not empty.can_open and not empty.can_update
    assert validate_submodule(repo, empty) == empty
    git("submodule", "init")
    registered = _one(repo)
    assert registered.initialized and registered.can_update
    assert not registered.can_init and not registered.child_path
    with pytest.raises(GitError):
        validate_submodule(repo, empty)
    _update(git)
    active = _one(repo)
    assert active.can_open and active.detached and not active.issue
    assert active.status == "Up to date"
    assert active.child_sha == first and not active.dirty
    assert active.target_exists and not active.missing_shas
    assert not active.can_update and not active.can_init
    assert Path(active.child_path) == root / PATH
    assert Path(active.git_dir) == root / ".git" / "modules" / PATH
    assert validate_submodule(repo, active) == active
    git("update-index", "--cacheinfo", "160000", second, PATH)
    staged = _one(repo)
    assert staged.staged and staged.index_sha == second and staged.head_sha == first
    assert staged.child_sha == first and staged.can_update and staged.can_open
    git("update-index", "--cacheinfo", "160000", first, PATH)
    git("submodule", "deinit", "--", PATH)
    detached = _one(repo)
    assert not detached.initialized and not detached.can_open
    assert detached.can_init and detached.git_dir == staged.git_dir
    assert detached.target_exists and not detached.child_sha
    with pytest.raises(GitError):
        validate_submodule(repo, staged)


def test_linked_worktree_uses_private_modules_directory(parent):
    repo, root, git, _, first, _ = parent
    linked = root.parent / "вторая папка"
    git("worktree", "add", "--detach", str(linked))
    git("-C", str(linked), "-c", "protocol.file.allow=always",
        "submodule", "update", "--init", "--", PATH)
    manager = RepositoryManager(str(linked))
    try:
        item = _one(manager)
        assert item.can_open and item.child_sha == first
        assert Path(item.git_dir) == Path(manager.storage.path) / "modules" / PATH
        assert not _one(repo).can_open
        with pytest.raises(GitError):
            validate_submodule(repo, item)
    finally:
        manager.close()


def test_named_branch_local_edits_and_unrelated_ignored_files(parent):
    repo, root, git, _, _, second = parent
    _update(git)
    git("-C", PATH, "checkout", "-qb", "разработка")
    git("update-index", "--cacheinfo", "160000", second, PATH)
    clean = _one(repo)
    assert clean.branch == "разработка" and not clean.detached and clean.can_update
    local = root / PATH / "new"
    local.write_bytes(b"keep")
    dirty = _one(repo)
    assert dirty.dirty and dirty.can_open and not dirty.can_update
    with pytest.raises(GitError):
        validate_submodule(repo, clean)
    local.write_bytes(b"edited again")
    with pytest.raises(GitError):
        validate_submodule(repo, dirty)
    local.unlink()
    (Path(clean.git_dir) / "info" / "exclude").write_bytes(b"new\n")
    local.write_bytes(b"ignored")
    ignored = _one(repo)
    assert ignored.ignored and not ignored.can_update
    local.unlink()
    (Path(clean.git_dir) / "MERGE_HEAD").write_text(second)
    assert _one(repo).operation == "merge"
    assert not _one(repo).can_update


def test_conflicting_gitlinks_and_missing_target_never_fetch(parent):
    repo, root, git, _, first, second = parent
    _update(git)
    missing = "a" * len(first)
    git("update-index", "--cacheinfo", "160000", missing, PATH)
    item = _one(repo)
    assert item.missing_target and item.missing_shas == (missing,) and item.can_open
    rows = (f"0 {'0' * len(first)}\t{PATH}\n160000 {first} 1\t{PATH}\n"
            f"160000 {missing} 2\t{PATH}\n160000 {second} 3\t{PATH}\n")
    subprocess.run(["git", "update-index", "--index-info"], input=rows.encode(), cwd=root,
                   check=True)
    conflict = _one(repo)
    assert conflict.conflict and conflict.can_open and not conflict.index_sha
    assert (conflict.base_sha, conflict.ours_sha, conflict.theirs_sha) == (first, missing, second)
    assert not conflict.can_update and not conflict.can_init
    assert conflict.missing_shas == (missing,)


def test_url_mismatch_and_redaction(parent):
    repo, root, git, _, _, _ = parent
    _update(git)
    original = _one(repo)
    changed = "https://name:secret@example.org/project.git?token=private#hidden"
    git("config", "-f", ".gitmodules", f"submodule.{PATH}.url", changed)
    item = _one(repo)
    assert item.can_open and not item.can_update and item.url_changed
    assert item.display_url == "https://example.org/project.git"
    for token in ("name:secret", "private", "hidden"):
        assert token not in repr(item) + item.issue + item.status
    with pytest.raises(GitError):
        validate_submodule(repo, original)
    assert display_url("ssh://secret@git.test/repo") == "ssh://git.test/repo"
    assert (root / ".gitmodules").exists()


@pytest.mark.parametrize("address", [
    "../lib?token=hidden&next=https://host/demo",
    "git@host:path?token=hidden&next=https://host/demo",
    "ssh://hidden@host/demo#https://other/path",
    "https://name:hidden@host/demo?query=hidden",
    "ext::curl hidden",
])
def test_display_url_never_leaks_credentials_or_redirects(address):
    assert "hidden" not in display_url(address)


def test_redirected_metadata_cannot_be_opened_or_followed(parent):
    repo, root, git, _, _, _ = parent
    _update(git)
    item = _one(repo)
    os.link(root / PATH / ".git", root.parent / "other-pointer")
    updated = _one(repo)
    assert not updated.can_open and updated.issue
    with pytest.raises(GitError):
        validate_submodule(repo, item)


def test_child_filters_and_fsmonitor_are_not_run(parent):
    repo, root, git, _, _, _ = parent
    _update(git)
    child = root / PATH
    git("-C", PATH, "config", "filter.test.clean", "echo touched > unexpected")
    git("-C", PATH, "config", "core.fsmonitor", "echo touched > unexpected")
    attributes = Path(repo.storage.path) / "modules" / PATH / "info" / "attributes"
    attributes.parent.mkdir(exist_ok=True)
    attributes.write_bytes(b"*.txt filter=test\n")
    (child / "lib.txt").write_bytes(b"changed\n")
    assert _one(repo).dirty
    assert not (child / "unexpected").exists()
    assert not (root / "unexpected").exists()


def test_validate_checks_all_registrations_but_only_queries_selected_child(parent, monkeypatch):
    repo, root, git, bare, _, _ = parent
    _update(git)
    git("-c", "protocol.file.allow=always", "submodule", "add", bare.as_posix(), "deps/other")
    selected, _ = read_submodules(repo)
    visited = []
    status = LocalGit.status

    def observe(child):
        visited.append(child.root)
        return status(child)

    monkeypatch.setattr(LocalGit, "status", observe)
    assert validate_submodule(repo, selected) == selected
    assert visited == [root / PATH]
    git("config", "-f", ".gitmodules", "submodule.duplicate.path", PATH)
    with pytest.raises(GitError):
        validate_submodule(repo, selected)
    assert visited == [root / PATH]


def test_relative_url_active_pathspec_unregistered_gitlink_and_no_network(parent):
    repo, root, git, _, _, _ = parent
    git("remote", "add", "origin", "https://invalid.example/team/super.git")
    git("config", "-f", ".gitmodules", f"submodule.{PATH}.url", "../lib.git")
    git("config", "submodule.active", ":(exclude)deps/lib")
    excluded = _one(repo)
    assert not excluded.enabled and not excluded.can_init
    git("config", f"submodule.{PATH}.active", "true")
    active = _one(repo)
    assert active.can_init and active.resolved_url == "https://invalid.example/team/lib.git"
    (root / ".gitmodules").unlink()
    item = _one(repo)
    assert not item.name and not item.can_init and not item.can_open
    assert item.issue and item.index_sha


@pytest.mark.parametrize("change", ["pointer", "backlink", "directory", "foreign", "active"])
def test_spoofed_child_and_changed_configuration_are_blocked(parent, change):
    repo, root, git, _, _, _ = parent
    _update(git)
    checked = _one(repo)
    child = root / PATH
    if change == "pointer":
        (child / ".git").rename(root.parent / "saved-pointer")
        (child / ".git").write_text("gitdir: ../../.git\n")
    elif change == "backlink":
        git("-C", PATH, "config", "core.worktree", root.as_posix())
    elif change == "directory":
        child.rename(root / "old")
        child.mkdir()
        (child / "local").write_bytes(b"keep")
    elif change == "foreign":
        child.rename(root / "old")
        git("init", "-q", PATH)
    else:
        git("config", f"submodule.{PATH}.active", "false")
    with pytest.raises(GitError):
        validate_submodule(repo, checked)
    current = _one(repo)
    if change != "active":
        assert current.issue and not current.can_open and not current.child_path
    assert not current.can_update and not current.can_init


def test_nested_changes_are_preserved_while_only_direct_children_are_listed(parent):
    repo, root, git, bare, _, _ = parent
    _update(git)
    git("-C", PATH, "checkout", "-qb", "nested")
    git("-C", PATH, "-c", "protocol.file.allow=always", "submodule", "add",
        bare.as_posix(), "nested")

    def commit(name):
        git("-C", PATH, "-c", "user.name=Tester", "-c", "user.email=t@example.org",
            "-c", "commit.gpgSign=false", "commit", "-qam", name)
        return git("-C", PATH, "rev-parse", "HEAD")

    old = commit("add nested checkout")
    (root / PATH / "lib.txt").write_bytes(b"changed\n")
    target = commit("keep nested checkout")
    git("-C", PATH, "checkout", "-q", "--detach", old)
    git("update-index", "--cacheinfo", "160000", target, PATH)
    item = _one(repo)
    assert item.nested and item.nested_checked_out and item.can_update
    assert item.index_sha == target and item.child_sha == old
    nested = root / PATH / "nested" / "lib.txt"
    nested.write_bytes(b"do not lose\n")
    dirty = _one(repo)
    assert dirty.dirty and not dirty.can_update and dirty.can_open
    with pytest.raises(GitError):
        validate_submodule(repo, item)
    assert nested.read_bytes() == b"do not lose\n"
