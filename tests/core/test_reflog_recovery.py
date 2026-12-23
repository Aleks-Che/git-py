"""Reflog recovery may add one branch, never change the active checkout."""
from pathlib import Path

import pytest
from src.core import reflog_recovery
from src.core.exceptions import GitError
from src.core.reflog_recovery import recover_branch, undo_recovery
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git


def _git_at(root, *args):
    return _git(str(root), [
        "-c", "user.name=Tester", "-c", "user.email=t@example.org",
        "-c", "commit.gpgsign=false", *args,
    ]).strip().decode()


def _checkout(repo):
    admin = Path(repo.storage.path)
    root = Path(repo.path)
    return (
        repo.head_info(), (admin / "HEAD").read_bytes(), (admin / "index").read_bytes(),
        (admin / "logs" / "HEAD").read_bytes(), (root / "hello.txt").read_bytes(),
        (root / "untracked.txt").read_bytes(),
    )


def _check_preserves_changes(manager, old):
    root = Path(manager.path)
    (root / "hello.txt").write_bytes(b"staged\n")
    _git_at(root, "add", "hello.txt")
    (root / "hello.txt").write_bytes(b"unstaged\n")
    (root / "untracked.txt").write_bytes(b"untracked")
    before = _checkout(manager)
    name = "restore/вершина"
    version = recover_branch(manager, name, old)
    assert _git_at(root, "show-ref", "--hash", "--verify", f"refs/heads/{name}") == old
    assert _checkout(manager) == before
    undo_recovery(manager, name, old, version)
    assert _checkout(manager) == before


def test_reset_in_detached_linked_checkout_preserves_both_indexes(
    committed_repo, linked_worktree,
):
    root = Path(linked_worktree.path)
    old = linked_worktree.head_info()[0]
    parent_index = Path(committed_repo.repo.path) / "index"
    before = parent_index.read_bytes()
    _git_at(root, "switch", "--detach")
    _git_at(root, "reset", "--mixed", "HEAD~1")
    assert _git_at(root, "rev-parse", "HEAD@{1}") == old
    _check_preserves_changes(linked_worktree, old)
    assert parent_index.read_bytes() == before and committed_repo.head_info()[0] == old


def test_recover_original_after_real_rebase_and_reopening(tmp_path):
    root = tmp_path / "новый проект"
    _git_at(tmp_path, "init", "-b", "main", str(root))
    for branch in ("base", "topic", "main"):
        if branch == "topic":
            _git_at(root, "switch", "-c", "topic")
        elif branch == "main":
            _git_at(root, "switch", "main")
        (root / branch).write_bytes(b"file")
        _git_at(root, "add", branch)
        _git_at(root, "commit", "-m", branch)
    old = _git_at(root, "rev-parse", "topic")
    _git_at(root, "rebase", "main", "topic")
    assert old != _git_at(root, "rev-parse", "HEAD")
    assert old == _git_at(root, "rev-parse", "topic@{1}")
    manager = RepositoryManager(str(root))
    try:
        _check_preserves_changes(manager, old)
    finally:
        manager.close()


def test_sha256_requires_all_64_digits(repo256):
    _git_at(repo256, "commit", "--allow-empty", "-m", "base")
    _git_at(repo256, "commit", "--allow-empty", "-m", "tip")
    old = _git_at(repo256, "rev-parse", "HEAD")
    _git_at(repo256, "reset", "--mixed", "HEAD~1")
    repo = RepositoryManager(str(repo256))
    try:
        assert len(old) == 64
        with pytest.raises(GitError):
            recover_branch(repo, "prefix", old[:40])
        _check_preserves_changes(repo, old)
    finally:
        repo.close()


@pytest.mark.parametrize("name", [
    "HEAD", "@", "refs/heads/another", "-force", "@{-1}", "", "bad..name",
    "bad name", "bad\0name", "a" * 40, "../outside",
])
def test_invalid_local_name(committed_repo, name):
    repo = committed_repo
    with pytest.raises(GitError):
        recover_branch(repo, name, repo.head_info()[0])
    assert list(repo.repo.branches.local) == ["main"]


@pytest.mark.parametrize("revision", [
    "HEAD", "main", "HEAD@{1}", "HEAD~", "@", "--all", "a" * 39, "0" * 40, "a" * 64,
])
def test_no_revision_resolution(committed_repo, revision):
    with pytest.raises(GitError):
        recover_branch(committed_repo, "saved", revision)
    assert not committed_repo.repo.lookup_branch("saved")


def test_reject_tree_and_tag_even_when_they_peel_to_commit(committed_repo):
    repo = committed_repo
    _git_at(repo.path, "tag", "-a", "label", "-m", "tag")
    for revision in ("HEAD^{tree}", "refs/tags/label", "HEAD:hello.txt"):
        with pytest.raises(GitError):
            recover_branch(repo, "saved", _git_at(repo.path, "rev-parse", revision))
    assert not repo.repo.lookup_branch("saved")


def test_replace_refs_do_not_substitute_or_reclassify_objects(committed_repo):
    repo = committed_repo
    sha = repo.head_info()[0]
    old = str(repo.repo.head.peel().parents[0].id)
    blob = _git_at(repo.path, "rev-parse", "HEAD:hello.txt")
    for source in (old, blob):
        _git_at(repo.path, "update-ref", f"refs/replace/{source}", sha)
    with pytest.raises(GitError):
        recover_branch(repo, "blob", blob)
    recover_branch(repo, "saved", old)
    assert str(repo.repo.lookup_branch("saved").target) == old


@pytest.mark.parametrize("active", [True, False])
def test_unborn_head_in_every_worktree_is_protected(committed_repo, linked_worktree, active):
    repo = committed_repo
    sha = repo.head_info()[0]
    other = repo if active else linked_worktree
    other.repo.set_head("refs/heads/not-created")
    with pytest.raises(GitError):
        recover_branch(repo, "not-created", sha)
    assert other.repo.head_is_unborn


def test_symbolic_branch_and_dangling_symref_are_never_overwritten(committed_repo):
    repo = committed_repo
    sha = repo.head_info()[0]
    version = recover_branch(repo, "saved", sha)
    for destination in ("refs/heads/main", "refs/heads/absent"):
        _git_at(repo.path, "symbolic-ref", "refs/heads/saved", destination)
        with pytest.raises(GitError):
            recover_branch(repo, "saved", sha)
        with pytest.raises(GitError):
            undo_recovery(repo, "saved", sha, version)
        assert _git_at(repo.path, "symbolic-ref", "refs/heads/saved") == destination
    assert repo.head_info()[0] == sha and not repo.repo.lookup_branch("absent")


@pytest.mark.parametrize("undo", [False, True])
def test_competing_ref_write_wins_without_losing_its_tip(committed_repo, monkeypatch, undo):
    repo = committed_repo
    old = str(repo.repo.head.peel().parents[0].id)
    current = repo.head_info()[0]
    if undo:
        version = recover_branch(repo, "saved", old)
    prepare = reflog_recovery._prepared

    def race(manager, *args, **kwargs):
        _git_at(repo.path, "update-ref", "refs/heads/saved", current)
        return prepare(manager, *args, **kwargs)

    monkeypatch.setattr(reflog_recovery, "_prepared", race)
    with pytest.raises(GitError):
        if undo:
            undo_recovery(repo, "saved", old, version)
        else:
            recover_branch(repo, "saved", old)
    assert str(repo.repo.lookup_branch("saved").target) == current
    assert not Path(repo.repo.path, "HEAD.lock").exists()


def test_do_not_remove_another_writer_lock(committed_repo, linked_worktree):
    lock = Path(linked_worktree.repo.path, "HEAD.lock")
    lock.write_bytes(b"another writer")
    with pytest.raises(GitError):
        recover_branch(committed_repo, "saved", committed_repo.head_info()[0])
    assert lock.read_bytes() == b"another writer"
    assert not Path(committed_repo.repo.path, "HEAD.lock").exists()
    assert not committed_repo.repo.lookup_branch("saved")


def test_intervening_symref_with_same_sha_never_moves_its_target(committed_repo, monkeypatch):
    repo = committed_repo
    sha = repo.head_info()[0]
    version = recover_branch(repo, "saved", sha)
    prepare = reflog_recovery._prepared

    def race(manager, *args, **kwargs):
        _git_at(repo.path, "symbolic-ref", "refs/heads/saved", "refs/heads/main")
        return prepare(manager, *args, **kwargs)

    monkeypatch.setattr(reflog_recovery, "_prepared", race)
    with pytest.raises(GitError):
        undo_recovery(repo, "saved", sha, version)
    assert repo.head_info()[0] == sha
    assert _git_at(repo.path, "symbolic-ref", "refs/heads/saved") == "refs/heads/main"
    assert not list(Path(repo.repo.path).rglob("*.lock"))


def test_replaced_head_lock_stops_recovery_and_belongs_to_the_new_writer(
    committed_repo, monkeypatch,
):
    repo = committed_repo
    lock = Path(repo.repo.path, "HEAD.lock")
    inventory = reflog_recovery.list_worktrees

    def race(*args, **kwargs):
        entries = inventory(*args, **kwargs)
        lock.rename(lock.with_name("original.lock"))
        lock.write_bytes(b"other writer")
        return entries

    monkeypatch.setattr(reflog_recovery, "list_worktrees", race)
    with pytest.raises(GitError):
        recover_branch(repo, "saved", repo.head_info()[0])
    assert lock.read_bytes() == b"other writer"
    assert not repo.repo.lookup_branch("saved")


def test_bare_repository_never_mutated(tmp_path):
    root = tmp_path / "bare.git"
    _git_at(tmp_path, "init", "--bare", str(root))
    repo = RepositoryManager(str(root))
    try:
        with pytest.raises(GitError, match="non-bare"):
            recover_branch(repo, "saved", "f" * 40)
        assert not (root / "HEAD.lock").exists()
    finally:
        repo.close()


@pytest.mark.skipif(Path("X") != Path("x"), reason="Case-insensitive Windows paths")
def test_case_variant_cannot_attach_an_unborn_checkout(committed_repo, linked_worktree):
    linked_worktree.repo.set_head("refs/heads/Topic")
    with pytest.raises(GitError):
        recover_branch(committed_repo, "topic", committed_repo.head_info()[0])
    assert linked_worktree.repo.head_is_unborn


def test_abort_prepared_creation_reaps_git_and_leaves_no_ref_or_lock(
    committed_repo, monkeypatch,
):
    repo = committed_repo
    sha = repo.head_info()[0]
    children = []
    popen = reflog_recovery.subprocess.Popen

    def record(*args, **kwargs):
        process = popen(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(reflog_recovery.subprocess, "Popen", record)
    with pytest.raises(GitError, match="cancelled"):
        with reflog_recovery._prepared(repo, "refs/heads/saved", sha, undo=False):
            assert Path(repo.repo.path, "refs", "heads", "saved.lock").exists()
            raise GitError("cancelled")
    assert len(children) == 1 and children[0].poll() == 0
    assert not list(Path(repo.repo.path).rglob("*.lock"))
    assert not repo.repo.lookup_branch("saved")


def test_indirect_symbolic_checkout_cannot_be_attached(committed_repo, linked_worktree):
    _git_at(linked_worktree.path, "symbolic-ref", "refs/heads/alias", "refs/heads/absent")
    _git_at(linked_worktree.path, "symbolic-ref", "HEAD", "refs/heads/alias")
    with pytest.raises(GitError):
        recover_branch(committed_repo, "absent", committed_repo.head_info()[0])
    assert not committed_repo.repo.lookup_branch("absent")
