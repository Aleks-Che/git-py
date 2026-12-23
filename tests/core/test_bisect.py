"""Manual bisect on local Git checkouts, including interrupted and stale operations."""
import os
from dataclasses import replace
from pathlib import Path

import pytest
from src.core.bisect import (
    STATE_FILENAME,
    has_bisect,
    mark_bisect,
    prepare_bisect,
    read_bisect_state,
    reset_bisect,
    start_bisect,
)
from src.core.bisect_checkout import Checkout
from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.repository import RepositoryManager


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
@pytest.mark.parametrize("detached", [False, True])
def test_find_first_bad_resume_and_explicit_reset(interactive_history, detached):
    root, git = interactive_history
    commits = git("rev-list", "--reverse", "HEAD").splitlines()
    git("tag", "stable", commits[0])
    if detached:
        git("checkout", "-q", "--detach", commits[1])
    original = git("rev-parse", "HEAD")
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    manager = RepositoryManager(str(root))
    try:
        assert not has_bisect(manager)
        assert read_bisect_state(manager) is None
        plan = prepare_bisect(manager, "stable", "main")
        assert plan.original_sha == original
        assert plan.branch == ("" if detached else branch)
        assert plan.good_sha == commits[0] and plan.bad_sha == commits[-1]
        assert plan.good_subject == "initial" and plan.bad_subject == "modify two"
        state = start_bisect(manager, plan)
        assert has_bisect(manager)
        assert state.remaining == 2 and not state.answers
        answers = []
        subjects = []
        while not state.result_sha:
            assert state.current_sha == git("rev-parse", "HEAD")
            assert not state.candidates and len(answers) < 3
            assert git("rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
            manager.close()
            manager = RepositoryManager(str(root))
            assert read_bisect_state(manager) == state
            verdict = "bad" if commits.index(state.current_sha) >= 2 else "good"
            answers.append((state.current_sha, verdict))
            subjects.append(state.current_subject)
            state = mark_bisect(manager, state, verdict)
            assert state.answers == tuple(answers)
            assert state.answer_subjects == tuple(subjects)
        assert state.result_sha == commits[2]
        assert state.result_subject == "modify one"
        assert set(state.answer_subjects) == {"prerequisite", "modify one"}
        assert state.remaining == 0 and not state.candidates
        assert read_bisect_state(manager) == state
        assert (Path(manager.storage.path) / STATE_FILENAME).is_file()
        reset_bisect(manager, state)
        assert not (Path(manager.storage.path) / STATE_FILENAME).exists()
        assert read_bisect_state(manager) is None and not has_bisect(manager)
        assert git("rev-parse", "--abbrev-ref", "HEAD") == branch
        assert git("rev-parse", "HEAD") == original
        assert not git("status", "--porcelain")
    finally:
        manager.close()


def test_all_skipped_and_adjacent_boundaries(interactive_history):
    root, git = interactive_history
    commits = git("rev-list", "--reverse", "HEAD").splitlines()
    repo = RepositoryManager(str(root))
    try:
        state = start_bisect(repo, prepare_bisect(repo, "HEAD~3"))
        for _ in range(2):
            state = mark_bisect(repo, state, "skip")
        assert state.remaining == 0 and not state.result_sha
        assert set(state.candidates) == set(commits[1:])
        assert set(state.answer_subjects) == {"prerequisite", "modify one"}
        assert read_bisect_state(repo) == state
        reset_bisect(repo, state)
        state = start_bisect(repo, prepare_bisect(repo, commits[0], commits[1]))
        assert state.result_sha == commits[1] and state.current_sha == commits[-1]
        assert not state.answers and state.remaining == 0
        reset_bisect(repo, state)
    finally:
        repo.close()


@pytest.fixture
def history(interactive_history):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    try:
        yield repo, root, git
    finally:
        repo.close()


def test_invalid_boundaries_and_stale_preview(history):
    repo, root, git = history
    initial = git("rev-parse", "HEAD")
    git("branch", "old", "HEAD~3")
    git("tag", "old", "HEAD~2")
    for pair in (("HEAD", "HEAD"), ("HEAD", "HEAD~2"), ("--help", "HEAD"),
                 ("unknown", "HEAD"), ("old", "HEAD"), ("HEAD~2..HEAD", "HEAD")):
        with pytest.raises(GitError):
            prepare_bisect(repo, *pair)
    plan = prepare_bisect(repo, "refs/heads/old")
    git("branch", "-f", "old", "HEAD~2")
    with pytest.raises(GitError):
        start_bisect(repo, plan)
    plan = prepare_bisect(repo, "HEAD~3")
    git("checkout", "-q", "-b", "other")
    with pytest.raises(GitError):
        start_bisect(repo, plan)
    assert git("rev-parse", "HEAD") == initial
    assert git("rev-parse", "--abbrev-ref", "HEAD") == "other"
    assert not has_bisect(repo) and not (root / ".git" / STATE_FILENAME).exists()


@pytest.mark.parametrize("kind", ["unstaged", "staged", "untracked"])
def test_dirty_at_start_later_and_reset_preserved(history, kind):
    repo, root, git = history
    plan = prepare_bisect(repo, "HEAD~3")
    path = root / ("unrelated" if kind == "untracked" else "one")

    def dirty():
        path.write_bytes(b"keep this edit\n")
        if kind == "staged":
            git("add", "one")

    def clean():
        if kind == "untracked":
            path.unlink()
        else:
            git("restore", "--source=HEAD", "--staged", "--worktree", "--", "one")

    dirty()
    with pytest.raises(DirtyWorkTreeError):
        prepare_bisect(repo, "HEAD~3")
    with pytest.raises(DirtyWorkTreeError):
        start_bisect(repo, plan)
    assert not has_bisect(repo)
    assert path.read_bytes() == b"keep this edit\n"
    clean()
    state = start_bisect(repo, plan)
    log = git("bisect", "log")
    dirty()
    assert read_bisect_state(repo) == replace(state, dirty=True)
    with pytest.raises(DirtyWorkTreeError):
        mark_bisect(repo, state, "good")
    with pytest.raises(DirtyWorkTreeError):
        reset_bisect(repo, state)
    assert path.read_bytes() == b"keep this edit\n"
    assert git("bisect", "log") == log
    if kind == "staged":
        assert git("show", ":one") == "keep this edit"
    clean()
    reset_bisect(repo, state)


@pytest.mark.parametrize("change", ["checkout", "branch", "marker", "ref", "state", "answer"])
def test_external_changes_block_mark_and_reset(history, change):
    repo, root, git = history
    state = start_bisect(repo, prepare_bisect(repo, "HEAD~3"))
    admin = root / ".git"
    if change == "checkout":
        git("checkout", "-q", "-b", "other")
    elif change == "branch":
        git("update-ref", "refs/heads/main", state.current_sha)
    elif change == "marker":
        (admin / "BISECT_LOG").write_bytes(b"# replacement\n")
    elif change == "ref":
        git("update-ref", "refs/bisect/bad", state.current_sha)
    elif change == "answer":
        git("bisect", "good")
    else:
        (admin / STATE_FILENAME).write_bytes(b"{}")
    expected = git("rev-parse", "HEAD"), (admin / "BISECT_LOG").read_bytes()
    with pytest.raises(GitError, match="git bisect"):
        read_bisect_state(repo)
    with pytest.raises(GitError):
        mark_bisect(repo, state, "bad")
    with pytest.raises(GitError):
        reset_bisect(repo, state)
    assert expected == (git("rev-parse", "HEAD"), (admin / "BISECT_LOG").read_bytes())


def test_external_session_and_reused_identical_boundaries(history):
    repo, _, git = history
    plan = prepare_bisect(repo, "HEAD~3")
    git("bisect", "start", plan.bad_sha, plan.good_sha, "--")
    assert has_bisect(repo)
    with pytest.raises(GitError):
        read_bisect_state(repo)
    with pytest.raises(GitError):
        start_bisect(repo, plan)
    git("bisect", "reset")
    state = start_bisect(repo, plan)
    git("bisect", "reset")
    assert read_bisect_state(repo) is None
    git("bisect", "start", plan.bad_sha, plan.good_sha, "--")
    with pytest.raises(GitError):
        reset_bisect(repo, state)
    git("bisect", "reset")
    new = start_bisect(repo, plan)
    with pytest.raises(GitError):
        mark_bisect(repo, state, "skip")
    assert new.token != state.token
    reset_bisect(repo, new)


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_linked_checkout_has_private_state(interactive_history):
    root, git = interactive_history
    other = root.parent / "рабочая папка"
    git("worktree", "add", "-b", "поиск", str(other))
    main = RepositoryManager(str(root))
    linked = RepositoryManager(str(other))
    try:
        tip = git("rev-parse", "HEAD")
        state = start_bisect(linked, prepare_bisect(linked, "HEAD~3"))
        assert (Path(linked.storage.path) / STATE_FILENAME).is_file()
        assert not has_bisect(main) and read_bisect_state(main) is None
        assert state.plan.branch == "поиск"
        assert (root / "two").read_bytes() == b"modify two\n"
        assert (other / "two").read_bytes() == b"prerequisite\n"
        assert read_bisect_state(linked) == state
        reset_bisect(linked, state)
        assert linked.head_info() == (tip, "поиск")
    finally:
        main.close()
        linked.close()


def test_ignore_collision_in_an_intermediate_commit(history):
    repo, root, git = history
    (root / ".git" / "info" / "exclude").write_bytes(b"local\n")
    (root / "local").write_bytes(b"tracked")
    git("add", "-f", "local")
    git("commit", "-m", "temporary")
    git("rm", "local")
    git("commit", "-m", "removed")
    (root / "local").write_bytes(b"ignored local work")
    with pytest.raises(DirtyWorkTreeError):
        prepare_bisect(repo, "HEAD~2")
    assert (root / "local").read_bytes() == b"ignored local work"
    assert not has_bisect(repo)


def test_never_run_hooks_filters_or_a_run_verdict(history):
    repo, root, git = history
    hooks = root.parent / "configured-hooks"
    hooks.mkdir()
    for name in ("post-checkout", "post-index-change", "reference-transaction"):
        script = hooks / name
        script.write_bytes(b"#!/bin/sh\necho hook >> unexpected\n")
        script.chmod(0o755)
    git("config", "core.hooksPath", str(hooks))
    git("config", "filter.custom.smudge", "echo driver >> unexpected")
    git("config", "filter.custom.clean", "echo driver >> unexpected")
    git("config", "diff.custom.textconv", "echo textconv >> unexpected")
    git("config", "diff.custom.command", "echo command >> unexpected")
    git("config", "diff.external", "echo external >> unexpected")
    git("config", "core.fsmonitor", str(hooks / "post-index-change"))
    (root / ".git" / "info" / "attributes").write_bytes(b"* filter=custom diff=custom\n")
    state = start_bisect(repo, prepare_bisect(repo, "HEAD~3"))
    with pytest.raises(GitError):
        mark_bisect(repo, state, "run")
    assert not (root / "unexpected").exists()
    while not state.result_sha:
        state = mark_bisect(repo, state, "good")
    reset_bisect(repo, state)
    assert not os.path.lexists(root / "unexpected")


def test_refresh_validates_refs_and_status_without_rewalking_history(history, monkeypatch):
    repo, root, git = history
    state = start_bisect(repo, prepare_bisect(repo, "HEAD~3"))
    query = Checkout.query
    calls = []

    def record(self, *args, **kwargs):
        calls.append(args[0])
        return query(self, *args, **kwargs)

    monkeypatch.setattr(Checkout, "query", record)
    assert read_bisect_state(repo, state) == state
    assert "status" in calls and "for-each-ref" in calls
    (root / "untracked").write_bytes(b"keep")
    dirty = read_bisect_state(repo, state)
    assert dirty.dirty
    assert read_bisect_state(repo, dirty).dirty
    assert not set(calls).intersection({"log", "rev-list"})
    (root / "untracked").unlink()
    assert read_bisect_state(repo, dirty) == state
    assert "log" in calls
    git("update-ref", "refs/bisect/bad", state.current_sha)
    with pytest.raises(GitError):
        read_bisect_state(repo, state)


def test_cannot_restore_when_original_branch_is_occupied(history):
    repo, root, git = history
    state = start_bisect(repo, prepare_bisect(repo, "HEAD~3"))
    sibling = root.parent / "other checkout"
    git("worktree", "add", "--force", str(sibling), "main")
    with pytest.raises(GitError, match="another worktree"):
        reset_bisect(repo, state)
    assert git("rev-parse", "HEAD") == state.current_sha
    assert read_bisect_state(repo) == state


def test_invalid_receipt_before_start_is_never_overwritten(history):
    repo, root, _ = history
    plan = prepare_bisect(repo, "HEAD~3")
    path = root / ".git" / STATE_FILENAME
    path.write_bytes(b"other data")
    with pytest.raises(GitError, match="move"):
        start_bisect(repo, plan)
    assert not has_bisect(repo)
    assert path.read_bytes() == b"other data"


def test_skip_outside_the_final_boundaries_does_not_hide_a_result(history):
    repo, _, git = history
    commits = git("rev-list", "--reverse", "HEAD").splitlines()
    state = start_bisect(repo, prepare_bisect(repo, "HEAD~3"))
    skipped = state.current_sha
    state = mark_bisect(repo, state, "skip")
    if commits.index(skipped) > commits.index(state.current_sha):
        verdict, expected = "bad", state.current_sha
    else:
        verdict, expected = "good", commits[-1]
    state = mark_bisect(repo, state, verdict)
    assert state.result_sha == expected and not state.candidates
    with pytest.raises(GitError):
        mark_bisect(repo, state, "good")
    reset_bisect(repo, state)


def test_first_bad_can_be_on_a_merged_side_branch(history):
    repo, root, git = history
    good = git("rev-parse", "HEAD~3")
    git("checkout", "-q", "-b", "topic", "HEAD~2")
    regression = root / "regression"
    regression.write_bytes(b"bad")
    git("add", "regression")
    git("commit", "-m", "introduced on topic")
    bad = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("merge", "--no-ff", "-m", "merge topic", "topic")
    state = start_bisect(repo, prepare_bisect(repo, good))
    for _ in range(5):
        if state.result_sha:
            break
        state = mark_bisect(repo, state, "bad" if regression.exists() else "good")
    assert state.result_sha == bad
    reset_bisect(repo, state)
    assert regression.read_bytes() == b"bad"
