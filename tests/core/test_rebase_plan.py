"""Linear range selection, plan invariants and exact checkout restoration."""
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pygit2
import pytest
from src.core import rebase_snapshot
from src.core.exceptions import GitError
from src.core.rebase_plan import (
    MAX_REBASE_STEPS,
    RebasePlan,
    RebaseStep,
    check_rebase_plan,
    read_rebase_plan,
    restore_rebase_snapshot,
    validate_rebase_plan,
)
from src.core.repository import RepositoryManager


def _git(path, *args):
    return subprocess.check_output([
        "git", "-C", str(path), "-c", "user.name=Tester", "-c", "user.email=t@example.org",
        "-c", "commit.gpgSign=false", *args,
    ]).decode().strip()


def _append(repo, message, path="", data=b""):
    r = repo.repo
    tip = r.head.peel(pygit2.Commit)
    if path:
        (Path(repo.path) / path).write_bytes(data)
        repo.stage_file(path)
    return str(r.create_commit(
        "HEAD", tip.author, tip.committer, message, r.index.write_tree(), [tip.id],
    ))


def _state(repo):
    admin = Path(repo.storage.path)
    return (
        repo.head_info(), (admin / "HEAD").read_bytes(), (admin / "index").read_bytes(),
        (Path(repo.path) / "hello.txt").read_bytes(),
    )


def _example():
    return RebasePlan(
        "topic/имя", "c" * 40, "d" * 40,
        tuple(RebaseStep(letter * 40, f"{letter}\n") for letter in "abc"),
    )


@pytest.mark.parametrize("bad", [
    "invalid-action", "first-squash", "after-drops", "all-drop", "duplicate", "missing-tip",
    "mixed-width", "abbrev", "zero", "same-base", "empty", "wrong-branch", "nul", "bad-step",
    "blank-message", "same-message", "unexpected-message", "invalid-type",
])
def test_invalid_plan_rejected_without_git(bad):
    plan = _example()
    a, b, c = plan.steps
    variants = {
        "invalid-action": replace(plan, steps=(replace(a, action="exec echo no"), b, c)),
        "first-squash": replace(plan, steps=(replace(a, action="squash"), b, c)),
        "after-drops": replace(plan, steps=(
            replace(a, action="drop"), replace(b, action="fixup"), c,
        )),
        "all-drop": replace(plan, steps=tuple(replace(s, action="drop") for s in plan.steps)),
        "duplicate": replace(plan, steps=(a, a, c)),
        "missing-tip": replace(plan, steps=(a, b)),
        "mixed-width": replace(plan, base_sha="e" * 64),
        "abbrev": replace(plan, original_sha="a1b2c3d"),
        "zero": replace(plan, base_sha="0" * 40),
        "same-base": replace(plan, base_sha=a.sha),
        "empty": replace(plan, steps=()),
        "wrong-branch": replace(plan, branch="../target"),
        "nul": replace(plan, steps=(replace(a, message="message\0data"), b, c)),
        "bad-step": replace(plan, steps=(object(), b, c)),
        "blank-message": replace(plan, steps=(replace(a, action="reword", new_message="  "), b, c)),
        "same-message": replace(plan, steps=(replace(a, action="reword", new_message="a"), b, c)),
        "unexpected-message": replace(plan, steps=(replace(a, new_message="unexpected"), b, c)),
        "invalid-type": replace(plan, published="yes"),
    }
    with pytest.raises(GitError):
        validate_rebase_plan(variants[bad])


def test_plan_oldest_first_exact_messages_and_inclusive_first(committed_repo):
    repo = committed_repo
    first = str(repo.repo.head.target)
    root = str(repo.repo.head.peel().parent_ids[0])
    middle = _append(repo, "сообщение\n\nbody\n", "ещё один", b"second")
    tip = _append(repo, "empty tree change")
    before = _state(repo)
    plan = read_rebase_plan(repo)
    assert plan.branch == "main" and plan.original_sha == tip and plan.base_sha == root
    assert not plan.published
    assert [s.sha for s in plan.steps] == [first, middle, tip]
    assert plan.steps[1].message == "сообщение\n\nbody\n"
    assert plan.steps[-1].message == "empty tree change"
    assert read_rebase_plan(repo, middle, count=1) == read_rebase_plan(repo, count=2)
    a, b, c = plan.steps
    check_rebase_plan(repo, replace(plan, steps=(
        replace(c, action="reword", new_message="edited\n\nsecond line"),
        replace(a, action="drop"), replace(b, action="fixup"),
    )))
    assert _state(repo) == before
    for rejected in (root, first[:8], "HEAD~1", "f" * 40, "1" * 64):
        with pytest.raises(GitError):
            read_rebase_plan(repo, rejected)
    for count in (0, -1, True, MAX_REBASE_STEPS + 1):
        with pytest.raises(GitError):
            read_rebase_plan(repo, count=count)


def test_count_stops_at_merge_and_explicit_range_must_not_cross_it(committed_repo):
    repo = committed_repo
    r = repo.repo
    old = r.head.peel()
    side = r.create_commit(None, old.author, old.committer, "side", old.tree_id, old.parent_ids)
    merge = r.create_commit(
        "HEAD", old.author, old.committer, "merge", old.tree_id, [old.id, side],
    )
    with pytest.raises(GitError, match="merge"):
        read_rebase_plan(repo)
    tip = _append(repo, "after merge")
    plan = read_rebase_plan(repo, count=10)
    assert plan.steps == (RebaseStep(tip, "after merge"),) and plan.base_sha == str(merge)
    for first in (merge, side, old.id):
        with pytest.raises(GitError):
            read_rebase_plan(repo, str(first))


def test_root_unborn_bare_and_detached_cannot_start(tmp_git_repo, make_commit, tmp_path):
    repo = RepositoryManager(str(tmp_git_repo))
    with pytest.raises(GitError, match="unborn"):
        read_rebase_plan(repo)
    root = make_commit("root", {"one": "one"})
    with pytest.raises(GitError, match="root"):
        read_rebase_plan(repo)
    repo.repo.set_head(root)
    with pytest.raises(GitError, match="detached"):
        read_rebase_plan(repo)
    bare = tmp_path / "empty.git"
    pygit2.init_repository(str(bare), bare=True).free()
    with pytest.raises(GitError, match="bare"):
        read_rebase_plan(RepositoryManager(str(bare)))


def test_live_check_preserves_reorder_but_rejects_modified_metadata_and_publication(
    committed_repo,
):
    repo = committed_repo
    previous = repo.repo.head.target
    _append(repo, "new")
    plan = read_rebase_plan(repo)
    reordered = replace(plan, steps=plan.steps[::-1])
    check_rebase_plan(repo, reordered)
    a, b = plan.steps
    for changed in (
        replace(plan, base_sha="1" * 40),
        replace(plan, steps=(replace(a, message="forged"), b)),
        replace(plan, steps=(replace(a, sha="2" * 40), b)),
    ):
        with pytest.raises(GitError, match="range|messages"):
            check_rebase_plan(repo, changed)
    repo.repo.create_reference("refs/remotes/origin/already-there", previous)
    with pytest.raises(GitError, match="Publication"):
        check_rebase_plan(repo, plan)
    assert read_rebase_plan(repo).published and not read_rebase_plan(repo, count=1).published


@pytest.mark.parametrize("change", [
    "staged", "unstaged", "untracked", "skip", "assume", "conflict", "MERGE_HEAD",
    "CHERRY_PICK_HEAD", "REVERT_HEAD", "MERGE_AUTOSTASH", "rebase-merge", "sequencer",
    "index.lock", "HEAD.lock", "branch", "tip",
])
def test_external_changes_block_plan_execution_and_snapshot_without_touching_files(
    committed_repo, change,
):
    repo = committed_repo
    r = repo.repo
    path = Path(repo.path) / "hello.txt"
    plan = read_rebase_plan(repo)
    if change in ("staged", "unstaged"):
        path.write_bytes(b"edited")
        if change == "staged":
            _git(repo.path, "add", path.name)
    elif change == "untracked":
        (path.parent / "new").write_bytes(b"untracked")
    elif change in ("skip", "assume"):
        flag = "--skip-worktree" if change == "skip" else "--assume-unchanged"
        _git(repo.path, "update-index", flag, path.name)
        path.write_bytes(b"hidden edits")
    elif change == "conflict":
        item = r.index[path.name]
        r.index.add_conflict(item, item, item)
        r.index.write()
    elif change == "branch":
        r.create_branch("same-sha", r.head.peel())
        r.set_head("refs/heads/same-sha")
    elif change == "tip":
        _append(repo, "external change")
    elif change in ("rebase-merge", "sequencer"):
        (Path(r.path) / change).mkdir()
    else:
        (Path(r.path) / change).write_bytes(plan.original_sha.encode() + b"\n")
    before = _state(repo)
    with pytest.raises(GitError):
        check_rebase_plan(repo, plan)
    with pytest.raises(GitError):
        restore_rebase_snapshot(repo, plan.branch, plan.original_sha, plan.base_sha)
    assert _state(repo) == before


def test_ignored_collision_at_intermediate_step_blocked_other_files_survive(committed_repo):
    repo = committed_repo
    root = Path(repo.path)
    (Path(repo.repo.path) / "info" / "exclude").write_bytes(b"cache/\n")
    cache = root / "cache"
    cache.mkdir()
    middle = _append(repo, "add", "cache/file", b"tracked")
    file = cache / "file"
    file.unlink()
    repo.repo.index.remove("cache/file")
    repo.repo.index.write()
    tip = _append(repo, "remove")
    extra = cache / "unrelated"
    extra.write_bytes(b"local only")
    plan = read_rebase_plan(repo)
    restore_rebase_snapshot(repo, plan.branch, tip, middle)
    assert file.read_bytes() == b"tracked" and extra.read_bytes() == b"local only"
    restore_rebase_snapshot(repo, plan.branch, middle, tip)
    assert not file.exists() and extra.read_bytes() == b"local only"
    file.write_bytes(b"ignored local data")
    before = _state(repo)
    with pytest.raises(GitError, match="ignored"):
        check_rebase_plan(repo, plan)
    with pytest.raises(GitError, match="ignored"):
        restore_rebase_snapshot(repo, plan.branch, tip, middle)
    assert file.read_bytes() == b"ignored local data" and _state(repo) == before


def test_exact_roundtrip_on_linked_worktree_keeps_main_checkout(committed_repo, linked_worktree):
    repo = linked_worktree
    path = Path(repo.path) / "hello.txt"
    main = _state(committed_repo)
    plan = read_rebase_plan(repo)
    result = _append(repo, "manual conflict resolution", path.name, b"merged\n")
    (Path(repo.repo.path) / "REBASE_HEAD").write_bytes(plan.original_sha.encode() + b"\n")
    restore_rebase_snapshot(repo, plan.branch, result, plan.original_sha)
    assert repo.head_info() == (plan.original_sha, plan.branch)
    assert _git(repo.path, "status", "--porcelain") == ""
    restore_rebase_snapshot(repo, plan.branch, plan.original_sha, result)
    assert repo.head_info() == (result, plan.branch)
    assert path.read_bytes() == b"merged\n" and _state(committed_repo) == main
    assert _git(repo.path, "status", "--porcelain") == ""


def test_sha256_roundtrip_and_published_branch(repo256):
    file = repo256 / "doc"
    file.write_bytes(b"first")
    _git(repo256, "add", file.name)
    _git(repo256, "commit", "-m", "root")
    file.write_bytes(b"other")
    _git(repo256, "commit", "-am", "second")
    _git(repo256, "update-ref", "refs/remotes/origin/main", "HEAD")
    manager = RepositoryManager(str(repo256))
    plan = read_rebase_plan(manager)
    assert len(plan.original_sha) == 64 and plan.published and plan.steps[0].message == "second\n"
    check_rebase_plan(manager, plan)
    restore_rebase_snapshot(manager, plan.branch, plan.original_sha, plan.base_sha)
    assert file.read_bytes() == b"first" and manager.head_info() == (plan.base_sha, "main")
    restore_rebase_snapshot(manager, plan.branch, plan.base_sha, plan.original_sha)
    assert file.read_bytes() == b"other" and manager.head_info() == (plan.original_sha, "main")
    assert not _git(repo256, "status", "--porcelain")


@pytest.mark.parametrize("change", ["operation", "untracked"])
def test_checkout_rollback_if_context_changes_before_publication(
    committed_repo, monkeypatch, change,
):
    repo = committed_repo
    plan = read_rebase_plan(repo)
    before = _state(repo)
    checkout = rebase_snapshot._checkout

    def raced(*args):
        checkout(*args)
        if args[-1] == plan.base_sha:
            if change == "operation":
                (Path(repo.repo.path) / "CHERRY_PICK_HEAD").write_bytes(b"concurrent")
            else:
                (Path(repo.path) / "concurrent").write_bytes(b"untracked")

    monkeypatch.setattr(rebase_snapshot, "_checkout", raced)
    with pytest.raises(GitError, match="operation|Untracked"):
        restore_rebase_snapshot(repo, plan.branch, plan.original_sha, plan.base_sha)
    assert _state(repo) == before
    if change == "untracked":
        assert (Path(repo.path) / "concurrent").read_bytes() == b"untracked"
    assert not list(Path(repo.repo.path).rglob("*.lock"))


def test_ref_commit_failure_restores_index_and_working_bytes(committed_repo, monkeypatch):
    repo = committed_repo
    plan = read_rebase_plan(repo)
    before = _state(repo)
    prepare = rebase_snapshot._prepared

    @contextmanager
    def fail_commit(*args):
        with prepare(*args):
            yield
            raise GitError("cannot commit transaction")

    monkeypatch.setattr(rebase_snapshot, "_prepared", fail_commit)
    with pytest.raises(GitError, match="transaction"):
        restore_rebase_snapshot(repo, plan.branch, plan.original_sha, plan.base_sha)
    assert _state(repo) == before
    assert not list(Path(repo.repo.path).rglob("*.lock"))


def test_lost_acknowledgement_after_real_commit_keeps_restored_files(committed_repo, monkeypatch):
    repo = committed_repo
    plan = read_rebase_plan(repo)
    prepare = rebase_snapshot._prepared

    @contextmanager
    def committed(*args):
        with prepare(*args):
            yield
        raise GitError("lost reply")

    monkeypatch.setattr(rebase_snapshot, "_prepared", committed)
    restore_rebase_snapshot(repo, plan.branch, plan.original_sha, plan.base_sha)
    assert repo.head_info() == (plan.base_sha, plan.branch)
    assert not _git(repo.path, "status", "--porcelain")


def test_same_sha_branch_switch_before_transaction_does_not_move_either_branch(
    committed_repo, monkeypatch,
):
    repo = committed_repo
    r = repo.repo
    r.create_branch("same-sha", r.head.peel())
    plan = read_rebase_plan(repo)
    before = _state(repo)[2:]
    prepare = rebase_snapshot._prepared

    @contextmanager
    def switched(*args):
        r.set_head("refs/heads/same-sha")
        with prepare(*args):
            yield

    monkeypatch.setattr(rebase_snapshot, "_prepared", switched)
    with pytest.raises(GitError, match="changed"):
        restore_rebase_snapshot(repo, plan.branch, plan.original_sha, plan.base_sha)
    assert _state(repo)[2:] == before
    assert repo.head_info() == (plan.original_sha, "same-sha")
    assert str(r.lookup_reference("refs/heads/main").target) == plan.original_sha


def test_exact_snapshot_requires_a_complete_available_commit(committed_repo):
    repo = committed_repo
    plan = read_rebase_plan(repo)
    before = _state(repo)
    blob = str(repo.repo.index["hello.txt"].id)
    for target in ("HEAD~1", plan.base_sha[:10], blob, "f" * 40, "0" * 40, "1" * 64):
        with pytest.raises(GitError):
            restore_rebase_snapshot(repo, plan.branch, plan.original_sha, target)
    assert _state(repo) == before


def test_filters_drivers_and_inherited_git_environment_are_never_executed(
    committed_repo, monkeypatch, tmp_path,
):
    repo = committed_repo
    _git(repo.path, "config", "rebase.autoStash", "true")
    _git(repo.path, "config", "filter.probe.clean", "false")
    _git(repo.path, "config", "filter.probe.smudge", "false")
    _git(repo.path, "config", "filter.probe.required", "true")
    (Path(repo.repo.path) / "info" / "attributes").write_bytes(b"hello.txt filter=probe\n")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-the-repo"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "foreign-index"))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "false")
    plan = read_rebase_plan(repo)
    restore_rebase_snapshot(repo, plan.branch, plan.original_sha, plan.base_sha)
    assert not (tmp_path / "foreign-index").exists()
    repo.repo.config["merge.probe.driver"] = "false"
    with pytest.raises(GitError, match="driver"):
        restore_rebase_snapshot(repo, plan.branch, plan.base_sha, plan.original_sha)
