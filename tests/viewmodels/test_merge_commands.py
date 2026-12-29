"""Tests for :class:`MergeCommand`, :class:`RebaseCommand`,
:class:`CherryPickCommand`, and :class:`RevertCommand`.

Each command is round-tripped through ``undo`` to lock in the
expected behaviour: a successful undo must restore the repository to
the state it was in *before* :meth:`execute` was called.

Conflict-path semantics (R1.6 / R1.7 — see
``docs/archive/updates/update1/VERIFICATION.md`` §5.3):

* A :class:`MergeCommand` / :class:`PullCommand` that raises
  :class:`MergeConflictError` is **kept** on the undo stack by
  :class:`CommandProcessor`. The next ``undo()`` aborts the
  partial merge (via ``git merge --abort`` / ``abort_merge``),
  leaving the repository in its pre-merge state. This is what
  the conflict-resolution UI uses to cancel a merge the user
  decided not to finish.
* Non-undoable commands (:class:`PushCommand`,
  :class:`FetchCommand`) are still routed through the processor
  for the action-history panel, but carry ``is_noop = True`` and
  are NOT pushed onto the undo stack — so ``undo()`` is a no-op
  for them.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from src.core.exceptions import GitError, MergeConflictError, RebaseConflictError
from src.core.operations import checkout_branch, checkout_commit, create_branch
from src.core.repository import RepositoryManager
from src.viewmodels.commands import (
    CherryPickCommand,
    CommandProcessor,
    DropCommitCommand,
    EditCommitMessageCommand,
    MergeCommand,
    RebaseCommand,
    RevertCommand,
)


def _ensure_app() -> None:
    QApplication.instance() or QApplication([])


def _two_branches(
    committed_repo: RepositoryManager,
) -> tuple[str, str, str]:
    """Build a divergent history: main and feature each add a different file.

    Returns ``(main_tip_sha, feat_tip_sha, pre_merge_main_sha)``. The
    repo is left on ``main`` at ``pre_merge_main_sha`` (the commit
    that "add m" landed on top of — the merge will create a new commit
    on top of *this* one).
    """
    from src.core.operations import commit_changes

    pre_merge_main_sha = committed_repo.head_commit.sha
    create_branch(committed_repo, "feature")
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "f.txt").write_text("f\n")
    feat_sha = commit_changes(committed_repo, "add f").sha
    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "m.txt").write_text("m\n")
    main_tip_sha = commit_changes(committed_repo, "add m").sha
    return main_tip_sha, feat_sha, pre_merge_main_sha


def _conflict_branches(committed_repo: RepositoryManager) -> None:
    """Build a 2-way conflict on ``hello.txt`` (left on ``main``)."""
    create_branch(committed_repo, "feature")
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "hello.txt").write_text("feature side\n")
    from src.core.operations import commit_changes

    commit_changes(committed_repo, "feature hello")
    checkout_branch(committed_repo, "main")
    (Path(committed_repo.path) / "hello.txt").write_text("main side\n")
    commit_changes(committed_repo, "main hello")


# ----- MergeCommand -------------------------------------------------------


def test_merge_command_fast_forward_moves_head(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    create_branch(committed_repo, "feature")
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "f.txt").write_text("f\n")
    from src.core.operations import commit_changes

    feat_sha = commit_changes(committed_repo, "add f").sha
    checkout_branch(committed_repo, "main")
    main_sha = committed_repo.head_commit.sha

    cmd = MergeCommand(committed_repo, "feature")
    cmd.execute()
    assert committed_repo.head_commit.sha == feat_sha
    assert cmd.name == "merge feature"

    cmd.undo()
    assert committed_repo.head_commit.sha == main_sha


def test_merge_command_no_ff_creates_merge_commit_on_fast_forward(
    committed_repo: RepositoryManager,
) -> None:
    """``no_ff=True`` keeps the merge visible in the graph.

    The user reported: when a fast-forward merge happens (source
    is a descendant of HEAD), the user sees "no merge commit" in
    the graph. The fix is the ``no_ff`` flag on
    :class:`MergeCommand` (matches ``git merge --no-ff``). The
    test pins the flag at the command layer so the user-facing
    behaviour is locked in.
    """
    _ensure_app()
    main_sha = committed_repo.head_commit.sha
    create_branch(committed_repo, "feature", target_sha=main_sha)
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "f.txt").write_text("f\n")
    from src.core.operations import commit_changes

    feat_sha = commit_changes(committed_repo, "add f").sha
    checkout_branch(committed_repo, "main")

    cmd = MergeCommand(committed_repo, "feature", no_ff=True)
    cmd.execute()
    # A *new* commit was created on top of main.  The branch ref
    # is no longer at the fast-forward tip — the user can see the
    # merge in the graph.
    new_head_sha = committed_repo.head_commit.sha
    assert new_head_sha != feat_sha
    assert new_head_sha != main_sha
    assert set(committed_repo.head_commit.parents) == {main_sha, feat_sha}

    cmd.undo()
    # Undo restores main to its pre-merge position.
    assert committed_repo.head_commit.sha == main_sha


def test_merge_command_three_way_creates_merge_commit(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    main_tip, feat_sha, _ = _two_branches(committed_repo)

    cmd = MergeCommand(committed_repo, "feature")
    cmd.execute()
    new_sha = committed_repo.head_commit.sha
    assert new_sha not in {main_tip, feat_sha}
    # Merge commit has two parents: main's tip and feature's tip.
    assert committed_repo.head_commit.parents == [main_tip, feat_sha]

    cmd.undo()
    assert committed_repo.head_commit.sha == main_tip


def test_merge_command_three_way_with_target_suffix_in_name(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    _two_branches(committed_repo)
    cmd = MergeCommand(committed_repo, "feature", target="main")
    assert cmd.name == "merge feature into main"


def test_merge_command_conflict_stays_in_undo_stack(
    committed_repo: RepositoryManager,
) -> None:
    """A conflicting merge stays on the undo stack; ``undo()`` aborts it.

    New contract (R1.6 / R1.7 — processor keeps the command in the
    undo stack on conflict, undo = abort). The previous contract
    expected the command to be discarded; this test pins the
    updated behaviour so the merge-completion flow can keep using
    ``undo()`` to abort a partial merge.
    """
    _ensure_app()
    _conflict_branches(committed_repo)
    proc = CommandProcessor()
    cmd = MergeCommand(committed_repo, "feature")
    with pytest.raises(MergeConflictError):
        proc.execute(cmd)
    # New contract: the failed command stays in the undo stack so
    # the user can abort via ``undo()``.
    assert proc.can_undo
    # ``proc.undo()`` aborts the in-progress merge via
    # ``cmd.undo()`` and moves the command to the redo stack.
    proc.undo()
    # The undo consumed the entry from the undo stack — but it
    # landed on the redo stack, so ``can_redo`` is now True.
    assert not proc.can_undo
    assert proc.can_redo


def test_merge_command_captures_target_state_for_undo(
    committed_repo: RepositoryManager,
) -> None:
    """Undo restores the target ref to its pre-merge tip; HEAD on target.

    R1.1 variant (a) contract (VERIFICATION.md §3): ``merge_branch``
    checks out the target branch (``y``) when the user is on a
    different branch (``z``), performs the merge there, and leaves
    ``HEAD`` on ``y``.  ``refs/heads/y`` advances to the merge
    commit; ``refs/heads/z`` is unchanged.  Undo rewinds
    ``refs/heads/y`` to its pre-merge tip via the captured SHA, and
    restores HEAD back to ``z`` (the branch the user was on before
    the command ran).
    """
    _ensure_app()
    base = committed_repo.head_commit.sha
    create_branch(committed_repo, "x", target_sha=base)
    checkout_branch(committed_repo, "x")
    (Path(committed_repo.path) / "x.txt").write_text("x\n")
    from src.core.operations import commit_changes

    x_tip = commit_changes(committed_repo, "x").sha
    checkout_branch(committed_repo, "main")
    create_branch(committed_repo, "y", target_sha=base)
    checkout_branch(committed_repo, "y")
    (Path(committed_repo.path) / "y.txt").write_text("y\n")
    y_before = commit_changes(committed_repo, "y").sha
    checkout_branch(committed_repo, "main")
    create_branch(committed_repo, "z", target_sha=base)
    checkout_branch(committed_repo, "z")
    z_before = committed_repo.head_commit.sha

    cmd = MergeCommand(committed_repo, "x", target="y")
    cmd.execute()
    # R1.1 variant (a): HEAD moved to ``y`` (the explicit target),
    # the worktree now matches the merged tree (x.txt + y.txt).
    assert committed_repo.repo.head.shorthand == "y"
    assert (Path(committed_repo.path) / "x.txt").exists()
    assert (Path(committed_repo.path) / "y.txt").exists()
    # The ``y`` ref advanced to the merge commit.
    post_y = committed_repo.repo.lookup_reference("refs/heads/y")
    assert str(post_y.target) != y_before
    merge_commit = committed_repo.repo[post_y.target]
    assert [str(p) for p in merge_commit.parent_ids] == [y_before, x_tip]
    # ``refs/heads/z`` was never involved.
    assert (
        str(committed_repo.repo.lookup_reference("refs/heads/z").target) == z_before
    )

    cmd.undo()
    # Undo restores ``refs/heads/y`` to ``y_before`` AND puts HEAD
    # back on ``z`` (the branch the user was on before the command
    # ran).
    assert (
        str(committed_repo.repo.lookup_reference("refs/heads/y").target) == y_before
    )
    assert committed_repo.repo.head.shorthand == "z"
    assert str(committed_repo.repo.head.target) == z_before


def test_merge_command_no_ff_captures_merge_oid_for_undo(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    base = committed_repo.head_commit.sha
    create_branch(committed_repo, "feature", target_sha=base)
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "f.txt").write_text("f\n")
    from src.core.operations import commit_changes

    feature_tip = commit_changes(committed_repo, "feature").sha
    checkout_branch(committed_repo, "main")
    cmd = MergeCommand(committed_repo, "feature", no_ff=True)
    cmd.execute()
    merge_oid = committed_repo.head_commit.sha
    assert cmd._merge_oid == merge_oid
    assert committed_repo.head_commit.parents == [base, feature_tip]
    cmd.undo()
    assert committed_repo.head_commit.sha == base

def test_merge_command_up_to_date_undo_is_noop(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    main_sha = committed_repo.head_commit.sha
    cmd = MergeCommand(committed_repo, "main")
    cmd.execute()
    assert committed_repo.head_commit.sha == main_sha
    # Undo: nothing moved.
    cmd.undo()
    assert committed_repo.head_commit.sha == main_sha


def test_merge_command_via_processor_round_trip(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    main_tip, _, _ = _two_branches(committed_repo)
    proc = CommandProcessor()
    proc.execute(MergeCommand(committed_repo, "feature"))
    assert committed_repo.head_commit.parents[0] == main_tip
    proc.undo()
    assert committed_repo.head_commit.sha == main_tip


# ----- RebaseCommand ------------------------------------------------------


def test_rebase_command_successful_undo_rewinds(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    main_tip, _, _ = _two_branches(committed_repo)
    # Switch to feature so a rebase onto main is a real operation.
    checkout_branch(committed_repo, "feature")
    pre_rebase = committed_repo.head_commit.sha

    cmd = RebaseCommand(committed_repo, "main")
    cmd.execute()
    assert committed_repo.head_commit.sha != pre_rebase  # rebase moved HEAD
    assert committed_repo.head_commit.parents[0] == main_tip  # parent is main's tip

    cmd.undo()
    assert committed_repo.head_commit.sha == pre_rebase


def test_rebase_command_conflict_is_not_pushed(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    _conflict_branches(committed_repo)
    # We're on main; check out feature so a rebase from feature
    # onto main has a clear pre-state.
    checkout_branch(committed_repo, "feature")
    proc = CommandProcessor()
    cmd = RebaseCommand(committed_repo, "main")
    with pytest.raises(RebaseConflictError):
        proc.execute(cmd)
    assert not proc.can_undo


def test_rebase_command_undo_after_conflict_aborts(
    committed_repo: RepositoryManager,
) -> None:
    """If the rebase left us mid-flight (e.g. command was already pushed
    in some custom flow), undo aborts via ``git rebase --abort``."""
    _ensure_app()
    _conflict_branches(committed_repo)
    checkout_branch(committed_repo, "feature")
    cmd = RebaseCommand(committed_repo, "main")
    with pytest.raises(RebaseConflictError):
        cmd.execute()
    # The command is mid-rebase now. We can't push it on the stack
    # because ``processor.execute`` re-raised, but we can still call
    # ``undo`` directly — it should detect the in-progress rebase and
    # abort it.
    cmd.undo()


# ----- CherryPickCommand / RevertCommand ----------------------------------


def test_cherry_pick_command_stages_change(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    """Cherry-pick the diff of ``feat`` onto the current HEAD (``base``).

    After the command, HEAD stays on ``base`` and ``b.txt`` is staged
    in the index. Undo (``reset --mixed``) clears that index entry.
    """
    _ensure_app()
    from src.core.operations import reset

    mgr = RepositoryManager(str(tmp_git_repo))
    base_oid = make_commit("base", files={"a.txt": "A\n"})
    feat_oid = make_commit("adds-b", files={"b.txt": "B\n"}, parents=[base_oid])
    # Move HEAD back to ``base`` so the cherry-pick actually has work to do.
    reset(mgr, str(base_oid), mode="hard")
    assert mgr.head_commit.sha == str(base_oid)

    cmd = CherryPickCommand(mgr, str(feat_oid))
    cmd.execute()
    # HEAD did not move; the file is staged in the index.
    assert mgr.head_commit.sha == str(base_oid)
    assert "b.txt" in mgr.repo.index

    cmd.undo()
    # Undo: reset --mixed clears the index entry for b.txt but leaves
    # the worktree file in place.
    assert "b.txt" not in mgr.repo.index


def test_cherry_pick_command_conflict_is_not_pushed(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    _conflict_branches(committed_repo)
    feature_sha = next(
        b.target_sha for b in committed_repo.branches if b.name == "feature"
    )
    proc = CommandProcessor()
    cmd = CherryPickCommand(committed_repo, feature_sha)
    with pytest.raises(MergeConflictError):
        proc.execute(cmd)
    assert not proc.can_undo


def test_revert_command_stages_inverse(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    target_sha = committed_repo.head_commit.sha
    cmd = RevertCommand(committed_repo, target_sha)
    cmd.execute()
    # HEAD did not move; the file is re-staged to its pre-target value.
    assert committed_repo.head_commit.sha == target_sha
    # The committed_repo fixture's last commit is "greet the world"
    # which changed hello.txt to "hello, world\n". Reverting it
    # restores the worktree to "hello\n" (the pre-HEAD content).
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "hello\n"
    assert cmd.name == f"revert {target_sha[:7]}"


def test_revert_command_undo_clears_index(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    target_sha = committed_repo.head_commit.sha
    cmd = RevertCommand(committed_repo, target_sha)
    cmd.execute()
    # Pre-undo: worktree shows the reverted (pre-target) content.
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "hello\n"
    cmd.undo()
    # After undo (``reset --mixed``): HEAD is back to the pre-revert
    # state and the index entry is restored. The worktree keeps the
    # modified content the user already saw, which is the standard
    # ``git reset --mixed`` behaviour.
    assert committed_repo.head_commit.sha == target_sha
    # Re-reading the worktree file confirms it was left as-is.
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "hello\n"


def test_cherry_pick_command_via_processor(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    _ensure_app()
    from src.core.operations import reset

    mgr = RepositoryManager(str(tmp_git_repo))
    base_oid = make_commit("base", files={"a.txt": "A\n"})
    feat_oid = make_commit("adds-b", files={"b.txt": "B\n"}, parents=[base_oid])
    # Move HEAD back to ``base`` so the cherry-pick has work to do.
    reset(mgr, str(base_oid), mode="hard")

    proc = CommandProcessor()
    proc.execute(CherryPickCommand(mgr, str(feat_oid)))
    assert "b.txt" in mgr.repo.index
    proc.undo()
    assert "b.txt" not in mgr.repo.index


# ----- R1.3: undo must restore the detached-HEAD state --------------------


def test_cherry_pick_undo_preserves_detached_head(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    """R1.3 / C3: cherry-pick and revert are the only operations that
    *can* run while HEAD is detached (``git cherry-pick`` / ``git revert``
    do not require a branch).  Undoing them must restore HEAD to the
    pre-command SHA *and* leave HEAD detached — not silently re-attach
    to a branch that happens to point at that SHA.

    ``reset(OID, mixed)`` already preserves the detached/symbolic state
    of HEAD in pygit2; this test pins the contract.
    """
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    base_oid = make_commit("base", files={"a.txt": "A\n"})
    feat_oid = make_commit("adds-b", files={"b.txt": "B\n"}, parents=[base_oid])

    # Detach HEAD on ``base`` (do *not* check out a branch).
    checkout_commit(mgr, str(base_oid))
    assert mgr.repo.head_is_detached
    detached_sha_before = str(mgr.repo.head.target)

    # Cherry-pick onto the detached HEAD.
    cmd = CherryPickCommand(mgr, str(feat_oid))
    cmd.execute()
    assert mgr.repo.head_is_detached
    # The cherry-pick stages the change but does not move HEAD.
    assert str(mgr.repo.head.target) == detached_sha_before
    assert "b.txt" in mgr.repo.index

    cmd.undo()
    # Undo must restore HEAD to the original detached SHA AND keep it
    # detached (not silently move HEAD onto ``main``).
    assert mgr.repo.head_is_detached
    assert str(mgr.repo.head.target) == detached_sha_before
    assert "b.txt" not in mgr.repo.index


def test_revert_undo_preserves_detached_head(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    """Mirror of the cherry-pick test, for :class:`RevertCommand`."""
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    base_oid = make_commit("base", files={"a.txt": "A\n"})
    feat_oid = make_commit("change-a", files={"a.txt": "A2\n"}, parents=[base_oid])

    # Detach HEAD on the second commit so revert has work to do.
    checkout_commit(mgr, str(feat_oid))
    assert mgr.repo.head_is_detached
    detached_sha_before = str(mgr.repo.head.target)

    cmd = RevertCommand(mgr, str(feat_oid))
    cmd.execute()
    assert mgr.repo.head_is_detached
    assert str(mgr.repo.head.target) == detached_sha_before

    cmd.undo()
    assert mgr.repo.head_is_detached
    assert str(mgr.repo.head.target) == detached_sha_before


# ----- CommandProcessor wiring --------------------------------------------


def test_processor_pushes_merge_then_three_way_undo(
    committed_repo: RepositoryManager, monkeypatch,
) -> None:
    """A real-world sequence: merge, then undo. The undo stack
    unwinds in reverse."""
    _ensure_app()
    main_tip, _, _ = _two_branches(committed_repo)
    proc = CommandProcessor()
    proc.execute(MergeCommand(committed_repo, "feature"))
    new_head = committed_repo.head_commit.sha
    assert new_head != main_tip
    proc.undo()
    assert committed_repo.head_commit.sha == main_tip
    # A later redo must preserve the exact merge, including its timestamp.
    import pygit2
    from src.core import operations

    original = committed_repo.repo[new_head].committer
    later = pygit2.Signature(original.name, original.email, original.time + 60, original.offset)
    monkeypatch.setattr(operations, "_now_signature", lambda: later)
    assert proc.redo()
    assert committed_repo.head_commit.sha == new_head


def test_unknown_source_raises_and_does_not_push(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    proc = CommandProcessor()
    cmd = MergeCommand(committed_repo, "no-such-branch")
    with pytest.raises(GitError):
        proc.execute(cmd)
    assert not proc.can_undo


# ----- update2 stage C: CherryPick(auto) / DropCommit / EditMessage --------


def test_cherry_pick_command_auto_commit_moves_head_and_undoes(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    """With ``auto_commit=True`` the pick is committed immediately."""
    _ensure_app()
    from src.core.operations import reset

    mgr = RepositoryManager(str(tmp_git_repo))
    base_oid = make_commit("base", files={"a.txt": "A\n"})
    feat_oid = make_commit("adds-b", files={"b.txt": "B\n"}, parents=[base_oid])
    reset(mgr, str(base_oid), mode="hard")

    proc = CommandProcessor()
    cmd = CherryPickCommand(mgr, str(feat_oid), auto_commit=True)
    proc.execute(cmd)
    assert mgr.head_commit.sha != str(base_oid)
    assert mgr.head_commit.message.strip() == "adds-b"
    assert mgr.head_commit.parents == [str(base_oid)]
    assert proc.can_undo

    proc.undo()
    assert mgr.head_commit.sha == str(base_oid)


def test_drop_commit_command_removes_commit_and_undoes(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])

    proc = CommandProcessor()
    cmd = DropCommitCommand(mgr, str(c2))
    proc.execute(cmd)
    history = [c.sha for c in mgr.get_all_history()]
    assert str(c2) not in history
    assert mgr.head_commit.sha != str(c3)
    assert proc.can_undo
    assert proc.undo_stack_snapshot()[-1]["name"] == f"drop commit {str(c2)[:7]}"

    proc.undo()
    history_after = [c.sha for c in mgr.get_all_history()]
    assert str(c2) in history_after
    assert mgr.head_commit.sha == str(c3)


def test_drop_commit_command_merge_rejected_not_pushed(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    root = make_commit("root", files={"a.txt": "A\n"})
    side = make_commit("side", files={"b.txt": "B\n"}, parents=[root], ref="refs/heads/side")
    merge = make_commit("merge", parents=[root, side])

    proc = CommandProcessor()
    with pytest.raises(GitError, match="merge commit"):
        proc.execute(DropCommitCommand(mgr, str(merge)))
    assert not proc.can_undo
    assert mgr.head_commit.sha == str(merge)


def test_edit_commit_message_command_rewords_and_undoes(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])

    proc = CommandProcessor()
    cmd = EditCommitMessageCommand(mgr, str(c2), "c2 renamed")
    proc.execute(cmd)
    assert mgr.head_commit.sha != str(c2)
    assert mgr.head_commit.message.strip() == "c2 renamed"

    proc.undo()
    assert mgr.head_commit.sha == str(c2)
    assert mgr.head_commit.message.strip() == "c2"


def test_edit_commit_message_command_empty_rejected(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    proc = CommandProcessor()
    with pytest.raises(GitError, match="must not be empty"):
        proc.execute(
            EditCommitMessageCommand(
                committed_repo, committed_repo.head_commit.sha, "  ",
            ),
        )
    assert not proc.can_undo


def test_squash_commits_command_squashes_and_undoes(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    _ensure_app()
    from src.viewmodels.commands import SquashCommitsCommand

    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])

    proc = CommandProcessor()
    cmd = SquashCommitsCommand(mgr, [str(c3), str(c2)], "c2+c3 squashed")
    proc.execute(cmd)
    assert mgr.head_commit.message.strip() == "c2+c3 squashed"
    assert mgr.head_commit.parents == [str(c1)]
    assert proc.can_undo
    assert proc.undo_stack_snapshot()[-1]["name"] == "squash 2 commits"

    proc.undo()
    assert mgr.head_commit.sha == str(c3)
    history = [c.message.strip() for c in mgr.get_all_history()]
    assert history == ["c3", "c2", "c1"]


def test_squash_commits_command_invalid_range_not_pushed(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    _ensure_app()
    from src.viewmodels.commands import SquashCommitsCommand

    mgr = RepositoryManager(str(tmp_git_repo))
    c1 = make_commit("c1", files={"a.txt": "A\n"})
    c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
    c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])

    proc = CommandProcessor()
    with pytest.raises(GitError, match="contiguous chain"):
        proc.execute(SquashCommitsCommand(mgr, [str(c3), str(c1)], "nope"))
    assert not proc.can_undo
    assert mgr.head_commit.sha == str(c3)
