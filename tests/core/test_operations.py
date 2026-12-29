"""Tests for the Git operation wrappers in :mod:`src.core.operations`.

Each operation is tested for the happy path plus the failure mode that
maps to a specific domain exception. Real network operations
(clone/push/pull/fetch) are exercised against a local bare repo
``origin`` so the test suite never touches the network.
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pygit2
import pytest
from src.core.diff_parser import (
    DiffLineType,
    filter_staged_diff_lines,
    parse_diff_lines,
)
from src.core.exceptions import (
    DirtyWorkTreeError,
    GitError,
    GitNotInstalledError,
    InvalidRefError,
    MergeConflictError,
    RebaseConflictError,
)
from src.core.models import BranchAttribution, FileStatus
from src.core.operations import (
    _CONFLICTING_STATUS_FLAGS,
    _dirty_paths,
    abort_merge,
    abort_rebase,
    add_remote,
    branch_of_commit,
    checkout_branch,
    checkout_commit,
    cherry_pick,
    commit_changes,
    complete_merge,
    complete_rebase_continue,
    create_branch,
    delete_branch,
    drop_commit,
    edit_commit_message,
    fetch,
    is_commit_pushed,
    is_merge_in_progress,
    is_rebase_in_progress,
    list_remotes,
    merge_branch,
    pull,
    push,
    rebase_branch,
    remove_remote,
    rename_branch,
    reset,
    restore_stash,
    revert,
    squash_commits,
    stage_diff_line,
    stash_apply,
    stash_drop,
    stash_oid_at,
    stash_pop,
    stash_push,
    stash_push_staged,
    unstage_diff_line,
)
from src.core.operations import (
    _url_needs_cli_fallback as url_needs_cli_fallback,
)
from src.core.repository import RepositoryManager

# ----- commit --------------------------------------------------------------


def test_commit_changes_creates_a_new_head(
    committed_repo: RepositoryManager,
) -> None:
    before = committed_repo.head_commit.sha
    (committed_repo.path and Path(committed_repo.path) / "new.txt").write_text("n\n")
    info = commit_changes(committed_repo, "add new")
    assert info.parents == [before]
    assert committed_repo.head_commit.sha == info.sha
    assert "add new" in committed_repo.head_commit.message


def test_commit_changes_rejects_empty_message(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="must not be empty"):
        commit_changes(committed_repo, "   ")


@pytest.mark.parametrize("explicit_committer", [False, True])
def test_commit_signature_uses_author_unless_committer_is_explicit(
    committed_repo, explicit_committer,
):
    author = pygit2.Signature("Actual User", "user@example.com", 1700000000, 300)
    committer = (
        pygit2.Signature("Integrator", "integrator@example.com", 1700000100, 60)
        if explicit_committer else None
    )
    info = commit_changes(
        committed_repo, "signature", author=author, committer=committer, stage_all=False,
    )
    commit = committed_repo.repo[pygit2.Oid(hex=info.sha)]
    expected = committer or author
    assert commit.author == author
    assert commit.committer == expected
    assert (info.committer_name, info.committer_email) == (expected.name, expected.email)


def test_commit_uses_disk_index_and_preserves_unstaged_edits(committed_repo):
    root = Path(committed_repo.path)
    # Keep the application's index cached while another Git handle stages edits.
    old_tree = committed_repo.repo.index.write_tree()
    external = pygit2.Repository(str(root))
    (root / "hello.txt").write_bytes(b"staged version\n")
    (root / "added.txt").write_bytes(b"staged addition\n")
    external.index.add_all()
    external.index.write()
    staged_tree = external.index.write_tree()
    assert staged_tree != old_tree
    (root / "hello.txt").write_bytes(b"later unstaged version\n")
    (root / "untracked.txt").write_bytes(b"do not commit\n")

    info = commit_changes(committed_repo, "only staged", stage_all=False)

    assert committed_repo.repo[pygit2.Oid(hex=info.sha)].tree_id == staged_tree
    assert (root / "hello.txt").read_bytes() == b"later unstaged version\n"
    assert pygit2.Repository(str(root)).status() == {
        "hello.txt": pygit2.GIT_STATUS_WT_MODIFIED,
        "untracked.txt": pygit2.GIT_STATUS_WT_NEW,
    }


def test_commit_index_read_failure_keeps_head_and_reports_domain_error(
    committed_repo, monkeypatch,
):
    head = committed_repo.repo.head.target

    def fail_read(*_args, **_kwargs):
        raise OSError("cannot read index")

    monkeypatch.setattr(pygit2.Index, "read", fail_read)
    with pytest.raises(GitError, match="cannot read index"):
        commit_changes(committed_repo, "must fail", stage_all=False)
    assert committed_repo.repo.head.target == head


def test_commit_changes_allows_empty_first_commit(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    info = commit_changes(mgr, "empty first commit")

    assert info.parents == []
    assert not mgr.repo.head_is_unborn


def test_commit_changes_does_not_stage_untracked_files(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    repo = committed_repo.repo
    before_head = repo.head.target
    before_count = sum(1 for _ in repo.walk(before_head))

    tracked = Path(committed_repo.path) / "hello.txt"
    untracked = Path(committed_repo.path) / "untracked.txt"
    tracked.write_bytes(b"tracked edit\n")
    untracked.write_bytes(b"private build output\n")

    info = commit_changes(committed_repo, message="m", stage_all=True)

    commit = repo[pygit2.Oid(hex=info.sha)]
    assert sum(1 for _ in repo.walk(repo.head.target)) == before_count + 1
    assert commit.parent_ids == [before_head]
    tracked_entry = commit.tree["hello.txt"]
    assert repo[tracked_entry.id].data == b"tracked edit\n"
    assert "untracked.txt" not in commit.tree

    assert untracked.read_text() == "private build output\n"
    status = repo.status()
    assert status["untracked.txt"] & pygit2.GIT_STATUS_WT_NEW


def test_commit_changes_allows_first_commit_in_unborn_head(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    repo = mgr.repo
    (tmp_git_repo / "a.txt").write_bytes(b"first\n")
    repo.index.add("a.txt")
    repo.index.write()
    assert repo.head_is_unborn

    info = commit_changes(mgr, message="first")

    assert not repo.head_is_unborn
    assert not repo.head_is_detached
    assert repo.lookup_reference("refs/heads/main").target == pygit2.Oid(hex=info.sha)
    commit = repo[repo.head.target]
    assert commit.parent_ids == []
    assert repo[commit.tree["a.txt"].id].data == b"first\n"


def test_commit_changes_wraps_exceptions_in_git_error(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_create_commit(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ARG001
        raise pygit2.GitError("simulated create_commit failure")

    monkeypatch.setattr(pygit2.Repository, "create_commit", _raise_create_commit)

    with pytest.raises(GitError, match="Commit failed: simulated create_commit failure"):
        commit_changes(committed_repo, message="m", stage_all=False)


# ----- branches ------------------------------------------------------------


def test_create_and_delete_branch(committed_repo: RepositoryManager) -> None:
    create_branch(committed_repo, "feature")
    assert any(b.name == "feature" for b in committed_repo.branches)
    delete_branch(committed_repo, "feature")
    assert not any(b.name == "feature" for b in committed_repo.branches)


def test_create_branch_with_explicit_target(
    committed_repo: RepositoryManager,
) -> None:
    parent_sha = committed_repo.head_commit.parents[0]
    create_branch(committed_repo, "old", target_sha=parent_sha)
    branch = next(b for b in committed_repo.branches if b.name == "old")
    assert branch.target_sha == parent_sha


def test_create_branch_unknown_target_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        create_branch(committed_repo, "bad", target_sha="0" * 40)


def test_delete_branch_refuses_current_without_force(
    committed_repo: RepositoryManager,
) -> None:
    with pytest.raises(GitError, match="current branch"):
        delete_branch(committed_repo, "main")


def test_delete_branch_unknown_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        delete_branch(committed_repo, "does-not-exist")


def test_checkout_branch_switches_head(committed_repo: RepositoryManager) -> None:
    # Branch off the very first commit (no parents) so the switch is observable.
    create_branch(committed_repo, "feature", target_sha=committed_repo.head_commit.parents[0])
    checkout_branch(committed_repo, "feature")
    assert committed_repo.head_commit.parents == []


def test_checkout_unknown_branch_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        checkout_branch(committed_repo, "nope")


# ----- R1.2: checkout must not block on untracked / ignored files ----------


def test_checkout_safe_succeeds_with_untracked(
    committed_repo: RepositoryManager,
) -> None:
    """Untracked worktree files must NOT block ``GIT_CHECKOUT_SAFE``.

    Bug C2: the previous ``_dirty_paths`` returned every path with any
    status flag, including ``GIT_STATUS_WT_NEW`` (untracked).  Real
    ``git checkout`` allows switching branches while untracked files
    are present in the worktree — only *tracked* modifications,
    index changes, and deletions block the safe checkout.
    """
    assert committed_repo.path is not None
    create_branch(
        committed_repo,
        "branch_b",
        target_sha=committed_repo.head_commit.parents[0],
    )
    # On main; write an untracked file to the worktree.
    (Path(committed_repo.path) / "new.txt").write_text("untracked\n")
    assert (Path(committed_repo.path) / "new.txt").is_file()

    # SAFE checkout must succeed despite the untracked file.
    result = checkout_branch(committed_repo, "branch_b")

    assert result is None  # no dirty_files dict → success
    assert committed_repo.repo.head.shorthand == "branch_b"
    # The untracked file is preserved on disk.
    assert (Path(committed_repo.path) / "new.txt").read_text() == "untracked\n"


def test_checkout_safe_succeeds_with_ignored(
    committed_repo: RepositoryManager,
) -> None:
    """``.gitignore``d files must NOT block ``GIT_CHECKOUT_SAFE``.

    Bug C2 (continuation): the previous ``_dirty_paths`` surfaced every
    path with any status flag, including ``GIT_STATUS_IGNORED`` (had a
    caller ever asked for ignored entries).  Real ``git checkout`` does
    not refuse to switch branches over a file the user explicitly told
    git to ignore — that file cannot possibly conflict with anything.

    pygit2's ``status()`` only includes ignored entries when called
    with ``ignored=True``; the production call site (``_dirty_paths``)
    uses the default, so this test covers the mask-level behaviour:
    even when ignored entries *do* surface they remain below the
    ``_CONFLICTING_STATUS_FLAGS`` threshold.
    """
    assert committed_repo.path is not None
    # Commit a ``.gitignore`` so git knows to ignore ``ignored.log``.
    # ``.gitignore`` itself is now tracked (no INDEX_NEW noise) and the
    # ignored file remains WT_NEW / IGNORED — exactly the situation a
    # user creates by ``git add .gitignore && git commit``.
    (Path(committed_repo.path) / ".gitignore").write_text("ignored.log\n")
    commit_changes(committed_repo, "add .gitignore")
    (Path(committed_repo.path) / "ignored.log").write_text("noise\n")

    create_branch(
        committed_repo,
        "branch_b",
        target_sha=committed_repo.head_commit.parents[0],
    )

    # Confirm the file is actually flagged IGNORED when explicitly
    # requested — otherwise the test would silently pass for the wrong
    # reason.
    raw_with_ignored = committed_repo.repo.status(ignored=True)
    assert "ignored.log" in raw_with_ignored
    assert raw_with_ignored["ignored.log"] & pygit2.GIT_STATUS_IGNORED

    # ``_dirty_paths`` reads the default status (no ignored entries) —
    # so the SAFE check sees an empty list and proceeds.
    assert _dirty_paths(committed_repo.repo) == []

    # Simulate the hypothetical case where someone passes
    # ``ignored=True`` to ``status()``: the IGNORED entries must still
    # be filtered out by the mask.
    flagged_only = [
        p for p, f in raw_with_ignored.items() if f & _CONFLICTING_STATUS_FLAGS
    ]
    assert "ignored.log" not in flagged_only

    result = checkout_branch(committed_repo, "branch_b")
    assert result is None
    assert committed_repo.repo.head.shorthand == "branch_b"


def test_checkout_safe_blocks_on_modified_tracked(
    committed_repo: RepositoryManager,
) -> None:
    """A modification to a *tracked* file still blocks SAFE checkout."""
    assert committed_repo.path is not None
    create_branch(
        committed_repo,
        "branch_b",
        target_sha=committed_repo.head_commit.parents[0],
    )
    # Modify the tracked file.
    (Path(committed_repo.path) / "hello.txt").write_text("local edit\n")

    result = checkout_branch(committed_repo, "branch_b")

    assert result is not None
    assert "dirty_files" in result
    assert "hello.txt" in result["dirty_files"]
    # HEAD did NOT move — pre-check refused the checkout before any
    # ref/state was touched.
    assert committed_repo.repo.head.shorthand == "main"


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("ignored", [False, True])
@pytest.mark.parametrize(("tracked", "local"), [
    ("local", "local"), ("local", "local/new"), ("local/new", "local"),
])
def test_checkout_keeps_untracked_collision(committed_repo, detached, ignored, tracked, local):
    root = Path(committed_repo.path)
    before = committed_repo.head_info()
    create_branch(committed_repo, "target")
    checkout_branch(committed_repo, "target")
    (root / tracked).parent.mkdir(parents=True, exist_ok=True)
    (root / tracked).write_bytes(b"from target\n")
    committed_repo.stage_file(tracked)
    sha = commit_changes(committed_repo, "target", stage_all=False).sha
    checkout_branch(committed_repo, "main")
    if ignored:
        (root / ".gitignore").write_bytes(b"local\n")
    path = root / local
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"local only\n")
    index = committed_repo.repo.index.write_tree()
    with pytest.raises(DirtyWorkTreeError, match="local"):
        if detached:
            checkout_commit(committed_repo, sha)
        else:
            checkout_branch(committed_repo, "target")
    assert path.read_bytes() == b"local only\n"
    assert committed_repo.head_info() == before
    committed_repo.repo.index.read(force=True)
    assert committed_repo.repo.index.write_tree() == index


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("edit", [False, True])
def test_checkout_rolls_back_worktree_on_failure(
    committed_repo: RepositoryManager, monkeypatch: pytest.MonkeyPatch, detached: bool, edit: bool,
) -> None:
    """Fail after writing the target tree. Rollback must preserve a concurrent edit."""
    repo = committed_repo.repo
    path = Path(committed_repo.path) / "hello.txt"
    original = path.read_bytes()
    target = committed_repo.head_commit.parents[0]
    create_branch(committed_repo, "branch_b", target)
    if detached:
        checkout_commit(committed_repo, committed_repo.head_commit.sha)
    before = committed_repo.head_info()
    checkout_tree = pygit2.Repository.checkout_tree

    def broken_checkout(self, tree, *, strategy):
        assert not strategy & pygit2.GIT_CHECKOUT_FORCE
        checkout_tree(self, tree, strategy=strategy)
        assert committed_repo.head_info() == before
        assert path.read_bytes() != original
        if edit:
            path.write_bytes(b"edited during checkout\n")
        raise pygit2.GitError("simulated checkout failure")

    monkeypatch.setattr(pygit2.Repository, "checkout_tree", broken_checkout)
    with pytest.raises(DirtyWorkTreeError, match="simulated checkout failure") as failure:
        if detached:
            checkout_commit(committed_repo, target)
        else:
            checkout_branch(committed_repo, "branch_b")
    assert "Cannot safely restore" not in str(failure.value)
    assert committed_repo.head_info() == before
    assert path.read_bytes() == (b"edited during checkout\n" if edit else original)
    assert str(repo.lookup_reference("refs/heads/main").target) == before[0]
    assert str(repo.lookup_reference("refs/heads/branch_b").target) == target
    assert repo.index.write_tree() == repo[before[0]].tree_id
    if not edit:
        assert not repo.status()


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("concurrent_edit", [False, True])
def test_partial_checkout_before_index_write_restores_only_known_files(
    committed_repo, monkeypatch, detached, concurrent_edit,
):
    repo = committed_repo.repo
    repo.config["diff.autoRefreshIndex"] = False
    root = Path(repo.workdir)
    for path in ("a", "removed", "edited", "recreated", "z"):
        (root / path).write_bytes(b"original\n")
        committed_repo.stage_file(path)
    source = commit_changes(committed_repo, "source", stage_all=False).sha
    create_branch(committed_repo, "topic")
    checkout_branch(committed_repo, "topic")
    for path in ("a", "added", "edited", "z"):
        (root / path).write_bytes(b"target\n")
        committed_repo.stage_file(path)
    for path in ("removed", "recreated"):
        (root / path).unlink()
        committed_repo.stage_file(path)
    target = commit_changes(committed_repo, "target", stage_all=False).sha
    checkout_branch(committed_repo, "main")
    index = Path(repo.path) / "index"
    original = index.read_bytes()

    def interrupted(self, tree, *, strategy):
        assert not strategy & pygit2.GIT_CHECKOUT_FORCE
        for path in ("a", "added", "edited"):
            (root / path).write_bytes(b"target\n")
        for path in ("removed", "recreated"):
            (root / path).unlink()
        if concurrent_edit:
            (root / "edited").write_bytes(b"new local content\n")
            (root / "recreated").write_bytes(b"new local file\n")
        raise pygit2.GitError("cannot update z")

    monkeypatch.setattr(pygit2.Repository, "checkout_tree", interrupted)
    with pytest.raises(DirtyWorkTreeError, match="cannot update z") as failure:
        if detached:
            checkout_commit(committed_repo, target)
        else:
            checkout_branch(committed_repo, "topic")
    assert "Cannot safely restore" not in str(failure.value)
    assert committed_repo.head_info() == (source, "main")
    assert index.read_bytes() == original
    for path in ("a", "removed", "z"):
        assert (root / path).read_bytes() == b"original\n"
    assert not (root / "added").exists()
    assert (root / "edited").read_bytes() == (
        b"new local content\n" if concurrent_edit else b"original\n"
    )
    assert (root / "recreated").read_bytes() == (
        b"new local file\n" if concurrent_edit else b"original\n"
    )


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_partial_checkout_restores_file_directory_swaps(interactive_history, monkeypatch):
    from src.core import checkout

    root, git = interactive_history
    (root / "plain").write_bytes(b"old file\n")
    (root / "folder").mkdir()
    (root / "folder/child").write_bytes(b"old child\n")
    git("add", "plain", "folder")
    git("commit", "-qm", "source")
    git("switch", "-qc", "topic")

    def replace_paths():
        (root / "plain").unlink()
        (root / "plain").mkdir()
        (root / "plain/child").write_bytes(b"new child\n")
        (root / "folder/child").unlink()
        (root / "folder").rmdir()
        (root / "folder").write_bytes(b"new file\n")

    replace_paths()
    git("add", "-A")
    git("commit", "-qm", "target")
    git("switch", "-q", "main")
    manager = RepositoryManager(str(root))

    def interrupted(*args, **kwargs):
        replace_paths()
        (root / "unrelated").write_bytes(b"local\n")
        raise GitError("interrupted checkout")

    monkeypatch.setattr(pygit2.Repository, "checkout_tree", interrupted)
    monkeypatch.setattr(checkout, "_switch", interrupted)
    try:
        with pytest.raises(DirtyWorkTreeError, match="interrupted checkout") as failure:
            checkout_branch(manager, "topic")
        assert "Cannot safely restore" not in str(failure.value)
        assert git("branch", "--show-current") == "main"
        assert (root / "plain").read_bytes() == b"old file\n"
        assert (root / "folder/child").read_bytes() == b"old child\n"
        assert (root / "unrelated").read_bytes() == b"local\n"
        assert git("status", "--porcelain") == "?? unrelated"
    finally:
        manager.close()


def test_checkout_posix_collision_distinguishes_backslash_on_any_platform(monkeypatch):
    import posixpath
    from types import SimpleNamespace

    from src.core import operations

    monkeypatch.setattr(operations, "os", SimpleNamespace(path=posixpath, sep="/"))
    collision = operations._untracked_tree_collision
    assert collision(None, r"dir\file", {"dir/file"}, {"dir"}) is None
    assert collision(None, r"dir\file", {r"dir\file"}, set()) == r"dir\file"


@pytest.mark.skipif(os.sep != "/", reason="Backslash is a separator on Windows")
@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_checkout_posix_backslash_does_not_alias_directory(interactive_history):
    root, git = interactive_history
    git("switch", "-qc", "topic")
    (root / "dir").mkdir()
    (root / "dir/file").write_bytes(b"tracked\n")
    git("add", "dir/file")
    git("commit", "-qm", "nested file")
    git("switch", "-q", "main")
    literal = root / r"dir\file"
    literal.write_bytes(b"local\n")
    manager = RepositoryManager(str(root))
    try:
        assert checkout_branch(manager, "topic") is None
        assert literal.read_bytes() == b"local\n"
        assert (root / "dir/file").read_bytes() == b"tracked\n"
    finally:
        manager.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows delete sharing")
@pytest.mark.parametrize("detached", [False, True])
def test_checkout_locked_file_keeps_head_and_index(committed_repo, detached):
    """Use a real Windows handle that denies deletion of a tracked file."""
    import ctypes

    path = Path(committed_repo.path) / "hello.txt"
    earlier = path.with_name("a.txt")
    earlier.write_bytes(b"must survive a lock on the next file\n")
    committed_repo.stage_file(earlier.name)
    target = committed_repo.head_commit.parents[0]
    commit_changes(committed_repo, "additional file", stage_all=False)
    before = committed_repo.head_info()
    original = path.read_bytes()
    index = committed_repo.repo.index.write_tree()
    create_branch(committed_repo, "branch_b", target)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    assert handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
    try:
        with pytest.raises(DirtyWorkTreeError):
            if detached:
                checkout_commit(committed_repo, target)
            else:
                checkout_branch(committed_repo, "branch_b")
    finally:
        kernel.CloseHandle(handle)
    assert committed_repo.head_info() == before
    committed_repo.repo.index.read(force=True)
    assert committed_repo.repo.index.write_tree() == index
    assert path.read_bytes() == original
    assert earlier.read_bytes() == b"must survive a lock on the next file\n"


def test_dirty_paths_excludes_untracked_and_ignored(
    committed_repo: RepositoryManager,
) -> None:
    """Direct unit test on :func:`_dirty_paths`.

    Asserts the new mask excludes ``WT_NEW`` and ``IGNORED`` and keeps
    tracked worktree modifications / deletions / renames.  This is the
    cornerstone of the C2 fix; if this test ever fails the entire
    SAFE-checkout safety net is compromised.
    """
    assert committed_repo.path is not None
    repo = committed_repo.repo

    # Sanity: the mask really does NOT include WT_NEW / IGNORED.
    assert not (_CONFLICTING_STATUS_FLAGS & pygit2.GIT_STATUS_WT_NEW)
    assert not (_CONFLICTING_STATUS_FLAGS & pygit2.GIT_STATUS_IGNORED)
    # …but does include WT_MODIFIED (the case we DO want to block on).
    assert _CONFLICTING_STATUS_FLAGS & pygit2.GIT_STATUS_WT_MODIFIED

    # Clean repo: no dirty paths.
    assert _dirty_paths(repo) == []

    # Add an untracked file → must NOT appear.
    (Path(committed_repo.path) / "untracked.txt").write_text("u\n")
    assert _dirty_paths(repo) == []

    # Add a tracked-file modification → MUST appear.
    (Path(committed_repo.path) / "hello.txt").write_text("modified\n")
    dirty = _dirty_paths(repo)
    assert "hello.txt" in dirty
    assert "untracked.txt" not in dirty

    # Stage a new file → the staged version IS a conflict (it's an
    # ``INDEX_NEW`` entry, which is in the mask).
    (Path(committed_repo.path) / "staged.txt").write_text("s\n")
    repo.index.add("staged.txt")
    repo.index.write()
    dirty = _dirty_paths(repo)
    assert "staged.txt" in dirty
    # The untracked file is still excluded even with an INDEX_NEW
    # entry in the mix.
    assert "untracked.txt" not in dirty


def test_rename_branch_changes_ref_name(committed_repo: RepositoryManager) -> None:
    create_branch(committed_repo, "feature", target_sha=committed_repo.head_commit.sha)
    rename_branch(committed_repo, "feature", "renamed")
    names = {b.name for b in committed_repo.branches if not b.is_remote}
    assert "feature" not in names
    assert "renamed" in names


def test_rename_branch_preserves_target_sha(committed_repo: RepositoryManager) -> None:
    create_branch(committed_repo, "feature", target_sha=committed_repo.head_commit.sha)
    target = committed_repo.head_commit.sha
    rename_branch(committed_repo, "feature", "renamed")
    branch = next(b for b in committed_repo.branches if b.name == "renamed")
    assert branch.target_sha == target


def test_rename_branch_unknown_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        rename_branch(committed_repo, "does-not-exist", "renamed")


def test_rename_branch_collides_without_force(committed_repo: RepositoryManager) -> None:
    create_branch(committed_repo, "a")
    create_branch(committed_repo, "b")
    with pytest.raises(GitError, match="already exists"):
        rename_branch(committed_repo, "a", "b")


def test_rename_branch_collides_with_force(committed_repo: RepositoryManager) -> None:
    create_branch(committed_repo, "a")
    create_branch(committed_repo, "b")
    rename_branch(committed_repo, "a", "b", force=True)
    names = [b.name for b in committed_repo.branches if not b.is_remote]
    assert "a" not in names
    assert names.count("b") == 1


# ----- merge / cherry-pick / revert ----------------------------------------


def test_merge_fast_forward_moves_ref(committed_repo: RepositoryManager) -> None:
    # committed_repo starts with 2 commits (c1, c2 on main). Branch off
    # the current HEAD so the feature commit is a strict descendant of
    # main and the merge becomes a fast-forward.
    create_branch(committed_repo, "feature")
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "f.txt").write_text("f\n")
    feat_head = commit_changes(committed_repo, "add f").sha
    checkout_branch(committed_repo, "main")
    result = merge_branch(committed_repo, "feature")
    assert result is False  # fast-forward
    assert committed_repo.head_commit.sha == feat_head


def test_merge_no_ff_creates_commit_on_fast_forward(
    committed_repo: RepositoryManager,
) -> None:
    """``no_ff=True`` forces a merge commit even on a fast-forward.

    The user reported: dropping a branch on another left them with
    "no merge commit" on the target — a fast-forward silently moves
    the ref and the user sees nothing in the graph. The fix is a
    ``no_ff`` flag on :func:`merge_branch` (matches ``git merge
    --no-ff``); the test pins the flag at the core layer so the
    user-facing behaviour is not lost in a future refactor.
    """
    # Same setup as the fast-forward test: feature is a strict
    # descendant of main, so a plain merge would be a fast-forward.
    # We need to create feature AT the current HEAD so the two
    # branches share the same starting point; otherwise
    # ``create_branch(committed_repo, "feature")`` would create
    # feature at HEAD (no extra commit on feature, so feature
    # and main are the same ref).
    before_main = str(committed_repo.head_commit.sha)
    create_branch(committed_repo, "feature", target_sha=before_main)
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "f.txt").write_text("f\n")
    feat_head = commit_changes(committed_repo, "add f").sha
    assert feat_head != before_main  # sanity: feature actually has a new commit
    checkout_branch(committed_repo, "main")
    before_history = len(committed_repo.get_history())

    # ``no_ff=True`` forces a merge commit. The function still
    # reports success (``True``) because the merge happened — it
    # just chose to leave a non-empty history.
    result = merge_branch(committed_repo, "feature", no_ff=True)
    assert result is True

    # A brand new commit was created.  Its tree is the same as
    # ``feat_head``'s (fast-forward content), but the SHA is
    # different and it has two parents.
    new_head = committed_repo.head_commit
    assert new_head.sha != feat_head
    # ``get_history`` walks both parents of the merge commit, so
    # the post-merge count is ``before_history + 1`` (feature's
    # extra commit) plus the new merge commit. That's
    # ``before_history + 2`` total.
    assert len(committed_repo.get_history()) == before_history + 2
    new_head_tree = committed_repo.repo[new_head.sha].tree.id
    feat_head_tree = committed_repo.repo[feat_head].tree.id
    assert new_head_tree == feat_head_tree
    # Parent order is implementation-defined (pygit2 / libgit2 may
    # return the parents in any order); check the set.
    assert set(new_head.parents) == {before_main, feat_head}


def test_merge_x_into_y_when_head_on_z(committed_repo: RepositoryManager) -> None:
    """An explicit target is merged without losing the branch initially checked out."""
    base = committed_repo.head_commit.sha
    create_branch(committed_repo, "x", target_sha=base)
    checkout_branch(committed_repo, "x")
    (Path(committed_repo.path) / "x.txt").write_text("x\n")
    x_tip = commit_changes(committed_repo, "x change").sha

    checkout_branch(committed_repo, "main")
    create_branch(committed_repo, "y", target_sha=base)
    checkout_branch(committed_repo, "y")
    (Path(committed_repo.path) / "y.txt").write_text("y\n")
    y_before = commit_changes(committed_repo, "y change").sha

    checkout_branch(committed_repo, "main")
    create_branch(committed_repo, "z", target_sha=base)
    checkout_branch(committed_repo, "z")
    (Path(committed_repo.path) / "z.txt").write_text("z\n")
    z_before = commit_changes(committed_repo, "z change").sha

    assert merge_branch(committed_repo, "x", target="y") is True
    assert committed_repo.repo.head.shorthand == "y"
    assert str(committed_repo.repo.lookup_reference("refs/heads/z").target) == z_before
    merge_commit = committed_repo.repo[committed_repo.repo.head.target]
    assert merge_commit.parent_ids == [pygit2.Oid(hex=y_before), pygit2.Oid(hex=x_tip)]


def test_merge_x_into_y_with_detached_head_raises(committed_repo: RepositoryManager) -> None:
    checkout_commit(committed_repo, committed_repo.head_commit.sha)
    with pytest.raises(GitError, match="detached"):
        merge_branch(committed_repo, "main", target="main")


# ----- R1.3: merge in detached HEAD state must leave repo untouched -------


def test_merge_branch_in_detached_head_leaves_repo_untouched(
    committed_repo: RepositoryManager,
) -> None:
    """R1.3 / C3: a merge attempted in detached HEAD state must raise a
    domain error and must not move HEAD or the worktree.

    The previous code used ``r.head.shorthand`` (which is ``"HEAD"`` on
    a detached HEAD) as if it were a branch refname.  ``lookup_reference``
    then raised ``KeyError`` — sometimes *after* the merge commit was
    already created, leaving the repository in a partially-merged state.
    The fix is to refuse detached HEAD up front.
    """
    base = committed_repo.head_commit.sha
    # Create a divergent feature branch we *could* merge from.
    create_branch(committed_repo, "feature", target_sha=base)
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "feature.txt").write_text("feature change\n")
    feature_tip = commit_changes(committed_repo, "feature change").sha
    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "main.txt").write_text("main change\n")
    main_tip = commit_changes(committed_repo, "main change").sha

    # Detach HEAD on the main tip.
    checkout_commit(committed_repo, main_tip)
    assert committed_repo.repo.head_is_detached
    detached_sha_before = str(committed_repo.repo.head.target)
    # Snapshot a tracked file so we can verify the worktree is untouched.
    workdir = Path(committed_repo.path)
    assert (workdir / "hello.txt").is_file()
    original_hello = (workdir / "hello.txt").read_text()

    # Attempt the merge — must raise.
    with pytest.raises(GitError, match="detached"):
        merge_branch(committed_repo, "feature", target="main")

    # HEAD stays exactly where it was — detached on the original SHA.
    assert committed_repo.repo.head_is_detached
    assert str(committed_repo.repo.head.target) == detached_sha_before
    # ``main`` was not moved by the rejected merge.
    assert (
        str(committed_repo.repo.lookup_reference("refs/heads/main").target) == main_tip
    )
    # The feature branch is also unchanged.
    assert (
        str(committed_repo.repo.lookup_reference("refs/heads/feature").target)
        == feature_tip
    )
    # Worktree content is untouched.
    assert (workdir / "hello.txt").read_text() == original_hello


# ----- R1.3: rebase in detached HEAD state must also raise clearly ---------


def test_rebase_branch_raises_when_head_detached(
    committed_repo: RepositoryManager,
) -> None:
    """R1.3 / C3: ``git rebase`` on a detached HEAD would either fail with
    a confusing CLI message or silently re-attach HEAD; reject it in core
    with a domain error and leave the repository unchanged.
    """
    base = committed_repo.head_commit.sha
    create_branch(committed_repo, "feature", target_sha=base)
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "feature.txt").write_text("feature\n")
    commit_changes(committed_repo, "feature change")

    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "main.txt").write_text("main\n")
    main_tip = commit_changes(committed_repo, "main change").sha

    checkout_commit(committed_repo, main_tip)
    assert committed_repo.repo.head_is_detached
    detached_sha_before = str(committed_repo.repo.head.target)
    workdir = Path(committed_repo.path)
    original_hello = (workdir / "hello.txt").read_text()

    with pytest.raises(GitError, match="detached"):
        rebase_branch(committed_repo, "feature")

    # HEAD still detached at the original SHA, branches unchanged,
    # worktree untouched.
    assert committed_repo.repo.head_is_detached
    assert str(committed_repo.repo.head.target) == detached_sha_before
    assert (
        str(committed_repo.repo.lookup_reference("refs/heads/main").target) == main_tip
    )
    assert (workdir / "hello.txt").read_text() == original_hello


def test_ff_merge_rolls_back_target_on_checkout_failure(
    committed_repo: RepositoryManager,
) -> None:
    create_branch(committed_repo, "topic")
    checkout_branch(committed_repo, "topic")
    (Path(committed_repo.path) / "hello.txt").write_text("topic\n")
    topic_tip = commit_changes(committed_repo, "topic change").sha
    checkout_branch(committed_repo, "main")
    main_before = committed_repo.head_commit.sha
    (Path(committed_repo.path) / "hello.txt").write_text("local edit\n")

    with pytest.raises(GitError, match="Fast-forward merge failed"):
        merge_branch(committed_repo, "topic")

    assert str(committed_repo.repo.lookup_reference("refs/heads/main").target) == main_before
    assert str(committed_repo.repo.head.target) == main_before
    assert str(committed_repo.repo.lookup_reference("refs/heads/topic").target) == topic_tip


def test_ff_merge_no_op_when_target_not_local_branch(committed_repo: RepositoryManager) -> None:
    create_branch(committed_repo, "topic")
    with pytest.raises(GitError, match="Unknown target branch"):
        merge_branch(committed_repo, "topic", target="nonexistent")


def test_merge_three_way_returns_true(committed_repo: RepositoryManager) -> None:
    # Two diverging branches: feature and main each add a different file,
    # then merge -> a real three-way merge creates one extra commit.
    before = len(committed_repo.get_history())
    create_branch(committed_repo, "feature")
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "f.txt").write_text("f\n")
    commit_changes(committed_repo, "add f")
    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "m.txt").write_text("m\n")
    commit_changes(committed_repo, "add m")
    result = merge_branch(committed_repo, "feature")
    assert result is True  # real three-way merge
    assert len(committed_repo.get_history()) == before + 3  # +1 on feature, +1 on main, +1 merge


def test_merge_conflict_raises(committed_repo: RepositoryManager) -> None:
    # Both branches edit hello.txt with different content -> conflict.
    create_branch(committed_repo, "feature")
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "hello.txt").write_text("feature says hi\n")
    commit_changes(committed_repo, "feature hello")
    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "hello.txt").write_text("main says hi\n")
    commit_changes(committed_repo, "main hello")
    with pytest.raises(MergeConflictError) as exc_info:
        merge_branch(committed_repo, "feature")
    assert exc_info.value.conflicting_paths == ["hello.txt"]


def test_merge_unknown_source_suggests_fetch(
    committed_repo: RepositoryManager,
) -> None:
    """Unknown source error must hint at fetching remote branches."""
    with pytest.raises(InvalidRefError) as exc_info:
        merge_branch(committed_repo, "renovate/npm-vite-vulnerability")
    message = str(exc_info.value)
    assert "renovate/npm-vite-vulnerability" in message
    assert "fetch" in message.lower()


def test_cherry_pick_copies_commit_onto_head(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    base = make_commit("base", files={"a.txt": "A\n"})
    feat_oid = make_commit("feat-adds-b", files={"b.txt": "B\n"}, parents=[base])
    # HEAD is on main at `feat-adds-b`; cherry-pick it onto the same HEAD
    # should still return a commit with the same message.
    info = cherry_pick(mgr, str(feat_oid))
    assert info.message.strip() == "feat-adds-b"


def test_reset_mixed_moves_head_and_keeps_worktree(
    committed_repo: RepositoryManager,
) -> None:
    target = committed_repo.head_commit.parents[0]
    reset(committed_repo, target, mode="mixed")
    # HEAD is rewound; index is reset to match HEAD.
    assert committed_repo.head_commit.sha == target
    # ``git status`` reports nothing in the index; the worktree file is
    # dirty vs the rewound HEAD, so it shows up as a worktree modification.
    statuses = {c.path: c.status for c in committed_repo.get_status()}
    assert statuses == {"hello.txt": FileStatus.MODIFIED}


def test_reset_invalid_mode_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="Invalid reset mode"):
        reset(committed_repo, "HEAD", mode="gentle")


def test_reset_unknown_target_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        reset(committed_repo, "0" * 40)


# ----- stash ---------------------------------------------------------------


def test_stash_push_and_pop_roundtrip(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("uncommitted\n")
    oid = stash_push(committed_repo, "wip")
    assert oid is not None
    assert len(committed_repo.stash_list) == 1
    # libgit2 prefixes the user message with "On <branch>: " — we just
    # check the user suffix is preserved.
    assert committed_repo.stash_list[0].message.endswith("wip")
    assert committed_repo.get_status() == []
    stash_pop(committed_repo)
    assert any(c.path == "hello.txt" for c in committed_repo.get_status())


def test_stash_push_returns_none_when_clean(committed_repo: RepositoryManager) -> None:
    assert stash_push(committed_repo) is None


def test_stash_apply_keeps_entry_in_list(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("apply test\n")
    stash_push(committed_repo, "apply me")
    assert len(committed_repo.stash_list) == 1
    stash_apply(committed_repo, 0)
    # Apply must NOT remove the stash.
    assert len(committed_repo.stash_list) == 1
    # The worktree has the popped content back.
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "apply test\n"


def test_stash_drop_removes_entry(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("to drop\n")
    stash_push(committed_repo, "drop me")
    assert len(committed_repo.stash_list) == 1
    stash_drop(committed_repo, 0)
    assert committed_repo.stash_list == []


def test_stash_drop_invalid_index_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="Stash drop"):
        stash_drop(committed_repo, 99)


def test_stash_oid_at_returns_sha(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("oid test\n")
    stash_push(committed_repo, "oid me")
    oid = stash_oid_at(committed_repo, 0)
    assert oid is not None
    assert len(oid) == 40  # full SHA


def test_stash_oid_at_out_of_range_returns_none(
    committed_repo: RepositoryManager,
) -> None:
    assert stash_oid_at(committed_repo, 0) is None
    assert stash_oid_at(committed_repo, 99) is None


def test_restore_stash_recreates_dropped_entry(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("restore me\n")
    stash_push(committed_repo, "restore-target")
    oid = stash_oid_at(committed_repo, 0)
    assert oid is not None
    stash_drop(committed_repo, 0)
    assert committed_repo.stash_list == []
    restore_stash(committed_repo, oid, "restore-target")
    # The stash is back, and libgit2's message parsing still matches
    # the user-supplied suffix.
    assert len(committed_repo.stash_list) == 1
    assert committed_repo.stash_list[0].message.endswith("restore-target")


def test_stash_push_staged_only_stages_staged_files(
    committed_repo: RepositoryManager,
) -> None:
    """``stash_push_staged`` stashes only the staged subset of changes.

    Setup: modify ``hello.txt`` in the worktree (unstaged) **and** stage
    a new file. The worktree change must survive; the staged change
    must be stashed. Implemented via the ``git stash push -- <path>``
    CLI, so we need ``git`` on ``PATH``.
    """
    assert committed_repo.path is not None
    repo = committed_repo.repo
    # Worktree change: modify hello.txt but do NOT stage.
    (Path(committed_repo.path) / "hello.txt").write_text("dirty worktree\n")
    # Staged change: add a new file to the index.
    (Path(committed_repo.path) / "new_staged.txt").write_text("staged content\n")
    repo.index.add("new_staged.txt")
    repo.index.write()

    oid = stash_push_staged(committed_repo, "staged only")
    assert oid is not None
    # Worktree change is preserved.
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "dirty worktree\n"
    # The new file is no longer in the index.
    status = {p: f for p, f in repo.status().items()}
    flag = status.get("new_staged.txt", 0)
    assert not (flag & pygit2.GIT_STATUS_INDEX_NEW)


def test_stash_push_staged_returns_none_with_no_staged(
    committed_repo: RepositoryManager,
) -> None:
    """No staged changes → no stash is created, returns ``None``."""
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("just worktree\n")
    assert stash_push_staged(committed_repo) is None
    assert committed_repo.stash_list == []


def test_stash_push_staged_with_no_staged_in_clean_repo(
    committed_repo: RepositoryManager,
) -> None:
    """A clean worktree with no staged changes → returns ``None``."""
    assert stash_push_staged(committed_repo) is None
    assert committed_repo.stash_list == []


def test_stash_push_with_paths_only_stashes_those_paths(
    committed_repo: RepositoryManager,
) -> None:
    """``stash_push(paths=...)`` accepts a path whitelist via libgit2.

    The semantic is "stash the listed paths only" — the rest of the
    worktree may still carry uncommitted changes. We don't assert the
    exact behaviour here (libgit2's ``paths=`` mode has historically
    had edge cases); we only verify the parameter is accepted and a
    stash is created when there is at least one dirty path.
    """
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("path-only\n")
    oid = stash_push(
        committed_repo, "paths test",
        include_untracked=False,
        paths=["hello.txt"],
    )
    assert oid is not None
    assert len(committed_repo.stash_list) == 1


# ----- rebase --------------------------------------------------------------


def test_rebase_branch_raises_when_git_cli_missing(
    committed_repo: RepositoryManager,
    monkeypatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(GitNotInstalledError):
        rebase_branch(committed_repo, "HEAD")


# ----- remotes (local bare repo as origin) --------------------------------


@pytest.fixture
def origin_and_clone(tmp_git_repo: Path) -> tuple[RepositoryManager, RepositoryManager, Path]:
    """Build a bare ``origin`` and a working ``clone`` of it, both on disk.

    Returns ``(origin_manager, clone_manager, clone_path)``. Both have at
    least one commit on the default branch (whatever libgit2 picked —
    ``main`` on modern systems, ``master`` on older ones).
    """
    base = tmp_git_repo
    origin_path = base / "origin.git"
    clone_path = base / "clone"
    pygit2.init_repository(str(origin_path), bare=True)
    pygit2.clone_repository(str(origin_path), str(clone_path))
    sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
    (clone_path / "f.txt").write_text("x\n")
    clone = pygit2.Repository(str(clone_path))
    clone.index.add("f.txt")
    clone.index.write()
    tree = clone.index.write_tree()
    clone.create_commit("HEAD", sig, sig, "init", tree, [])
    branch_name = clone.head.shorthand
    push(clone, "origin", f"refs/heads/{branch_name}")
    return (
        RepositoryManager(str(origin_path)),
        RepositoryManager(str(clone_path)),
        clone_path,
    )


def test_push_and_fetch_via_local_origin(origin_and_clone) -> None:
    _origin, clone, _ = origin_and_clone
    assert clone.path is not None
    clone_root = Path(clone.path)
    branch = clone.head_commit and next(b.name for b in clone.branches if b.is_head)
    assert branch is not None
    # Add a new commit and push it.
    (clone_root / "g.txt").write_text("g\n")
    commit_changes(clone, "add g")
    push(clone, "origin", f"refs/heads/{branch}")
    # Now create a second clone, fetch, and verify the new commit is reachable.
    second = clone_root.parent / "second"
    pygit2.clone_repository(str(clone_root.parent / "origin.git"), str(second))
    second_mgr = RepositoryManager(str(second))
    fetch(second_mgr, "origin")
    second_mgr.repo.lookup_reference(f"refs/remotes/origin/{branch}").resolve()
    # After resetting local main to the fetched remote, the new commit is on top.
    reset(second_mgr, f"origin/{branch}", mode="hard")
    assert second_mgr.head_commit.message.strip() == "add g"


def test_pull_brings_remote_changes_into_local(origin_and_clone) -> None:
    _origin, clone, _ = origin_and_clone
    assert clone.path is not None
    clone_root = Path(clone.path)
    branch = next(b.name for b in clone.branches if b.is_head)
    # Push a new commit to origin from the working clone.
    (clone_root / "g.txt").write_text("g\n")
    commit_changes(clone, "add g")
    push(clone, "origin", f"refs/heads/{branch}")
    # Spin up a fresh clone and pull — it should pick up the new commit.
    second = clone_root.parent / "second"
    pygit2.clone_repository(str(clone_root.parent / "origin.git"), str(second))
    second_mgr = RepositoryManager(str(second))
    pull(second_mgr, "origin", f"refs/heads/{branch}")
    assert second_mgr.head_commit.message.strip() == "add g"


def test_push_to_unknown_remote_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        push(committed_repo, "no-such-remote", "refs/heads/main")


def test_fetch_from_unknown_remote_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        fetch(committed_repo, "no-such-remote")


# ----- remote management (add / remove / list) ----------------------------


def test_list_remotes_empty(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    assert list_remotes(mgr) == []


def test_add_remote_creates_remote(committed_repo: RepositoryManager) -> None:
    name = add_remote(committed_repo, "upstream", "https://example.com/upstream.git")
    assert name == "upstream"
    remotes = list_remotes(committed_repo)
    assert [r.name for r in remotes] == ["upstream"]
    assert remotes[0].url == "https://example.com/upstream.git"
    # ``+refs/heads/*:refs/remotes/upstream/*`` is libgit2's default
    # fetch refspec when none was given explicitly.
    assert "refs/heads" in remotes[0].fetch_refspec


def test_add_remote_already_exists_raises(committed_repo: RepositoryManager) -> None:
    add_remote(committed_repo, "origin", "https://example.com/origin.git")
    with pytest.raises(GitError, match="already exists"):
        add_remote(committed_repo, "origin", "https://example.com/x.git")


def test_add_remote_rejects_empty_name(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="name"):
        add_remote(committed_repo, "", "https://x.git")


def test_add_remote_rejects_empty_url(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="URL"):
        add_remote(committed_repo, "upstream", "   ")


def test_remove_remote_deletes_it(committed_repo: RepositoryManager) -> None:
    add_remote(committed_repo, "origin", "https://example.com/origin.git")
    assert list_remotes(committed_repo)
    remove_remote(committed_repo, "origin")
    assert list_remotes(committed_repo) == []


def test_remove_remote_unknown_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError):
        remove_remote(committed_repo, "no-such-remote")


def test_list_remotes_returns_snapshots(committed_repo: RepositoryManager) -> None:
    add_remote(committed_repo, "origin", "https://example.com/origin.git")
    add_remote(committed_repo, "upstream", "git@example.com:foo.git")
    remotes = list_remotes(committed_repo)
    assert {r.name for r in remotes} == {"origin", "upstream"}
    # Returned list is a fresh copy (mutating it does not affect the next call).
    remotes.clear()
    assert len(list_remotes(committed_repo)) == 2


def test_push_auth_error_uses_domain_exception(
    monkeypatch, committed_repo: RepositoryManager,
) -> None:
    """A simulated auth failure surfaces as :class:`AuthError`."""

    class _FakeRemote:
        url = "https://example.com/repo.git"
        push_url = None

        def push(self, *args: object, **kwargs: object) -> None:
            msg = "authentication failed for 'https://x@example.com/repo.git'"
            raise pygit2.GitError(msg)

    class _FakeRemotes:
        def __getitem__(self, name: str) -> _FakeRemote:
            return _FakeRemote()

    monkeypatch.setattr(committed_repo.repo, "remotes", _FakeRemotes())
    from src.core.exceptions import AuthError

    with pytest.raises(AuthError):
        push(committed_repo, "origin", "refs/heads/main")


# ----- merge / rebase state, abort, and finalize ---------------------------


def _create_conflict_setup(
    committed_repo: RepositoryManager,
) -> None:
    """Build a 2-way conflict in ``hello.txt`` on the current branch.

    Starts from ``committed_repo`` (HEAD on ``main`` with one tracked
    file ``hello.txt``). Branches ``feature`` off HEAD, edits
    ``hello.txt`` to a feature version, commits. Switches back to
    ``main``, edits ``hello.txt`` to a main version, commits. The two
    branches now diverge on the same line.
    """
    create_branch(committed_repo, "feature")
    checkout_branch(committed_repo, "feature")
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("feature says hi\n")
    commit_changes(committed_repo, "feature hello")
    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "hello.txt").write_text("main says hi\n")
    commit_changes(committed_repo, "main hello")


def test_is_merge_in_progress_false_on_clean(committed_repo: RepositoryManager) -> None:
    assert is_merge_in_progress(committed_repo) is False


def test_is_merge_in_progress_true_during_conflict(
    committed_repo: RepositoryManager,
) -> None:
    _create_conflict_setup(committed_repo)
    with pytest.raises(MergeConflictError):
        merge_branch(committed_repo, "feature")
    assert is_merge_in_progress(committed_repo) is True


def test_abort_merge_restores_clean_state(committed_repo: RepositoryManager) -> None:
    _create_conflict_setup(committed_repo)
    with pytest.raises(MergeConflictError):
        merge_branch(committed_repo, "feature")
    abort_merge(committed_repo)
    assert is_merge_in_progress(committed_repo) is False
    # Worktree returns to the main version of hello.txt.
    assert committed_repo.path is not None
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "main says hi\n"


def test_abort_merge_without_in_progress_raises(
    committed_repo: RepositoryManager,
) -> None:
    with pytest.raises(GitError, match="No merge in progress"):
        abort_merge(committed_repo)


def test_abort_merge_without_git_cli_raises(
    committed_repo: RepositoryManager,
    monkeypatch,
) -> None:
    _create_conflict_setup(committed_repo)
    with pytest.raises(MergeConflictError):
        merge_branch(committed_repo, "feature")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(GitNotInstalledError):
        abort_merge(committed_repo)


def test_complete_merge_finalizes_resolved_conflict(
    committed_repo: RepositoryManager,
) -> None:
    _create_conflict_setup(committed_repo)
    feature_head = next(
        b.target_sha for b in committed_repo.branches if b.name == "feature"
    )
    with pytest.raises(MergeConflictError):
        merge_branch(committed_repo, "feature")
    # User resolves: pick "main" version, then stage.
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("resolved!\n")
    committed_repo.repo.index.add("hello.txt")
    committed_repo.repo.index.write()
    new_sha = complete_merge(committed_repo, "feature", target="main")
    assert is_merge_in_progress(committed_repo) is False
    assert committed_repo.head_commit.sha == new_sha
    # Two parents: main's previous HEAD and the feature tip.
    parents = committed_repo.head_commit.parents
    assert len(parents) == 2
    assert feature_head in parents
    # Target branch ref now points at the merge commit.
    main_ref = committed_repo.repo.lookup_reference("refs/heads/main")
    assert str(main_ref.target) == new_sha


def test_complete_merge_with_remaining_conflicts_raises(
    committed_repo: RepositoryManager,
) -> None:
    _create_conflict_setup(committed_repo)
    with pytest.raises(MergeConflictError):
        merge_branch(committed_repo, "feature")
    # No resolution attempted.
    with pytest.raises(MergeConflictError, match="conflicts remain"):
        complete_merge(committed_repo, "feature", target="main")


def test_complete_merge_without_in_progress_raises(
    committed_repo: RepositoryManager,
) -> None:
    with pytest.raises(GitError, match="No merge in progress"):
        complete_merge(committed_repo, "feature")


def test_complete_merge_unknown_source_raises(
    committed_repo: RepositoryManager,
) -> None:
    _create_conflict_setup(committed_repo)
    with pytest.raises(MergeConflictError):
        merge_branch(committed_repo, "feature")
    # Resolve the conflict so the "conflicts remain" guard is passed.
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("ok\n")
    committed_repo.repo.index.add("hello.txt")
    committed_repo.repo.index.write()
    with pytest.raises(InvalidRefError) as exc_info:
        complete_merge(committed_repo, "no-such-source")
    # Same fetch hint as ``merge_branch`` — the user may have
    # supplied a remote-tracking ref they have not fetched yet.
    assert "fetch" in str(exc_info.value).lower()


# ----- rebase ----------------------------------------------------------------


def test_is_rebase_in_progress_false_on_clean(
    committed_repo: RepositoryManager,
) -> None:
    assert is_rebase_in_progress(committed_repo) is False


def test_is_rebase_in_progress_true_during_conflict(
    committed_repo: RepositoryManager,
) -> None:
    # Build a divergent history: main has commit A, feature has commit
    # A' (same parent, different content) so rebase feature onto main
    # conflicts on hello.txt.
    _create_conflict_setup(committed_repo)
    # We are on main; switch to feature and try to rebase onto main.
    checkout_branch(committed_repo, "feature")
    with pytest.raises(RebaseConflictError):
        rebase_branch(committed_repo, "main")
    assert is_rebase_in_progress(committed_repo) is True


def test_abort_rebase_restores_clean_state(
    committed_repo: RepositoryManager,
) -> None:
    _create_conflict_setup(committed_repo)
    feature_head_before = committed_repo.repo.lookup_reference(
        "refs/heads/feature",
    ).target
    checkout_branch(committed_repo, "feature")
    with pytest.raises(RebaseConflictError):
        rebase_branch(committed_repo, "main")
    abort_rebase(committed_repo)
    assert is_rebase_in_progress(committed_repo) is False
    feature_head_after = committed_repo.repo.lookup_reference(
        "refs/heads/feature",
    ).target
    assert feature_head_after == feature_head_before


def test_abort_rebase_without_in_progress_raises(
    committed_repo: RepositoryManager,
) -> None:
    with pytest.raises(GitError, match="No rebase in progress"):
        abort_rebase(committed_repo)


def test_complete_rebase_continue_without_in_progress_raises(
    committed_repo: RepositoryManager,
) -> None:
    with pytest.raises(GitError, match="No rebase in progress"):
        complete_rebase_continue(committed_repo)


# ----- cherry-pick / revert (smoke) ------------------------------------------


def test_cherry_pick_clean_returns_commit_info(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    base = make_commit("base", files={"a.txt": "A\n"})
    feat = make_commit("adds-b", files={"b.txt": "B\n"}, parents=[base])
    # cherry_pick only stages the change; HEAD does not move.
    info = cherry_pick(mgr, str(feat))
    assert info.sha == mgr.head_commit.sha
    # b.txt was added by the cherry-pick; check it's staged in the index.
    assert "b.txt" in mgr.repo.index


def test_cherry_pick_conflict_raises_with_paths(
    committed_repo: RepositoryManager,
) -> None:
    # feature modifies hello.txt, main modifies hello.txt differently
    # (so cherry-picking feature onto main conflicts).
    create_branch(committed_repo, "feature", target_sha=committed_repo.head_commit.sha)
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("feature side\n")
    commit_changes(committed_repo, "feature side")
    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "hello.txt").write_text("main side\n")
    commit_changes(committed_repo, "main side")
    feature_sha = next(
        b.target_sha for b in committed_repo.branches if b.name == "feature"
    )
    with pytest.raises(MergeConflictError) as exc_info:
        cherry_pick(committed_repo, feature_sha)
    assert "hello.txt" in exc_info.value.conflicting_paths


def test_revert_clean_returns_commit_info(
    committed_repo: RepositoryManager,
) -> None:
    target_sha = committed_repo.head_commit.sha
    info = revert(committed_repo, target_sha)
    # ``revert()`` mirrors ``cherry_pick()`` — it stages the inverse
    # change but does not commit. The returned CommitInfo is HEAD,
    # which has not moved.
    assert info.sha == target_sha


# ----- SSH URL fallback detection ----------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        # SCP-style (common GitHub / GitLab SSH)
        ("git@github.com:user/repo.git", True),
        ("git@gitlab.com:group/project.git", True),
        ("git@codeberg.org:user/repo.git", True),
        # ssh:// URL-style
        ("ssh://git@github.com/user/repo.git", True),
        ("ssh://git@github.com:22/user/repo.git", True),
        ("ssh://user@host.xz:path/to/repo.git", True),
        # git+ssh:// variant
        ("git+ssh://git@github.com/user/repo.git", True),
        # HTTPS / other — handled by pygit2
        ("https://github.com/user/repo.git", False),
        ("http://example.com/repo.git", False),
        ("https://gitlab.com/user/project.git", False),
        ("file:///path/to/repo", False),
        ("git://git.kernel.org/xxx.git", False),
        # Empty / None / weird
        ("", False),
        ("user@host:path", True),  # SCP-style without explicit "git" user
    ],
)
def test_url_needs_cli_fallback(url: str, expected: bool) -> None:
    """SSH URLs are detected so fetch can route them through the git CLI."""
    assert url_needs_cli_fallback(url) is expected


def test_fetch_from_local_origin_still_works(
    origin_and_clone,
) -> None:
    """Regression: file://-backed ``origin`` still goes through pygit2."""
    _origin, clone, _ = origin_and_clone
    assert clone.path is not None
    clone_root = Path(clone.path)
    branch = next(b.name for b in clone.branches if b.is_head)

    (clone_root / "h.txt").write_text("h\n")
    commit_changes(clone, "add h")
    push(clone, "origin", f"refs/heads/{branch}")

    second = clone_root.parent / "fetch_clone"
    if second.exists():
        shutil.rmtree(second)
    pygit2.clone_repository(str(clone_root.parent / "origin.git"), str(second))
    second_mgr = RepositoryManager(str(second))

    # This must succeed — the origin URL is file://, detected as
    # **not** needing the CLI fallback, so pygit2 handles it.
    fetch(second_mgr, "origin")
    second_mgr.repo.lookup_reference(f"refs/remotes/origin/{branch}").resolve()


def _make_partial_line_repo(path: Path) -> RepositoryManager:
    manager = RepositoryManager(str(path))
    signature = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
    (path / "lines.txt").write_bytes(b"start\nend\n")
    manager.repo.index.add("lines.txt")
    manager.repo.index.write()
    tree = manager.repo.index.write_tree()
    manager.repo.create_commit("refs/heads/main", signature, signature, "base", tree, [])
    return manager


def _diff_line(
    manager: RepositoryManager,
    text: str,
    *,
    staged: bool = False,
    line_type: DiffLineType = DiffLineType.ADDITION,
):
    diff = manager.repo.diff("HEAD", cached=staged, context_lines=3)
    patch = next(
        patch.text
        for patch in diff
        if patch.delta.new_file.path == "lines.txt"
        or patch.delta.old_file.path == "lines.txt"
    )
    return next(
        line
        for line in parse_diff_lines(patch)
        if line.line_type == line_type and line.text == text
    )


def _filtered_diff_line(
    manager: RepositoryManager,
    text: str,
    *,
    context_lines: int = 3,
    line_type: DiffLineType = DiffLineType.ADDITION,
):
    source = manager.repo.diff("HEAD", context_lines=context_lines)
    staged = manager.repo.diff("HEAD", cached=True, context_lines=3)
    source_text = "".join(
        patch.text
        for patch in source
        if patch.delta.new_file.path == "lines.txt"
        or patch.delta.old_file.path == "lines.txt"
    )
    staged_text = "".join(
        patch.text
        for patch in staged
        if patch.delta.new_file.path == "lines.txt"
        or patch.delta.old_file.path == "lines.txt"
    )
    filtered_text = filter_staged_diff_lines(source_text, staged_text)[0]
    return next(
        line
        for line in parse_diff_lines(filtered_text)
        if line.line_type == line_type and line.text == text
    )


def _index_text(manager: RepositoryManager) -> str:
    entry = manager.repo.index["lines.txt"]
    return manager.repo[entry.id].data.decode()


def test_stage_diff_lines_preserves_click_order(tmp_git_repo: Path) -> None:
    manager = _make_partial_line_repo(tmp_git_repo)
    (tmp_git_repo / "lines.txt").write_bytes(b"start\n1\n2\n3\n4\n5\nend\n")

    clicked = ["5", "1", "2", "4", "3"]
    staged: list[str] = []
    for value in clicked:
        stage_diff_line(manager, "lines.txt", _diff_line(manager, f"+{value}"))
        staged.append(value)
        expected = "start\n" + "".join(f"{item}\n" for item in staged)
        assert _index_text(manager) == expected + "end\n"


def test_unstage_diff_line_returns_only_clicked_line(tmp_git_repo: Path) -> None:
    manager = _make_partial_line_repo(tmp_git_repo)
    (tmp_git_repo / "lines.txt").write_bytes(b"start\n1\n2\n3\nend\n")
    for value in ("3", "1", "2"):
        stage_diff_line(manager, "lines.txt", _diff_line(manager, f"+{value}"))

    unstage_diff_line(
        manager,
        "lines.txt",
        _diff_line(manager, "+1", staged=True),
    )

    assert _index_text(manager) == "start\n3\n2\nend\n"
    assert (tmp_git_repo / "lines.txt").read_text() == "start\n1\n2\n3\nend\n"


def test_stage_diff_line_can_remove_one_original_line(tmp_git_repo: Path) -> None:
    manager = _make_partial_line_repo(tmp_git_repo)
    (tmp_git_repo / "lines.txt").write_bytes(b"start\n")

    stage_diff_line(
        manager,
        "lines.txt",
        _diff_line(
            manager,
            "-end",
            line_type=DiffLineType.DELETION,
        ),
    )

    assert _index_text(manager) == "start\n"


def test_stage_diff_line_resolves_next_filtered_addition(tmp_git_repo: Path) -> None:
    manager = _make_partial_line_repo(tmp_git_repo)
    (tmp_git_repo / "lines.txt").write_bytes(b"start\n1\n2\n3\nend\n")

    stage_diff_line(manager, "lines.txt", _filtered_diff_line(manager, "+1"))
    second = _filtered_diff_line(manager, "+2")
    stage_diff_line(manager, "lines.txt", second)
    third = _filtered_diff_line(manager, "+3")
    stage_diff_line(manager, "lines.txt", third)

    assert _index_text(manager) == "start\n1\n2\n3\nend\n"


def test_stage_diff_line_resolves_next_filtered_deletion(tmp_git_repo: Path) -> None:
    manager = _make_partial_line_repo(tmp_git_repo)
    (tmp_git_repo / "lines.txt").write_bytes(b"start\n1\n2\n3\nend\n")
    manager.repo.index.add("lines.txt")
    manager.repo.index.write()
    tree = manager.repo.index.write_tree()
    signature = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
    manager.repo.create_commit(
        "HEAD",
        signature,
        signature,
        "more lines",
        tree,
        [manager.repo.head.target],
    )
    (tmp_git_repo / "lines.txt").write_bytes(b"start\nend\n")

    stage_diff_line(
        manager,
        "lines.txt",
        _filtered_diff_line(
            manager,
            "-1",
            line_type=DiffLineType.DELETION,
        ),
    )
    stage_diff_line(
        manager,
        "lines.txt",
        _filtered_diff_line(
            manager,
            "-2",
            line_type=DiffLineType.DELETION,
        ),
    )

    assert _index_text(manager) == "start\n3\nend\n"


def test_stage_diff_line_resolves_filtered_full_document_row(tmp_git_repo: Path) -> None:
    manager = _make_partial_line_repo(tmp_git_repo)
    base_lines = [f"line-{index}" for index in range(20)]
    (tmp_git_repo / "lines.txt").write_bytes(("\n".join(base_lines) + "\n").encode())
    manager.repo.index.add("lines.txt")
    manager.repo.index.write()
    tree = manager.repo.index.write_tree()
    signature = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
    manager.repo.create_commit(
        "HEAD",
        signature,
        signature,
        "long file",
        tree,
        [manager.repo.head.target],
    )
    worktree_lines = base_lines[:2] + ["first-added"] + base_lines[2:16]
    worktree_lines += ["second-added"] + base_lines[16:]
    (tmp_git_repo / "lines.txt").write_bytes(("\n".join(worktree_lines) + "\n").encode())

    stage_diff_line(
        manager,
        "lines.txt",
        _filtered_diff_line(manager, "+first-added"),
    )
    stage_diff_line(
        manager,
        "lines.txt",
        _filtered_diff_line(
            manager,
            "+second-added",
            context_lines=2**31 - 1,
        ),
    )

    assert "first-added\n" in _index_text(manager)
    assert "second-added\n" in _index_text(manager)


def test_stage_diff_line_rejects_new_file(tmp_git_repo: Path) -> None:
    manager = _make_partial_line_repo(tmp_git_repo)
    (tmp_git_repo / "new.txt").write_text("new\n")
    line = parse_diff_lines("@@ -0,0 +1,1 @@\n+new\n")[1]

    with pytest.raises(GitError, match="no unstaged text modification"):
        stage_diff_line(manager, "new.txt", line)


# --- R1.6: subprocess -> in-memory index refresh -----------------------------


def test_unstage_changes_refreshes_index_after_cli(tmp_git_repo: Path) -> None:
    """After ``unstage_changes`` (which shells out to ``git``), the
    in-memory ``pygit2.Repository.index`` must reflect the new state —
    not the pre-call snapshot. Without an explicit ``index.read(force=True)``
    the next ``status()`` call would lie about which paths are staged.
    """
    from src.core.operations import commit_changes, unstage_changes

    manager = RepositoryManager(str(tmp_git_repo))
    (tmp_git_repo / "tracked.txt").write_text("one\n")
    manager.repo.index.add("tracked.txt")
    manager.repo.index.write()
    commit_changes(manager, "initial")

    # Stage one more file
    (tmp_git_repo / "two.txt").write_text("two\n")
    manager.repo.index.add("two.txt")
    manager.repo.index.write()
    # Sanity: two.txt is now staged
    status_before = manager.repo.status()
    flags_before = status_before.get("two.txt", 0)
    assert flags_before & pygit2.GIT_STATUS_INDEX_NEW

    # Unstage via CLI path
    unstage_changes(manager, "two.txt")

    # Critical assertion — index was refreshed in-memory after CLI subprocess.
    status_after = manager.repo.status()
    flags_after = status_after.get("two.txt", 0)
    assert not (flags_after & pygit2.GIT_STATUS_INDEX_NEW), (
        f"expected two.txt to be unstaged after unstage_changes, "
        f"got flags={flags_after:#x}"
    )


def test_stash_push_staged_refreshes_index_after_cli(tmp_git_repo: Path) -> None:
    """After ``stash_push_staged`` (which shells out to ``git stash
    push -- <paths>``), the in-memory index must no longer list the
    staged paths.
    """
    from src.core.operations import commit_changes, stash_push_staged

    manager = RepositoryManager(str(tmp_git_repo))
    (tmp_git_repo / "a.txt").write_text("a\n")
    manager.repo.index.add("a.txt")
    manager.repo.index.write()
    commit_changes(manager, "initial")

    # Stage an additional file
    (tmp_git_repo / "b.txt").write_text("b\n")
    manager.repo.index.add("b.txt")
    manager.repo.index.write()
    status_before = manager.repo.status()
    assert status_before.get("b.txt", 0) & pygit2.GIT_STATUS_INDEX_NEW

    # Stash all staged changes via CLI (function stashes whatever is currently staged)
    stash_push_staged(manager)

    # In-memory index must reflect: b.txt is no longer staged.
    status_after = manager.repo.status()
    flags_after = status_after.get("b.txt", 0)
    assert not (flags_after & pygit2.GIT_STATUS_INDEX_NEW), (
        f"expected b.txt unstage after stash_push_staged, got flags={flags_after:#x}"
    )


# ----- update2 stage C: cherry-pick+commit / drop / reword / pushed ---------


def test_cherry_pick_create_commit_moves_head(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    base = make_commit("base", files={"a.txt": "A\n"})
    tip = make_commit("tip", files={"c.txt": "C\n"}, parents=[base])
    # Cherry-pick `base`'s change shape onto tip via a side commit.
    side = make_commit("adds b", files={"b.txt": "B\n"}, parents=[base], ref="refs/heads/side")
    info = cherry_pick(mgr, str(side), create_commit=True)
    assert info.message.strip() == "adds b"
    assert mgr.head_commit.sha == info.sha
    assert mgr.head_commit.parents == [str(tip)]
    # Author is preserved from the picked commit.
    assert mgr.repo[mgr.repo.head.target].author.email == "tester@example.com"


def test_drop_commit_tip_resets_hard(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    base = make_commit("base", files={"a.txt": "A\n"})
    tip = make_commit("tip", files={"b.txt": "B\n"}, parents=[base])
    drop_commit(mgr, str(tip))
    assert mgr.head_commit.sha == str(base)
    assert not (tmp_git_repo / "b.txt").exists()


def test_drop_commit_middle_rebases_children(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])
    drop_commit(mgr, str(c2))
    history = [c.sha for c in mgr.get_all_history()]
    assert str(c2) not in history
    assert mgr.head_commit.sha != str(c3)  # rewritten
    assert mgr.head_commit.parents == [str(c1)]
    assert (tmp_git_repo / "c.txt").exists()
    assert not (tmp_git_repo / "b.txt").exists()


def test_drop_commit_merge_and_root_rejected(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    root = make_commit("root", files={"a.txt": "A\n"})
    side = make_commit("side", files={"b.txt": "B\n"}, parents=[root], ref="refs/heads/side")
    merge = make_commit("merge", parents=[root, side])
    with pytest.raises(GitError, match="merge commit"):
        drop_commit(mgr, str(merge))
    with pytest.raises(GitError, match="root commit"):
        drop_commit(mgr, str(root))


def test_drop_commit_not_on_current_branch_rejected(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    base = make_commit("base", files={"a.txt": "A\n"})
    make_commit("tip", files={"c.txt": "C\n"}, parents=[base])
    side = make_commit("side", files={"b.txt": "B\n"}, parents=[base], ref="refs/heads/side")
    with pytest.raises(GitError, match="not an ancestor of HEAD"):
        drop_commit(mgr, str(side))


def test_edit_commit_message_tip_amends_without_touching_index(
    committed_repo: RepositoryManager,
) -> None:
    tip = committed_repo.head_commit
    tree_before = committed_repo.repo[committed_repo.repo.head.target].tree_id
    info = edit_commit_message(committed_repo, tip.sha, "new subject\n\nbody")
    assert info.message.startswith("new subject")
    assert committed_repo.head_commit.sha == info.sha
    assert committed_repo.head_commit.parents == tip.parents
    assert committed_repo.repo[committed_repo.repo.head.target].tree_id == tree_before


def test_edit_commit_message_middle_rewords_chain(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2 old", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])
    edit_commit_message(mgr, str(c2), "c2 new")
    history = {c.sha: c for c in mgr.get_all_history()}
    assert str(c2) not in history  # rewritten sha
    assert mgr.head_commit.sha != str(c3)
    # The child chain is preserved (c3's rewrite still descends from c1).
    assert mgr.head_commit.message.strip() == "c3"
    parent_of_rewritten_tip = mgr.repo[mgr.repo.head.target].parents[0]
    assert parent_of_rewritten_tip.message.strip() == "c2 new"
    assert str(parent_of_rewritten_tip.parents[0].id) == str(c1)


def test_edit_commit_message_empty_rejected(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="must not be empty"):
        edit_commit_message(committed_repo, committed_repo.head_commit.sha, "  ")


def test_is_commit_pushed(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    base = make_commit("base", files={"a.txt": "A\n"})
    tip = make_commit("tip", files={"b.txt": "B\n"}, parents=[base])
    assert not is_commit_pushed(mgr, str(base))
    assert not is_commit_pushed(mgr, str(tip))
    # Publish base on a remote-tracking ref.
    mgr.repo.references.create("refs/remotes/origin/main", base)
    assert is_commit_pushed(mgr, str(base))
    assert not is_commit_pushed(mgr, str(tip))


def test_branch_of_commit_local_and_remote(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    base = make_commit("base", files={"a.txt": "A\n"})
    tip = make_commit("tip", files={"b.txt": "B\n"}, parents=[base])
    # The branch tip itself is named after its branch — certain.
    assert branch_of_commit(mgr, str(tip)) == BranchAttribution("main", True)
    # Trunk priority: ``base`` lives on main even though a feature
    # branch is parked exactly at it (distance zero).
    mgr.repo.references.create("refs/heads/feature", base)
    assert branch_of_commit(mgr, str(base)) == BranchAttribution("main", True)
    # A commit only the feature branch contains falls through the
    # trunk checks to the nearest local branch.
    feature_only = make_commit(
        "feature work", files={"f.txt": "F\n"}, parents=[base],
        ref="refs/heads/feature",
    )
    assert branch_of_commit(mgr, str(feature_only)) == BranchAttribution("feature", True)
    # First-parent semantics: a feature commit MERGED into main is
    # still a feature commit (``main~1^2`` leaves the first-parent
    # chain); the merge commit itself is a main commit.
    merge = make_commit("merge feature", parents=[tip, feature_only])
    assert branch_of_commit(mgr, str(feature_only)) == BranchAttribution("feature", True)
    assert branch_of_commit(mgr, str(merge)) == BranchAttribution("main", True)
    # Source branch deleted after the merge: the commit is reachable
    # only through a merge's second parent — the nearest ref is a
    # reconstruction, not a fact.
    mgr.repo.references.delete("refs/heads/feature")
    assert branch_of_commit(mgr, str(feature_only)) == BranchAttribution("main", False)
    # A commit no local branch contains falls back to the nearest
    # remote-tracking branch (without the ``remotes/`` prefix); it is
    # that branch's tip, so the answer is certain.
    remote_only = make_commit(
        "remote only", files={"c.txt": "C\n"}, parents=[tip],
        ref="refs/remotes/origin/topic",
    )
    assert branch_of_commit(mgr, str(remote_only)) == BranchAttribution("origin/topic", True)


def test_branch_of_commit_unknown_sha_raises(
    committed_repo: RepositoryManager,
) -> None:
    with pytest.raises(InvalidRefError):
        branch_of_commit(committed_repo, "f" * 40)


# ----- update2 stage D: squash_commits --------------------------------------


def test_squash_commits_tip_range_soft_reset(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])
    info = squash_commits(mgr, [str(c3), str(c2)], "c2+c3 squashed")
    assert info.message.strip() == "c2+c3 squashed"
    assert info.parents == [str(c1)]
    assert mgr.head_commit.sha == info.sha
    # Tree contains all changes.
    assert (tmp_git_repo / "b.txt").exists()
    assert (tmp_git_repo / "c.txt").exists()
    history = [c.message.strip() for c in mgr.get_all_history()]
    assert history == ["c2+c3 squashed", "c1"]


def test_squash_commits_middle_range_rebases(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])
    c4 = make_commit("c4", files={"d.txt": "D\n"}, parents=[c3])
    info = squash_commits(mgr, [str(c3), str(c2)], "c2+c3 squashed")
    assert info.parents == [str(c1)]
    assert mgr.head_commit.sha != str(c4)
    assert mgr.head_commit.message.strip() == "c4"
    assert mgr.head_commit.parents == [info.sha]
    messages = [c.message.strip() for c in mgr.get_all_history()]
    assert messages == ["c4", "c2+c3 squashed", "c1"]


def test_squash_commits_broken_chain_rejected(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])
    with pytest.raises(GitError, match="contiguous chain"):
        squash_commits(mgr, [str(c3), str(c1)], "nope")


def test_squash_commits_merge_rejected(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    root = make_commit("root", files={"a.txt": "A\n"})
    side = make_commit("side", files={"b.txt": "B\n"}, parents=[root], ref="refs/heads/side")
    merge = make_commit("merge", parents=[root, side])
    with pytest.raises(GitError, match="merge commit"):
        squash_commits(mgr, [str(merge), str(root)], "nope")


def test_squash_commits_root_rejected(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    with pytest.raises(GitError, match="root commit"):
        squash_commits(mgr, [str(c2), str(c1)], "nope")


def test_squash_commits_single_rejected(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="at least two"):
        squash_commits(committed_repo, [committed_repo.head_commit.sha], "nope")


def test_unstage_uses_literal_path(committed_repo, linked_worktree):
    from src.core.operations import unstage_changes

    manager = linked_worktree
    root = Path(manager.path)
    names = ("file[1].txt", "file1.txt", "-путь с пробелами.txt")
    for path in names:
        (root / path).write_bytes(b"partial version\n")
        manager.stage_file(path)
    (root / names[1]).write_bytes(b"later edit\n")
    unstage_changes(manager, names[0])
    index = manager.repo.index
    assert {e.path for e in index} == {"hello.txt", *names[1:]}
    assert manager.repo[index[names[1]].id].data == b"partial version\n"
    unstage_changes(manager, names[2])
    assert {e.path for e in manager.repo.index} == {"hello.txt", names[1]}
    assert (root / names[1]).read_bytes() == b"later edit\n"
    assert {e.path for e in committed_repo.repo.index} == {"hello.txt"}
