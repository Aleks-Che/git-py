"""Explicit init and pinned, non-recursive submodule update with local bare remotes."""
from __future__ import annotations

import subprocess
from dataclasses import replace

import pytest
from src.core import submodule_operations as ops
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.submodules import read_submodules

_PATH = "deps/lib"
_URL = "submodule.deps/lib.url"


@pytest.fixture
def history(submodule_history, monkeypatch):
    root, git, bare, first, second = submodule_history
    monkeypatch.setattr(ops, "_ALLOW_FILE_TRANSPORT", True)
    repo = RepositoryManager(str(root))
    try:
        yield repo, root, git, bare, first, second
    finally:
        repo.close()


def _item(repo):
    item, = read_submodules(repo)
    return item


def _checkout(git):
    git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", _PATH)


def _pin(git, sha):
    git("update-index", "--add", "--cacheinfo", "160000", sha, _PATH)


@pytest.mark.parametrize("submodule_history", ["sha1", "sha256"], indirect=True)
def test_init_then_exact_checkout_and_staged_gitlink(history):
    repo, root, git, bare, first, second = history
    original = git("rev-parse", "HEAD")
    item = _item(repo)
    assert item.can_init and not item.can_update, item
    with pytest.raises(GitError):
        ops.update_submodule(repo, item)
    ops.init_submodule(repo, item)
    assert git("config", "--local", _URL) == bare.as_posix()
    assert not (root / _PATH / ".git").exists()
    initialized = _item(repo)
    assert initialized.can_update and not initialized.can_init, initialized
    with pytest.raises(GitError):
        ops.init_submodule(repo, item)
    index = (root / ".git/index").read_bytes()
    ops.update_submodule(repo, initialized)
    assert (root / ".git/index").read_bytes() == index
    checked = _item(repo)
    assert checked.child_sha == first and checked.detached and not checked.can_update
    assert (root / _PATH / "lib.txt").read_text() == "one\n"
    assert git("-C", _PATH, "rev-parse", "origin/main") == second
    _pin(git, second)
    staged = _item(repo)
    assert staged.can_update and staged.staged and staged.index_sha == second
    ops.update_submodule(repo, staged)
    assert (root / _PATH / "lib.txt").read_text() == "two\n"
    assert _item(repo).child_sha == second and _item(repo).head_sha == first
    assert git("rev-parse", "HEAD") == original
    assert git("-C", _PATH, "config", "remote.origin.url") == bare.as_posix()


def test_reject_unsafe_transport_and_never_report_credentials(submodule_history):
    root, git, bare, first, _ = submodule_history
    repo = RepositoryManager(str(root))
    config = root / ".git/config"
    before = config.read_bytes()
    for url in (
        bare.as_posix(), bare.as_uri(), "git://git.example.org/c/lib",
        "http://git.example.org/c/lib", "ext::example", "user@example.org:../other",
        "ssh://-p123/x", "ssh://user:secret@example.org/x",
        "https://foo:secret@host/lib", "https://host/project?token=secret",
    ):
        git("config", "-f", ".gitmodules", _URL, url)
        git("add", ".gitmodules")
        item = _item(repo)
        assert item.index_sha == first
        assert not item.can_init and not item.can_update, item
        with pytest.raises(GitError) as error:
            ops.init_submodule(repo, item)
        assert "secret" not in str(error.value)
        assert config.read_bytes() == before
    repo.close()


@pytest.mark.parametrize("url", [
    "https://example.org/org/lib.git", "git@example.org:group/lib.git",
    "ssh://git@example.org:2222/group/lib",
])
def test_network_init_only_registers_the_reviewed_url(submodule_history, url):
    root, git, _, _, _ = submodule_history
    repo = RepositoryManager(str(root))
    git("config", "-f", ".gitmodules", _URL, url)
    git("add", ".gitmodules")
    ops.init_submodule(repo, _item(repo))
    assert git("config", "--local", _URL) == url
    assert not (root / _PATH / ".git").exists()
    repo.close()


def test_changed_url_never_synced_or_used(history):
    repo, root, git, bare, first, second = history
    _checkout(git)
    _pin(git, second)
    approved = _item(repo)
    git("config", "-f", ".gitmodules", _URL, "https://example.org/other.git")
    git("add", ".gitmodules")
    for item in (approved, _item(repo)):
        with pytest.raises(GitError):
            ops.update_submodule(repo, item)
    assert git("config", "--local", _URL) == bare.as_posix()
    assert git("-C", _PATH, "config", "remote.origin.url") == bare.as_posix()
    assert git("-C", _PATH, "rev-parse", "HEAD") == first
    assert (root / _PATH / "lib.txt").read_text() == "one\n"


def test_stale_index_paths_and_unfinished_operation(history):
    repo, root, git, _, first, second = history
    ops.init_submodule(repo, _item(repo))
    item = _item(repo)
    for forged in (replace(item, path="../elsewhere"), replace(item, index_sha=second)):
        with pytest.raises(GitError):
            ops.update_submodule(repo, forged)
    _pin(git, second)
    with pytest.raises(GitError):
        ops.update_submodule(repo, item)
    _pin(git, first)
    current = _item(repo)
    (root / ".git/MERGE_HEAD").write_text(git("rev-parse", "HEAD") + "\n")
    with pytest.raises(GitError):
        ops.update_submodule(repo, current)
    assert not (root / _PATH / ".git").exists()


def test_conflicting_gitlink_stages_are_never_resolved_by_update(history):
    repo, root, git, _, first, second = history
    _checkout(git)
    _pin(git, second)
    reviewed = _item(repo)
    rows = (f"0 {'0' * len(first)}\t{_PATH}\n160000 {first} 2\t{_PATH}\n"
            f"160000 {second} 3\t{_PATH}\n")
    subprocess.run(["git", "update-index", "--index-info"], input=rows.encode(), cwd=root,
                   check=True)
    conflict = _item(repo)
    assert conflict.conflict
    stages = git("ls-files", "-u")
    for item in (reviewed, conflict):
        with pytest.raises(GitError):
            ops.update_submodule(repo, item)
    assert git("ls-files", "-u") == stages
    assert git("-C", _PATH, "rev-parse", "HEAD") == first


@pytest.mark.parametrize("kind", ["changed", "staged", "ignored", "untracked", "flag"])
def test_preserve_local_content_before_and_after_review(history, kind):
    repo, root, git, _, first, second = history
    _checkout(git)
    _pin(git, second)
    reviewed = _item(repo)
    target = root / _PATH / ("extra" if kind in ("ignored", "untracked") else "lib.txt")
    if kind == "flag":
        git("-C", _PATH, "update-index", "--assume-unchanged", "lib.txt")
    if kind == "ignored":
        exclude = root / ".git/modules/deps/lib/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_bytes(b"extra\n")
    target.write_bytes(b"keep\n")
    if kind == "staged":
        git("-C", _PATH, "add", "lib.txt")
    for item in (reviewed, _item(repo)):
        with pytest.raises(GitError):
            ops.update_submodule(repo, item)
    assert target.read_bytes() == b"keep\n"
    assert git("-C", _PATH, "rev-parse", "HEAD") == first


@pytest.mark.parametrize("reason", ["missing", "symlink"])
def test_invalid_first_target_never_installs_a_partial_clone(history, reason):
    repo, root, git, bare, first, _ = history
    ops.init_submodule(repo, _item(repo))
    target = "a" * len(first)
    if reason == "symlink":
        source = str(root.parent / "library")
        blob = git("-C", source, "rev-parse", "HEAD:lib.txt")
        git("-C", source, "update-index", "--add", "--cacheinfo", "120000", blob, "link")
        git("-C", source, "commit", "-m", "Unverified symlink")
        target = git("-C", source, "rev-parse", "HEAD")
        git("-C", source, "push", str(bare), "main")
    _pin(git, target)
    with pytest.raises(GitError):
        ops.update_submodule(repo, _item(repo))
    assert not (root / _PATH / ".git").exists()
    assert not (root / ".git/modules" / _PATH).exists()
    assert not list((root / ".git").glob("gp-clone-*"))
    _pin(git, first)
    ops.update_submodule(repo, _item(repo))
    assert _item(repo).child_sha == first


def test_missing_object_on_remote_leaves_existing_checkout_intact(history):
    repo, root, git, _, first, _ = history
    _checkout(git)
    _pin(git, "b" * len(first))
    item = _item(repo)
    assert item.missing_target
    with pytest.raises(GitError):
        ops.update_submodule(repo, item)
    assert git("-C", _PATH, "rev-parse", "HEAD") == first
    assert (root / _PATH / "lib.txt").read_text() == "one\n"


def test_fetch_only_missing_pinned_object_without_following_tip(history):
    repo, root, git, bare, _, second = history
    _checkout(git)
    source = root.parent / "library"
    commits = []
    for text in (b"released\n", b"pinned\n", b"tip\n"):
        (source / "lib.txt").write_bytes(text)
        git("-C", str(source), "commit", "-am", "New library")
        commits.append(git("-C", str(source), "rev-parse", "HEAD"))
    git("-C", str(source), "push", str(bare), "main")
    _pin(git, commits[0])
    git("commit", "-m", "New library release")
    _pin(git, commits[1])
    item = _item(repo)
    assert item.missing_target and item.can_update
    assert set(item.missing_shas) == set(commits[:2])
    ops.update_submodule(repo, item)
    assert _item(repo).child_sha == commits[1] and not _item(repo).missing_shas
    assert (root / _PATH / "lib.txt").read_text() == "pinned\n"
    assert git("-C", _PATH, "rev-parse", "origin/main") == second
    with pytest.raises(GitError):
        ops.update_submodule(repo, item)
    assert git("-C", _PATH, "rev-parse", "HEAD") == commits[1]


def test_unreferenced_detached_commit_requires_a_branch(history):
    repo, root, git, _, first, _ = history
    _checkout(git)
    git("-C", _PATH, "-c", "user.name=Local", "-c", "user.email=l@example.org",
        "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "Unpublished")
    local = git("-C", _PATH, "rev-parse", "HEAD")
    with pytest.raises(GitError):
        ops.update_submodule(repo, _item(repo))
    assert git("-C", _PATH, "rev-parse", "HEAD") == local
    git("-C", _PATH, "branch", "keep")
    ops.update_submodule(repo, _item(repo))
    assert git("-C", _PATH, "rev-parse", "HEAD") == first
    assert git("-C", _PATH, "rev-parse", "keep") == local


def test_relative_url_resolved_by_git_without_network(submodule_history):
    root, git, _, _, _ = submodule_history
    git("config", "remote.origin.url", "https://example.org/org/parent.git")
    git("config", "-f", ".gitmodules", _URL, "../child.git")
    git("add", ".gitmodules")
    repo = RepositoryManager(str(root))
    reviewed = _item(repo)
    assert reviewed.resolved_url == "https://example.org/org/child.git"
    ops.init_submodule(repo, reviewed)
    assert git("config", "--local", _URL) == reviewed.resolved_url
    repo.close()


def test_guards_custom_update_and_url_rewrite(history):
    repo, root, git, bare, _, _ = history
    git("config", "-f", ".gitmodules", "submodule.deps/lib.update", "!echo rejected")
    git("add", ".gitmodules")
    with pytest.raises(GitError):
        ops.init_submodule(repo, _item(repo))
    git("config", "-f", ".gitmodules", "--unset", "submodule.deps/lib.update")
    git("add", ".gitmodules")
    git("config", "url.https://example.org/other.git.insteadOf", bare.as_posix())
    with pytest.raises(GitError):
        ops.init_submodule(repo, _item(repo))
    assert not (root / _PATH / ".git").exists()
    assert _URL not in git("config", "--local", "--list")


def test_checkout_suppresses_filters_and_hooks(history):
    repo, root, git, _, _, second = history
    _checkout(git)
    _pin(git, second)
    admin = root / ".git/modules/deps/lib"
    hook = admin / "hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\necho hook >> unexpected\n")
    hook.chmod(0o755)
    (admin / "info").mkdir(exist_ok=True)
    (admin / "info/attributes").write_bytes(b"lib.txt filter=block\n")
    git("-C", _PATH, "config", "filter.block.smudge", "echo filter >> unexpected; cat")
    git("-C", _PATH, "config", "filter.block.clean", "echo clean >> unexpected; cat")
    ops.update_submodule(repo, _item(repo))
    assert (root / _PATH / "lib.txt").read_text() == "two\n"
    assert not (root / _PATH / "unexpected").exists()
    assert not (root / "unexpected").exists()


def test_revalidate_pointer_after_review(history):
    repo, root, git, _, first, second = history
    _checkout(git)
    _pin(git, second)
    approved = _item(repo)
    pointer = root / _PATH / ".git"
    # Git for Windows hides this pointer. Modify it in place without O_CREAT.
    with pointer.open("r+b") as output:
        output.write(("gitdir: " + (root.parent / "library/.git").as_posix() + "\n").encode())
        output.truncate()
    with pytest.raises(GitError):
        ops.update_submodule(repo, approved)
    assert (root / _PATH / "lib.txt").read_text() == "one\n"
    assert (root / ".git/modules/deps/lib/HEAD").read_text().strip() == first


def test_deinitialized_checkout_uses_existing_objects(history):
    repo, root, git, bare, first, _ = history
    _checkout(git)
    git("submodule", "deinit", "--", _PATH)
    ops.init_submodule(repo, _item(repo))
    item = _item(repo)
    assert item.git_dir and not item.child_path
    bare.rename(root.parent / "offline.git")
    ops.update_submodule(repo, item)
    assert _item(repo).child_sha == first


def test_deinitialized_private_index_must_still_be_clean(history):
    repo, root, git, _, _, second = history
    _checkout(git)
    git("submodule", "deinit", "--", _PATH)
    ops.init_submodule(repo, _item(repo))
    reviewed = _item(repo)
    admin = "--git-dir=" + reviewed.git_dir
    git(admin, "read-tree", second)
    before = git(admin, "ls-files", "--stage")
    with pytest.raises(GitError):
        ops.update_submodule(repo, reviewed)
    assert git(admin, "ls-files", "--stage") == before
    assert not (root / _PATH / ".git").exists()


def test_nested_dirty_preserved_and_update_is_not_recursive(history):
    repo, root, git, bare, first, _ = history
    source = root.parent / "library"

    def library(*args):
        return git("-C", str(source), *args)

    library("config", "-f", ".gitmodules", "submodule.inner.path", "inner")
    library("config", "-f", ".gitmodules", "submodule.inner.url", bare.as_posix())
    library("add", ".gitmodules")
    library("update-index", "--add", "--cacheinfo", "160000", first, "inner")
    library("commit", "-m", "Nested module")
    nested = library("rev-parse", "HEAD")
    (source / "lib.txt").write_bytes(b"next\n")
    library("add", "lib.txt")
    library("commit", "-m", "Same nested module")
    updated = library("rev-parse", "HEAD")
    library("push", str(bare), "main")
    _pin(git, nested)
    ops.init_submodule(repo, _item(repo))
    ops.update_submodule(repo, _item(repo))
    inner = root / _PATH / "inner"
    assert not (inner / ".git").exists()
    git("-C", _PATH, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    _pin(git, updated)
    reviewed = _item(repo)
    assert reviewed.nested_checked_out and reviewed.can_update, reviewed
    file = inner / "lib.txt"
    original = file.read_bytes()
    file.write_bytes(b"work in progress\n")
    with pytest.raises(GitError):
        ops.update_submodule(repo, reviewed)
    with pytest.raises(GitError):
        ops.update_submodule(repo, _item(repo))
    assert file.read_bytes() == b"work in progress\n"
    assert git("-C", _PATH, "rev-parse", "HEAD") == nested
    file.write_bytes(original)
    ops.update_submodule(repo, _item(repo))
    assert git("-C", _PATH, "rev-parse", "HEAD") == updated
    assert git("-C", str(inner), "rev-parse", "HEAD") == first
    assert file.read_bytes() == original
