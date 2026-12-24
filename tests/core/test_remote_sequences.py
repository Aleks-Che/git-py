"""Real Git sequences over command transports, including external conflict resolution."""
from __future__ import annotations

import pygit2
import pytest
from src.core.exceptions import (
    DirtyWorkTreeError,
    GitError,
    MergeConflictError,
    RebaseConflictError,
)
from src.core.operations import RebaseContinueResult
from src.core.remote import sequences as ops
from src.core.remote.conflicts import conflicting_paths, read_conflict_state
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


def _diverge(history, *, both=False):
    root, git = history
    tip = git("rev-parse", "HEAD")
    git("checkout", "-b", "feature", "HEAD~2")
    for path in ("one", "two") if both else ("one",):
        (root / path).write_bytes(b"from feature\n")
    git("commit", "-am", "change on feature")
    source = git("rev-parse", "HEAD")
    git("checkout", "main")
    return tip, source


def _resolve(history, path="one"):
    root, git = history
    (root / path).write_bytes(b"resolved\n")
    git("add", "--", path)


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_merge_other_target_preserves_original_branch_and_pins_parents(interactive_history):
    root, git = interactive_history
    tip, source = _diverge(interactive_history)
    git("checkout", "-b", "dev", "HEAD^")
    original = git("rev-parse", "HEAD")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(MergeConflictError) as error:
            ops.merge_branch(repo, "feature", target="main")
        conflict = error.value
        assert conflict.target_branch == "main" and conflict.target_oid == tip
        assert conflict.source_oid == source and conflict.conflicting_paths == ["one"]
        assert repo.head_info() == (tip, "main") and repo.is_merge_in_progress()
        state = read_conflict_state(repo)
        assert not state["unsupported"]
        with pytest.raises(MergeConflictError):
            ops.complete_merge(repo, source, "main")
        _resolve(interactive_history)
        assert not conflicting_paths(repo)
        git("branch", "-f", "feature", "dev")
        with pytest.raises(GitError, match="changed"):
            ops.complete_merge(repo, "feature", "main")
        merged = ops.complete_merge(repo, source, "main", expected_identity=state["identity"])
        assert repo.head_info() == (merged, "main") and not repo.is_merge_in_progress()
        assert repo.head_commit.parents == [tip, source]
        assert git("rev-parse", "dev") == original
        assert git("show", "main:one") == "resolved" and git("status", "--short") == ""


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_fast_forward_no_ff_and_identical_replay(interactive_history):
    root, git = interactive_history
    git("checkout", "-b", "target", "HEAD^")
    tip, parent = git("rev-parse", "main"), git("rev-parse", "target")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        assert not ops.merge_branch(repo, "main")
        assert repo.head_info() == (tip, "target")
        assert not ops.merge_branch(repo, "main", no_ff=True)
        git("reset", "--hard", parent)
        repo.refresh()
        assert ops.merge_branch(repo, "main", no_ff=True)
        merged = repo.head_commit
        assert merged.parents == [parent, tip] and not repo.get_raw_status()
        git("reset", "--hard", parent)
        repo.refresh()
        assert ops.merge_branch(repo, "main", no_ff=True, previous_merge_oid=merged.sha)
        assert repo.head_info() == (merged.sha, "target")
        assert not repo.get_raw_status() and not repo.is_merge_in_progress()


def test_server_shell_merge_and_abort_disable_hooks_and_keep_message_out_of_argv(
    interactive_history, ssh_shell,
):
    root, git = interactive_history
    tip, source = _diverge(interactive_history)
    hook = root / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\ntouch hook-ran\nexit 1\n")
    hook.chmod(0o755)
    git("config", "core.hooksPath", ".git/hooks")
    with RemoteRepositoryManager(
        SshTransport(SshTarget("example.invalid"), root.name, control_master=False),
    ) as repo:
        repo.open()
        with pytest.raises(MergeConflictError):
            ops.merge_branch(repo, "feature")
        identity = read_conflict_state(repo)["identity"]
        with pytest.raises(GitError, match="changed"):
            ops.abort_merge(repo, expected_identity=("old",))
        ops.abort_merge(repo, expected_identity=identity)
        assert repo.head_info() == (tip, "main") and not repo.get_raw_status()
        assert not repo.is_merge_in_progress()
        with pytest.raises(MergeConflictError):
            ops.merge_branch(repo, "feature")
        _resolve(interactive_history)
        text = "Слияние\n\nReview $(touch text-ran) $HOME\n"
        ops.complete_merge(repo, source, message=text)
        assert repo.head_commit.message == text
        assert not any("Review $(" in command for command in ssh_shell)
        assert not (root / "hook-ran").exists() and not (root / "text-ran").exists()


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_rebase_multiple_stops_external_stage_and_continue(interactive_history):
    root, git = interactive_history
    before, base = _diverge(interactive_history, both=True)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(RebaseConflictError) as error:
            ops.rebase_branch(repo, "feature")
        assert error.value.target_oid == before and error.value.target_branch == "main"
        assert error.value.conflicting_paths == ["one"] and repo.is_rebase_in_progress()
        first = read_conflict_state(repo)
        assert first["safe_rebase"] and first["onto_oid"] == base
        _resolve(interactive_history)
        result = ops.complete_rebase_continue(repo, expected_identity=first["identity"])
        assert result == RebaseContinueResult.CONFLICTS_REMAIN
        assert conflicting_paths(repo) == ["two"]
        second = read_conflict_state(repo)
        assert second["identity"] != first["identity"]
        _resolve(interactive_history, "two")
        with pytest.raises(GitError, match="changed"):
            ops.complete_rebase_continue(repo, expected_identity=first["identity"])
        result = ops.complete_rebase_continue(repo, expected_identity=second["identity"])
        assert result == RebaseContinueResult.COMPLETED and not repo.is_rebase_in_progress()
        assert git("rev-parse", "HEAD~2") == base and repo.head_info()[1] == "main"
        assert git("status", "--short") == ""


def test_rebase_todo_guard_then_abort(interactive_history, monkeypatch):
    root, git = interactive_history
    before, _ = _diverge(interactive_history)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(RebaseConflictError):
            ops.rebase_branch(repo, "feature")
        _resolve(interactive_history)
        todo = root / ".git/rebase-merge/git-rebase-todo"
        original = todo.read_bytes()
        todo.write_bytes(b"exec touch unexpected\n" + original)
        with pytest.raises(GitError):
            ops.complete_rebase_continue(repo)
        assert not (root / "unexpected").exists()
        todo.write_bytes(original)
        options = ops._options

        def change_during_checks(manager):
            todo.write_bytes(b"exec touch unexpected\n" + original)
            return options(manager)

        with monkeypatch.context() as patch:
            patch.setattr(ops, "_options", change_during_checks)
            with pytest.raises(GitError, match="changed"):
                ops.complete_rebase_continue(repo)
        assert not (root / "unexpected").exists()
        todo.write_bytes(original)
        ops.abort_rebase(repo)
        assert repo.head_info() == (before, "main")
        assert not repo.is_rebase_in_progress() and not repo.get_raw_status()


@pytest.mark.parametrize("action", ["cherry-pick", "revert"])
@pytest.mark.parametrize("resume", ["stage", "commit", "abort"])
def test_pick_and_revert_conflicting_index_and_marker(interactive_history, action, resume):
    root, git = interactive_history
    tip, source = _diverge(interactive_history)
    pick = action == "cherry-pick"
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(MergeConflictError) as error:
            if pick:
                ops.cherry_pick(repo, source, create_commit=resume == "commit")
            elif resume == "commit":
                ops.revert_commit(repo, source)
            else:
                ops.revert(repo, source)
        assert error.value.conflicting_paths == ["one"]
        state = read_conflict_state(repo)
        assert state["operation"] == action and state["source_oid"] == source
        if resume == "abort":
            abort = ops.abort_cherry_pick if pick else ops.abort_revert
            abort(repo, expected_identity=state["identity"])
            assert repo.head_info()[0] == tip and not repo.get_raw_status()
        else:
            _resolve(interactive_history)
            complete = ops.complete_cherry_pick if pick else ops.complete_revert
            with pytest.raises(GitError, match="changed"):
                complete(repo, tip)
            commit = complete(repo, source, expected_identity=state["identity"],
                              create_commit=resume == "commit")
            assert git("show", ":one") == "resolved"
            if resume == "commit":
                assert commit.parents == [tip] and not repo.get_raw_status()
                assert ("change on feature" if pick else "Revert") in commit.message
            else:
                assert commit.sha == tip and repo.index_signature
        assert not read_conflict_state(repo) and not repo.write_blocker


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_clean_pick_and_revert_staged_and_committed(interactive_history):
    root, git = interactive_history
    original = git("rev-parse", "HEAD")
    previous = git("rev-parse", "HEAD^")
    git("checkout", "-b", "work", previous)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        assert ops.cherry_pick(repo, original).sha == previous
        assert repo.index_signature and not repo.write_blocker
        git("reset", "--hard", previous)
        repo.refresh()
        picked = ops.cherry_pick(repo, original, create_commit=True)
        assert picked.parents == [previous] and picked.message == "modify two\n"
        assert ops.revert(repo, picked.sha).sha == picked.sha
        assert repo.index_signature and not repo.write_blocker
        git("reset", "--hard", picked.sha)
        repo.refresh()
        author = pygit2.Signature("Remote author", "a@example.org", 1800000000, -180)
        reverted = ops.revert_commit(repo, picked.sha, author=author)
        assert reverted.parents == [picked.sha] and reverted.author_name == author.name
        assert reverted.author_time == author.time and not repo.write_blocker
        assert git("rev-parse", "HEAD^{tree}") == git("rev-parse", previous + "^{tree}")


def test_merge_revert_parent_selection_and_refusal(interactive_history):
    root, git = interactive_history
    git("checkout", "-b", "target", "HEAD^")
    previous = git("rev-parse", "HEAD")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        assert ops.merge_branch(repo, "main", no_ff=True)
        merged = repo.head_commit.sha
        with pytest.raises(GitError, match="mainline"):
            ops.revert_commit(repo, merged)
        assert ops.revert_commit(repo, merged, mainline=1).parents == [merged]
        assert git("rev-parse", "HEAD^{tree}") == git("rev-parse", previous + "^{tree}")
        with pytest.raises(GitError, match="no changes"):
            ops.revert_commit(repo, merged, mainline=1)
        assert not repo.write_blocker


def test_refuse_dirty_and_custom_drivers_before_checkout(interactive_history):
    root, git = interactive_history
    tip, _ = _diverge(interactive_history)
    git("branch", "target", "HEAD^")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        (root / "one").write_text("dirty")
        with pytest.raises(DirtyWorkTreeError):
            ops.merge_branch(repo, "feature", target="target")
        git("restore", "one")
        git("config", "merge.verifySignatures", "true")
        with pytest.raises(GitError, match="Signature verification"):
            ops.merge_branch(repo, "feature", target="target")
        git("config", "--unset", "merge.verifySignatures")
        git("config", "merge.user.driver", "false")
        with pytest.raises(GitError, match="drivers"):
            ops.merge_branch(repo, "feature", target="target")
        assert git("rev-parse", "main") == tip and git("branch", "--show-current") == "main"


def test_ignored_path_created_and_removed_during_replay(interactive_history):
    root, git = interactive_history
    git("branch", "fork", "HEAD")
    (root / "temp").write_bytes(b"tracked temporarily")
    git("add", "temp")
    git("commit", "-m", "temporary file")
    git("rm", "temp")
    git("commit", "-m", "cleanup")
    before = git("rev-parse", "HEAD")
    (root / ".git/info/exclude").write_text("temp\n")
    (root / "temp").write_bytes(b"my data")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(DirtyWorkTreeError):
            ops.rebase_branch(repo, "fork")
        assert git("rev-parse", "HEAD") == before and (root / "temp").read_bytes() == b"my data"


@pytest.mark.parametrize("pick", [True, False])
def test_keep_current_side_can_finish_empty_pick_or_revert(interactive_history, pick):
    root, git = interactive_history
    tip, source = _diverge(interactive_history)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(MergeConflictError):
            if pick:
                ops.cherry_pick(repo, source, create_commit=True)
            else:
                ops.revert_commit(repo, source)
        git("checkout", "--ours", "--", "one")
        git("add", "one")
        finish = ops.complete_cherry_pick if pick else ops.complete_revert
        assert finish(repo, source).sha == tip
        assert not repo.write_blocker and not repo.get_raw_status()


def test_refuse_unrelated_staged_changes_during_merge_and_abort(interactive_history):
    root, git = interactive_history
    _, source = _diverge(interactive_history)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(MergeConflictError):
            ops.merge_branch(repo, source)
        _resolve(interactive_history)
        (root / "unrelated").write_bytes(b"keep")
        git("add", "unrelated")
        with pytest.raises(DirtyWorkTreeError):
            ops.complete_merge(repo, source)
        with pytest.raises(DirtyWorkTreeError):
            ops.abort_merge(repo)
        assert repo.is_merge_in_progress() and git("show", ":unrelated") == "keep"
        git("restore", "--staged", "unrelated")
        ops.complete_merge(repo, source)
        assert (root / "unrelated").read_bytes() == b"keep"


def test_rebase_abort_external_edits_and_rebased_branch_guard(interactive_history):
    root, git = interactive_history
    original, source = _diverge(interactive_history)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(RebaseConflictError) as error:
            ops.rebase_branch(repo, source)
        assert error.value.source_oid == git("rev-parse", "REBASE_HEAD")
        (root / "two").write_bytes(b"external")
        with pytest.raises(DirtyWorkTreeError):
            ops.abort_rebase(repo)
        assert (root / "two").read_bytes() == b"external"
        git("restore", "two")
        (root / "new").write_bytes(b"only copy")
        git("add", "-N", "new")
        with pytest.raises(DirtyWorkTreeError, match="intent-to-add"):
            ops.abort_rebase(repo)
        git("restore", "--staged", "new")
        git("update-ref", "refs/heads/main", source, original)
        with pytest.raises(GitError, match="moved"):
            ops.abort_rebase(repo)
        assert git("rev-parse", "main") == source and repo.is_rebase_in_progress()
        git("update-ref", "refs/heads/main", original, source)
        ops.abort_rebase(repo)
        assert repo.head_info() == (original, "main")
        assert (root / "new").read_bytes() == b"only copy"


def test_rebase_on_server_shell_ignores_editor_and_disables_auto_update_refs(
    interactive_history, ssh_shell,
):
    root, git = interactive_history
    _, source = _diverge(interactive_history)
    old = git("rev-parse", "HEAD^")
    git("branch", "keep", old)
    git("config", "rebase.updateRefs", "true")
    git("config", "core.editor", "false")
    git("config", "sequence.editor", "false")
    with RemoteRepositoryManager(
        SshTransport(SshTarget("example.invalid"), root.name, control_master=False),
    ) as repo:
        repo.open()
        with pytest.raises(RebaseConflictError):
            ops.rebase_branch(repo, source)
        _resolve(interactive_history)
        assert ops.complete_rebase_continue(repo) == RebaseContinueResult.COMPLETED
        assert repo.head_info()[1] == "main" and git("rev-parse", "keep") == old
        assert git("rev-parse", "HEAD~2") == source and ssh_shell


def test_clean_rebase_and_detached_guard(interactive_history):
    root, git = interactive_history
    git("checkout", "-b", "base", "HEAD~2")
    (root / "independent").write_bytes(b"picked")
    git("add", "independent")
    git("commit", "-m", "unrelated")
    base = git("rev-parse", "HEAD")
    git("checkout", "main")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        ops.rebase_branch(repo, "base")
        assert git("rev-parse", "HEAD~2") == base and not repo.write_blocker
        git("checkout", "--detach")
        repo.refresh()
        with pytest.raises(GitError, match="detached"):
            ops.rebase_branch(repo, "base")
