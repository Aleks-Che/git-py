"""R6. Exercise real Git history through the processor and an isolated SSH tab."""
from __future__ import annotations

import pytest
from src.core.exceptions import GitError, MergeConflictError
from src.core.pull_strategy import PullPreview
from src.core.remote import operations
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.utils.config import save_config
from src.viewmodels.commands import (
    CommandProcessor,
    DropCommitCommand,
    MergeCommand,
    PullCommand,
    RebaseCommand,
    SquashCommitsCommand,
)
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab


def _diverge(root, git):
    git("checkout", "-qb", "upstream", "main^")
    (root / "incoming").write_bytes(b"added\n")
    git("add", "incoming")
    git("commit", "-qm", "add incoming")
    git("checkout", "-q", "main")


def _tracking(root, git, source, ahead, behind):
    sha = git("rev-parse", source)
    git("remote", "add", "origin", "https://example.invalid/repo")
    git("update-ref", "refs/remotes/origin/reviewed", sha)
    git("branch", "--set-upstream-to", "origin/reviewed", "main")
    return PullPreview(str(root), "main", "origin", "reviewed",
                       git("rev-parse", "main"), sha, ahead, behind)


@pytest.mark.parametrize("operation", ["merge", "rebase", "drop", "pull-merge", "pull-rebase"])
def test_failed_undo_and_redo_retain_the_entry_then_restore_exact_tip(
    interactive_history, operation,
):
    root, git = interactive_history
    _diverge(root, git)
    head = git("rev-parse", "HEAD")
    preview = _tracking(root, git, "upstream", 1, 1)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        if operation.startswith("pull-"):
            command = PullCommand(repo, strategy=operation[5:], preview=preview)
        elif operation == "merge":
            command = MergeCommand(repo, "upstream")
        elif operation == "rebase":
            command = RebaseCommand(repo, "upstream")
        else:
            command = DropCommitCommand(repo, head)
        processor = CommandProcessor()
        errors = []
        processor.error_occurred.connect(errors.append)
        processor.execute(command)
        tip = git("rev-parse", "HEAD")
        assert tip != head and repo.head_info() == (tip, "main")
        if isinstance(command, PullCommand):
            assert command.tips == (head, tip)
        # Replaying the result must never depend on an upstream or a mutable branch.
        git("remote", "remove", "origin")
        git("branch", "-D", "upstream")
        tracked = root / "one"
        clean = tracked.read_bytes()
        tracked.write_bytes(b"pending\n")
        if operation in ("drop", "pull-merge"):
            git("add", "one")
        status = git("status", "--short")
        assert not processor.undo() and errors
        assert processor.peek_undo_command() is command and not processor.can_redo
        assert git("rev-parse", "HEAD") == tip and git("status", "--short") == status
        assert tracked.read_bytes() == b"pending\n"
        git("restore", "--source=HEAD", "--staged", "--worktree", "one")
        assert processor.undo(), errors
        assert repo.head_info() == (head, "main") and not processor.can_undo

        git("checkout", "-qb", "other")
        repo.refresh()
        assert not processor.redo()
        assert processor.peek_redo_command() is command and not processor.can_undo
        assert git("rev-parse", "HEAD") == head and git("branch", "--show-current") == "other"
        git("checkout", "-q", "main")
        repo.refresh()
        assert processor.redo(), errors
        assert repo.head_info() == (tip, "main") and tracked.read_bytes() == clean
        assert not git("status", "--short") and len(errors) == 2


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_fast_forward_pull_revalidates_preview_and_works_offline(interactive_history):
    root, git = interactive_history
    tip = git("rev-parse", "HEAD")
    git("checkout", "-qb", "ahead")
    (root / "one").write_bytes(b"newer\n")
    git("commit", "-qam", "newer")
    git("checkout", "-q", "main")
    preview = _tracking(root, git, "ahead", 0, 1)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        command = PullCommand(repo, strategy="ff-only", preview=preview)
        processor = CommandProcessor()
        git("update-ref", "refs/remotes/origin/reviewed", tip)
        with pytest.raises(GitError, match="preview"):
            processor.execute(command)
        assert not processor.can_undo and git("rev-parse", "HEAD") == tip
        git("update-ref", "refs/remotes/origin/reviewed", preview.fetched)
        processor.execute(command)
        assert command.tips == (tip, preview.fetched)
        git("remote", "remove", "origin")
        assert processor.undo() and repo.head_info() == (tip, "main")
        assert processor.redo() and repo.head_info() == (preview.fetched, "main")


@pytest.mark.parametrize("operation", ["merge", "rebase", "drop", "squash", "pull"])
def test_result_is_pinned_before_post_write_refresh(interactive_history, operation):
    root, git = interactive_history
    _diverge(root, git)
    preview = _tracking(root, git, "upstream", 1, 1)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        command = {
            "merge": MergeCommand(repo, "upstream"),
            "rebase": RebaseCommand(repo, "upstream"),
            "drop": DropCommitCommand(repo, preview.head),
            "squash": SquashCommitsCommand(
                repo, git("rev-list", "-n", "2", "HEAD^").splitlines(), "joined",
            ),
            "pull": PullCommand(repo, preview=preview),
        }[operation]
        processor = CommandProcessor()
        # Match the worker's delayed refresh. An unrelated commit on the
        # same branch must not silently become part of this operation.
        repo.defer_refresh = True
        command.execute()
        actual = git("rev-parse", "HEAD")
        git("commit", "--allow-empty", "-qm", "external")
        repo.defer_refresh = False
        repo.refresh()
        command.capture_remote_result()
        processor.record_success(command)
        assert command.remote_result == (actual, "main")
        assert not processor.undo() and processor.peek_undo_command() is command
        assert git("log", "-1", "--format=%s") == "external"


@pytest.mark.parametrize("middle", [False, True])
def test_squash_never_resets_pending_index_or_worktree(interactive_history, middle):
    root, git = interactive_history
    before = git("rev-parse", "HEAD")
    chain = git("rev-list", "-n", "2", "HEAD^" if middle else "HEAD").splitlines()
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        processor = CommandProcessor()
        command = SquashCommitsCommand(repo, chain, "combined")
        processor.execute(command)
        after = git("rev-parse", "HEAD")
        (root / "one").write_bytes(b"index\n")
        git("add", "one")
        (root / "one").write_bytes(b"more changes\n")
        git("checkout", "-qb", "unrelated")
        repo.refresh()
        assert not processor.undo() and processor.peek_undo_command() is command
        assert git("rev-parse", "HEAD") == after and git("rev-parse", "main") == after
        git("checkout", "-q", "main")
        repo.refresh()
        assert processor.undo() and repo.head_info() == (before, "main")
        assert processor.redo() and repo.head_info() == (after, "main")
        assert git("show", ":one") == "index" and (root / "one").read_bytes() == b"more changes\n"


def test_merge_preflights_both_checkouts_before_either_write(interactive_history, tmp_path):
    root, git = interactive_history
    _diverge(root, git)
    before = git("rev-parse", "main")
    git("checkout", "-qb", "dev")
    previous = root / "previous"
    previous.write_bytes(b"dev only\n")
    git("add", "previous")
    git("commit", "-qm", "dev")
    dev = git("rev-parse", "HEAD")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        processor = CommandProcessor()
        command = MergeCommand(repo, "upstream", "main")
        processor.execute(command)
        merged = git("rev-parse", "HEAD")
        previous.write_bytes(b"do not replace\n")
        assert not processor.undo()
        assert processor.peek_undo_command() is command
        assert git("rev-parse", "main") == merged and previous.read_bytes() == b"do not replace\n"
        previous.unlink()
        linked = str(tmp_path / "linked")
        git("worktree", "add", "-q", linked, "dev")
        assert not processor.undo()
        assert git("rev-parse", "main") == merged and git("branch", "--show-current") == "main"
        git("worktree", "remove", linked)
        git("branch", "-f", "dev", "main")
        assert not processor.undo() and git("rev-parse", "HEAD") == merged
        git("branch", "-f", "dev", dev)
        assert processor.undo() and repo.head_info() == (dev, "dev")
        assert git("rev-parse", "main") == before and previous.read_bytes() == b"dev only\n"

        incoming = root / "incoming"
        (root / ".git/info/exclude").write_text("incoming\n")
        incoming.write_bytes(b"ignored\n")
        assert not processor.redo() and processor.peek_redo_command() is command
        assert git("branch", "--show-current") == "dev"
        assert incoming.read_bytes() == b"ignored\n" and git("rev-parse", "main") == before
        incoming.unlink()
        assert processor.redo() and repo.head_info() == (merged, "main")
        assert incoming.read_bytes() == b"added\n"


def test_conflicted_merge_refuses_abort_if_original_checkout_changed(ssh_diverged):
    file, git = ssh_diverged
    git("checkout", "-q", "dev")
    dev = git("rev-parse", "dev")
    with RemoteRepositoryManager(LocalTransport(file.parent)) as repo:
        repo.open()
        processor = CommandProcessor()
        command = MergeCommand(repo, "feature", "main")
        with pytest.raises(MergeConflictError):
            processor.execute(command)
        markers = file.read_bytes()
        git("branch", "-f", "dev", "main")
        assert not processor.undo() and processor.peek_undo_command() is command
        assert file.read_bytes() == markers and git("ls-files", "-u")
        git("branch", "-f", "dev", dev)
        assert processor.undo() and repo.head_info() == (dev, "dev")
        assert not git("status", "--short")


def test_drop_undo_protects_hidden_and_intent_to_add_entries(interactive_history):
    root, git = interactive_history
    before = git("rev-parse", "HEAD")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        processor = CommandProcessor()
        command = DropCommitCommand(repo, before)
        processor.execute(command)
        dropped = git("rev-parse", "HEAD")
        file = root / "two"
        for flag in ("assume-unchanged", "skip-worktree"):
            git("update-index", "--" + flag, "two")
            file.write_bytes(b"hidden\n")
            assert not processor.undo() and processor.peek_undo_command() is command
            assert git("rev-parse", "HEAD") == dropped and file.read_bytes() == b"hidden\n"
            git("update-index", "--no-" + flag, "two")
            git("restore", "two")
        intent = root / "intent"
        intent.write_bytes(b"new file\n")
        git("add", "-N", "intent")
        assert not processor.undo() and git("ls-files", "intent") == "intent"
        assert git("rev-parse", "HEAD") == dropped and intent.read_bytes() == b"new file\n"
        git("restore", "--staged", "intent")
        assert processor.undo() and repo.head_info() == (before, "main")
        assert intent.read_bytes() == b"new file\n"


@pytest.mark.parametrize("locked_ref", ["HEAD", "refs/heads/main"])
def test_locked_ref_must_not_leave_reset_files_or_an_updated_index(
    interactive_history, locked_ref,
):
    root, git = interactive_history
    before = git("rev-parse", "HEAD")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        processor = CommandProcessor()
        command = DropCommitCommand(repo, before)
        processor.execute(command)
        tip = git("rev-parse", "HEAD")
        previous = (root / "two").read_bytes()
        lock = root / ".git" / (locked_ref + ".lock")
        lock.write_bytes(b"busy")
        assert not processor.undo() and processor.peek_undo_command() is command
        assert lock.read_bytes() == b"busy" and git("rev-parse", "HEAD") == tip
        assert (root / "two").read_bytes() == previous and not git("status", "--short")
        lock.unlink()
        assert processor.undo() and repo.head_info() == (before, "main")


@pytest.fixture
def ssh_session(tmp_path, qtbot):
    config = tmp_path / "config.json"
    save_config(config, {"auto_fetch_enabled": False, "remote_control_master": False})
    main = MainViewModel(config_path=config)
    errors = []
    main.error_occurred.connect(errors.append)

    def wait():
        qtbot.waitUntil(lambda: not (main.is_busy() or main.remote.busy), timeout=60000)

    def resolve():
        main.remote.activate(RepoTab("~/repo", SshTarget("example.invalid")))
        wait()
        main.merge_branch("feature")
        wait()
        assert main.remote.can_resume and not main.command_processor().can_undo, errors
        main.resolve_conflict("story.txt", "manual resolution\n")
        wait()
        assert main.remote.can_write and not errors, errors

    yield main, resolve, wait, errors
    wait()
    main.remote.deactivate()


def test_external_commit_before_worker_refresh_is_never_the_merge_result(
    ssh_diverged, ssh_session, monkeypatch,
):
    file, git = ssh_diverged
    main, resolve, wait, errors = ssh_session
    monkeypatch.setattr(
        "src.viewmodels.remote_repository_viewmodel.SshTransport",
        lambda *args, **kwargs: LocalTransport(file.parent),
    )
    complete_merge = operations.complete_merge

    def external_commit(*args, **kwargs):
        merged = complete_merge(*args, **kwargs)
        git("commit", "--allow-empty", "-qm", "external")
        return merged

    monkeypatch.setattr(operations, "complete_merge", external_commit)
    resolve()
    command = main.command_processor().peek_undo_command()
    assert command and command.remote_result == (git("rev-parse", "HEAD^"), "main"), errors
    main.undo()
    wait()
    assert errors and main.command_processor().peek_undo_command() is command
    assert git("log", "-1", "--format=%s") == "external"


def test_ssh_merge_resolution_undo_does_not_consume_history_on_refusal(
    ssh_diverged, ssh_shell, ssh_session,
):
    file, git = ssh_diverged
    original = git("rev-parse", "HEAD")
    main, resolve, wait, errors = ssh_session
    processor = main.command_processor()
    resolve()
    merged = git("rev-parse", "HEAD")
    assert merged != original
    command = processor.peek_undo_command()

    file.write_bytes(b"external\n")
    main.undo()
    wait()
    assert errors and processor.peek_undo_command() is command and not processor.can_redo
    assert git("rev-parse", "HEAD") == merged and file.read_bytes() == b"external\n"
    git("restore", file.name)
    main.remote.refresh()
    wait()
    main.undo()
    wait()
    assert git("rev-parse", "HEAD") == original and processor.peek_redo_command() is command
    assert not processor.can_undo and not main.conflict_state()

    git("branch", "-f", "feature", "dev")
    main.redo()
    wait()
    assert git("rev-parse", "HEAD") == merged and file.read_bytes() == b"manual resolution\n"
    assert processor.peek_undo_command() is command and not processor.can_redo
    assert len(errors) == 1 and ssh_shell
