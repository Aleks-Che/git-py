"""Real stash cycles through Git and the command sent to an SSH login shell."""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from src.core.exceptions import DirtyWorkTreeError, GitError, MergeConflictError, StashSaveError
from src.core.remote import stash
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.stash_history import change_stash
from src.core.remote.target import SshTarget
from src.core.remote.transport import CompletedRemoteCommand, LocalTransport, SshTransport


@contextmanager
def _server(root, shell=False):
    transport = (SshTransport(SshTarget("example.invalid"), root, control_master=False)
                 if shell else LocalTransport(root))
    with RemoteRepositoryManager(transport) as manager:
        manager.open()
        yield manager


@pytest.mark.parametrize(("flag", "shell"), [
    ("--assume-unchanged", True), ("--assume-unchanged", False), ("--skip-worktree", False),
])
def test_stash_all_cannot_erase_hidden_edits(interactive_history, ssh_shell, flag, shell):
    root, git = interactive_history
    git("update-index", flag, "one")
    (root / "one").write_bytes(b"private")
    (root / "extra").write_bytes(b"visible")
    before = git("ls-files", "-v", "-s")
    with _server(root.name if shell else root, shell) as repo:
        assert set(repo.get_raw_status()) == {"extra"}
        with pytest.raises(DirtyWorkTreeError, match="skip-worktree"):
            change_stash(repo, "push")
    assert (root / "one").read_bytes() == b"private"
    assert (root / "extra").read_bytes() == b"visible"
    assert git("ls-files", "-v", "-s") == before and not git("stash", "list")
    assert bool(ssh_shell) == shell


def test_stash_all_checks_existing_ref_lock_before_saving(interactive_history):
    root, git = interactive_history
    (root / "one").write_bytes(b"important")
    (root / ".git/HEAD.lock").write_bytes(b"other writer")
    with _server(root) as repo, pytest.raises(GitError, match="locked"):
        stash.stash_push(repo)
    assert (root / "one").read_bytes() == b"important"
    assert not git("stash", "list")


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_push_pop_drop_restore_and_read_actual_position(interactive_history):
    root, git = interactive_history
    with _server(root) as repo:
        assert stash.stash_push(repo) is None
        assert stash.stash_push_staged(repo) is None
        assert stash.stash_oid_at(repo, 0) is None
        (root / "one").write_bytes(b"index\n")
        git("add", "one")
        (root / "one").write_bytes(b"worktree\n")
        (root / "binary").write_bytes(b"\0\xff\n")
        oid = stash.stash_push(repo, "release")
        assert repo.stash_list[0].sha == oid and len(repo.stash_list) == 1
        assert git("show", "stash^2:one") == "index" and git("show", "stash:one") == "worktree"
        assert not git("status", "--short") and not (root / "binary").exists()
        (root / "two").write_bytes(b"later\n")
        git("stash", "push", "-m", "external")
        assert stash.stash_oid_at(repo, 1) == oid
        assert stash.find_stash_index_by_oid(repo, oid) == 1
        with pytest.raises(GitError, match="list changed"):
            stash.stash_pop(repo, expected_oid=oid)
        assert not git("status", "--short")
        other = git("rev-parse", "stash")
        stash.stash_pop(repo, 1, expected_oid=oid)
        assert [s.sha for s in repo.stash_list] == [other]
        assert (root / "binary").read_bytes() == b"\0\xff\n"
        assert (root / "one").read_bytes() == b"worktree\n"
        assert git("show", ":one") == "index"
        stash.stash_drop(repo, 0)
        assert repo.stash_list == [] and stash.find_stash_index_by_oid(repo, oid) is None
        stash.restore_stash(repo, oid, message="release")
        assert repo.stash_list[0].sha == oid and repo.stash_list[0].message == "release"


def test_shell_no_command_injection_and_untracked_flag(interactive_history, ssh_shell):
    root, git = interactive_history
    msg = "one ' $(touch executed) ; $(echo x) & двa"
    (root / "one").write_bytes(b"new\n")
    (root / "untracked").write_bytes(b"kept\n")
    with _server(root, True) as repo:
        oid = stash.stash_push(repo, msg, include_untracked=False)
        assert oid and msg in repo.stash_list[0].message
        assert git("status", "--short") == "?? untracked"
        assert stash.stash_push(repo, include_untracked=False) is None
        stash.stash_apply(repo)
        assert (root / "one").read_bytes() == b"new\n"
        assert stash.stash_oid_at(repo, 0) == oid
        assert not (root / "executed").exists() and ssh_shell


@pytest.mark.parametrize("shell", [False, True])
def test_one_file_only_including_staged_and_untracked(interactive_history, shell, ssh_shell):
    root, git = interactive_history
    (root / "one").write_bytes(b"selected staged\n")
    (root / "two").write_bytes(b"other staged\n")
    git("add", "one", "two")
    (root / "one").write_bytes(b"selected working\n")
    (root / "two").write_bytes(b"other working\n")
    extra = root / "notes" / "a[12] $(touch injected).txt"
    extra.parent.mkdir()
    extra.write_bytes(b"new data\0\xff")
    with _server(root, shell) as repo:
        oid = stash.stash_single_file(repo, "one")
        assert git("show", "stash:one") == "selected working"
        assert git("show", "stash^2:one") == "selected staged"
        assert git("show", "stash:two") == git("show", "stash^2:two") == "modify two"
        assert git("show", ":two") == "other staged"
        assert git("show", ":one") == "modify one"
        assert (root / "two").read_bytes() == b"other working\n"
        assert (root / "one").read_bytes() == b"modify one\n"
        assert stash.stash_single_file(repo, "one") is None
        stash.stash_single_file(repo, f"notes/{extra.name}")
        assert not extra.exists() and not (root / "injected").exists()
        assert git("rev-parse", "stash^{tree}") == git("rev-parse", "HEAD^{tree}")
        stash.stash_pop(repo)
        assert extra.read_bytes() == b"new data\0\xff"
        stash.stash_pop(repo, expected_oid=oid)
        assert (root / "one").read_bytes() == b"selected working\n"
        assert git("show", ":one") == "selected staged"
        assert git("show", ":two") == "other staged"
        assert (root / "two").read_bytes() == b"other working\n" and not repo.stash_list


def test_staged_only_separate_and_overlapping_edits(interactive_history):
    root, git = interactive_history
    file = root / "one"
    original = b"start\n" + b"stable\n" * 24 + b"end\n"
    file.write_bytes(original)
    git("commit", "-qam", "base")
    staged = original.replace(b"start", b"first")
    file.write_bytes(staged)
    git("add", "one")
    file.write_bytes(staged.replace(b"end", b"last"))
    (root / "two").write_bytes(b"untouched\n")
    with _server(root) as repo:
        oid = stash.stash_push_staged(repo)
        assert oid and git("show", "stash:one") == staged.decode().strip()
        assert git("show", "stash:two") == "modify two"
        assert not git("diff", "--cached", "--name-only")
        assert file.read_bytes() == original.replace(b"end", b"last")
        assert (root / "two").read_bytes() == b"untouched\n"
        file.write_bytes(staged)
        git("add", "one")
        file.write_bytes(staged.replace(b"first", b"incompatible"))
        with pytest.raises(DirtyWorkTreeError):
            stash.stash_push_staged(repo)
        assert file.read_bytes().startswith(b"incompatible")
        assert git("show", ":one") == staged.decode().strip()
        assert [s.sha for s in stash.list_stashes(repo)] == [oid]


@pytest.mark.parametrize("method", [stash.stash_apply, stash.stash_pop])
def test_conflict_retains_stash_and_reports_paths(interactive_history, method):
    root, git = interactive_history
    (root / "one").write_bytes(b"stashed\n")
    git("stash", "push")
    (root / "one").write_bytes(b"different\n")
    git("commit", "-qam", "newer")
    with _server(root) as repo:
        oid, (tip, branch) = repo.stash_list[0].sha, repo.head_info()
        with pytest.raises(MergeConflictError) as error:
            method(repo)
        exc = error.value
        assert (exc.source_oid, exc.target_oid, exc.target_branch) == (oid, tip, branch)
        assert exc.conflicting_paths == ["one"] and repo.write_blocker
        assert git("rev-parse", "stash") == oid and git("ls-files", "-u")


def test_ignored_collision_keeps_files_and_stash(interactive_history):
    root, git = interactive_history
    (root / "note").write_bytes(b"untracked\n")
    (root / "one").write_bytes(b"stashed\n")
    git("stash", "push", "-u")
    (root / ".git/info/exclude").write_text("note\n")
    (root / "note").write_bytes(b"external\n")
    with _server(root) as repo:
        assert not repo.get_raw_status()
        with pytest.raises(DirtyWorkTreeError):
            stash.stash_pop(repo)
        assert (root / "note").read_bytes() == b"external\n"
        assert git("show", "stash:one") == "stashed" and not git("status", "--short")


def test_staged_deletion_with_ignored_replacement_refused(interactive_history):
    root, git = interactive_history
    git("rm", "one")
    (root / ".git/info/exclude").write_text("one\n")
    (root / "one").write_bytes(b"preserve\n")
    with _server(root) as repo:
        with pytest.raises(DirtyWorkTreeError):
            stash.stash_push(repo)
        assert (root / "one").read_bytes() == b"preserve\n"
        assert not git("stash", "list") and git("diff", "--cached", "--name-only") == "one"


def test_cleanup_failure_identifies_only_new_record(interactive_history, monkeypatch):
    root, git = interactive_history
    (root / "one").write_bytes(b"old\n")
    git("stash", "push")
    original = git("rev-parse", "stash")
    (root / "one").write_bytes(b"new\n")
    real = stash.run
    saved = False

    def fail(repo, args, **kwargs):
        if saved:
            real(repo, args, **kwargs)
        return CompletedRemoteCommand(b"", b"failure", 1)

    with _server(root) as repo:
        monkeypatch.setattr(stash, "run", fail)
        with pytest.raises(StashSaveError) as error:
            stash.stash_push(repo)
        assert error.value.saved_oid is None and repo.stash_list[0].sha == original
        saved = True
        with pytest.raises(StashSaveError) as error:
            stash.stash_push(repo)
        assert error.value.saved_oid == git("rev-parse", "stash") != original


def test_external_stash_after_apply_is_never_dropped(interactive_history, monkeypatch):
    root, git = interactive_history
    (root / "one").write_bytes(b"stored\n")
    git("stash", "push")
    oid = git("rev-parse", "stash")
    (root / "two").write_bytes(b"external\n")
    other = git("stash", "create")
    git("restore", "two")
    real = stash.run

    def change(repo, args, **kwargs):
        result = real(repo, args, **kwargs)
        if "apply" in args:
            git("stash", "store", "-m", "external", other)
        return result

    with _server(root) as repo:
        monkeypatch.setattr(stash, "run", change)
        with pytest.raises(GitError, match="applied"):
            stash.stash_pop(repo)
        assert (root / "one").read_bytes() == b"stored\n"
        assert [s.sha for s in stash.list_stashes(repo)] == [other, oid]


def test_nested_file_mode_and_sibling_are_preserved(interactive_history):
    root, git = interactive_history
    git("config", "core.filemode", "false")
    path = root / "scripts" / "part" / "run"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old\n")
    (path.parent / "sibling").write_bytes(b"untouched\n")
    git("add", "scripts")
    git("commit", "-qm", "base")
    path.write_bytes(b"index\n")
    git("add", "--chmod=+x", "scripts/part/run")
    path.write_bytes(b"on disk\n")
    with _server(root) as repo:
        stash.stash_single_file(repo, "scripts/part/run")
        for ref in ("stash", "stash^2"):
            assert git("ls-tree", ref, "scripts/part/run").startswith("100755 ")
            assert git("show", f"{ref}:scripts/part/sibling") == "untouched"
        assert not git("status", "--short")
        stash.stash_pop(repo)
        assert git("show", ":scripts/part/run") == "index"
        assert path.read_bytes() == b"on disk\n"


def test_ssh_reply_lost_after_push_does_not_hide_saved_stash(interactive_history, monkeypatch):
    root, git = interactive_history
    (root / "one").write_bytes(b"archive\n")
    real = stash.run

    def disconnect(repo, args, **kwargs):
        real(repo, args, **kwargs)
        raise GitError("no response")

    with _server(root) as repo:
        monkeypatch.setattr(stash, "run", disconnect)
        with pytest.raises(StashSaveError) as error:
            stash.stash_push(repo)
        assert error.value.saved_oid == git("rev-parse", "stash")
        assert git("show", "stash:one") == "archive"


def test_non_stash_commit_is_not_stored(interactive_history):
    root, git = interactive_history
    with _server(root) as repo:
        with pytest.raises(GitError, match="not a stash"):
            stash.restore_stash(repo, git("rev-parse", "HEAD"))
        assert not git("stash", "list")


def test_missing_reply_does_not_claim_another_clients_stash(interactive_history, monkeypatch):
    root, git = interactive_history
    (root / "one").write_bytes(b"archive\n")

    def disconnect(repo, args, **kwargs):
        git("stash", "push", "-m", "different operation")
        raise GitError("no response")

    with _server(root) as repo:
        monkeypatch.setattr(stash, "run", disconnect)
        with pytest.raises(GitError, match="no response"):
            stash.stash_push(repo, "my operation")
        assert git("show", "stash:one") == "archive"


def test_partially_staged_new_file_is_restored_exactly(interactive_history):
    root, git = interactive_history
    (root / "new").write_bytes(b"first\n")
    git("add", "new")
    (root / "new").write_bytes(b"second\n")
    with _server(root) as repo:
        stash.stash_single_file(repo, "new")
        assert not (root / "new").exists() and not git("status", "--short")
        stash.stash_pop(repo)
        assert git("show", ":new") == "first"
        assert (root / "new").read_bytes() == b"second\n"
