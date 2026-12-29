"""Commit hook trust, command history and refresh after hook side effects."""
import os
from pathlib import Path

import pytest
from src.core.commit_execution import HookRun
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.utils.config import load_config, save_config, set_commit_hooks_enabled
from src.viewmodels.commands import CommandProcessor, CommitCommand
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _hook(manager, name, body):
    hook = Path(manager.storage.path) / "hooks" / name
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(f"#!/bin/sh\nset -eu\n{body}\n".encode())
    hook.chmod(0o755)
    return hook


def _stage(manager, data=b"selected"):
    path = Path(manager.path) / "hello.txt"
    path.write_bytes(data)
    manager.stage_file(path.name)
    path.write_bytes(b"later local edits")
    return path


def _config(manager, tmp_path):
    path = tmp_path / "settings.json"
    cfg = {
        "use_default_git_credentials": False, "author_name": "Reviewer",
        "author_email": "review@example.org", "commit_hook_timeout_seconds": 10,
    }
    set_commit_hooks_enabled(cfg, manager.path, True)
    save_config(path, cfg)
    return path


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_untrusted_commit_and_amend_skip_repository_code(interactive_history, tmp_path):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    try:
        _stage(repo)
        config = _config(repo, tmp_path)
        local = load_config(config)
        set_commit_hooks_enabled(local, str(root), False)
        save_config(config, local)
        vm = MainViewModel(config_path=config)
        vm.set_repository(repo)
        marker = root / "executed"
        for name in ("commit-msg", "pre-commit", "post-commit", "reference-transaction"):
            _hook(repo, name, "echo called >> executed\nexit 1")
        vm.commit_changes("local commit")
        assert git("log", "-1", "--format=%s") == "local commit"
        vm.undo()
        assert git("log", "-1", "--format=%s") != "local commit"
        vm.redo()
        assert git("log", "-1", "--format=%s") == "local commit"
        panel = vm.commit_panel_view_model()
        panel.set_amend_mode(True)
        panel.set_commit_summary("local amend")
        panel.amend_confirmation_requested.connect(vm.amend_commit)
        panel.prepare_amend()
        assert git("log", "-1", "--format=%s") == "local amend"
        vm.undo()
        vm.redo()
        assert not marker.exists() and vm.commit_hooks.report is None
    finally:
        repo.close()


def test_veto_refreshes_index_keeps_draft_and_retry_records_once(committed_repo, tmp_path):
    repo = committed_repo
    current = repo.head_info()[0]
    path = _stage(repo)
    config = _config(repo, tmp_path)
    vm = MainViewModel(config_path=config)
    vm.set_repository(repo)
    errors = []
    vm.error_occurred.connect(errors.append)
    panel = vm.commit_panel_view_model()
    panel.set_commit_summary("Draft")
    panel.set_commit_description("Body")
    pre = _hook(repo, "pre-commit", """
        echo created > version.txt
        git add version.txt
        echo 'check failed' >&2
        exit 1
    """)
    vm.commit_changes(panel.combined_commit_message())
    report = vm.commit_hooks.report
    assert report.state == "failed" and "check failed" in report.output
    assert errors and "check failed" in errors[-1] and "index changed" in errors[-1]
    assert set(panel.staged_files()) == {"version.txt", path.name}
    assert panel.combined_commit_message() == "Draft\n\nBody"
    assert not vm.command_processor().can_undo and repo.head_info()[0] == current
    pre.unlink()
    _hook(repo, "commit-msg", "echo 'Rewritten by Git' > \"$1\"")
    _hook(repo, "post-commit", "echo once >> .git/count")
    vm.commit_changes(panel.combined_commit_message())
    after = repo.head_info()[0]
    assert repo.head_commit.message.strip() == "Rewritten by Git"
    assert repo.head_commit.author_email == "review@example.org"
    assert vm.commit_hooks.report.state == "success"
    assert vm.selected_commit_sha() == after and not panel.has_commit_input()
    processor = vm.command_processor()
    assert len(processor.undo_stack_snapshot()) == 1
    assert "Rewritten by Git" in processor.peek_undo_command().name
    _stage(repo, b"subsequent stage")
    saved_index = (Path(repo.storage.path) / "index").read_bytes()
    vm.undo()
    assert repo.head_info()[0] == current
    vm.redo()
    assert repo.head_info()[0] == after
    assert (Path(repo.storage.path) / "index").read_bytes() == saved_index
    assert path.read_bytes() == b"later local edits"
    assert (Path(repo.storage.path) / "count").read_text().splitlines() == ["once"]


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
@pytest.mark.parametrize("trusted", [True, False])
def test_history_replays_exact_commit_without_replacing_later_edits(interactive_history, trusted):
    root, git = interactive_history
    repo = RepositoryManager(str(root))
    try:
        processor = CommandProcessor()
        _hook(repo, "post-commit", "echo once >> .git/count")
        _stage(repo)
        hooks = HookRun(root.resolve(), 10) if trusted else None
        cmd = CommitCommand(repo, "mine", hooks=hooks)
        before = git("rev-parse", "HEAD")
        processor.execute(cmd)
        created = git("rev-parse", "HEAD")
        assert cmd.result.ref == "refs/heads/main"
        assert (cmd.result.previous_sha, cmd.result.sha) == (before, created)
        assert cmd.result.workdir == str(root.resolve())
        path = _stage(repo, b"later stage")
        index = root / ".git" / "index"
        saved = index.read_bytes()
        assert processor.undo()
        assert git("rev-parse", "HEAD") == before
        assert index.read_bytes() == saved and path.read_bytes() == b"later local edits"
        git("switch", "-qc", "elsewhere")
        assert not processor.redo() and processor.can_redo
        assert git("rev-parse", "HEAD") == git("rev-parse", "main") == before
        git("switch", "main")
        path = _stage(repo, b"new stage before redo")
        saved = index.read_bytes()
        assert processor.redo()
        assert git("rev-parse", "HEAD") == created
        assert index.read_bytes() == saved and path.read_bytes() == b"later local edits"
        counter = root / ".git" / "count"
        if trusted:
            assert counter.read_text().splitlines() == ["once"]
        else:
            assert not counter.exists()
    finally:
        repo.close()


def test_history_does_not_move_another_branch(committed_repo):
    repo = committed_repo
    _stage(repo)
    processor = CommandProcessor()
    cmd = CommitCommand(repo, "mine", hooks=HookRun(Path(repo.path).resolve(), 10))
    processor.execute(cmd)
    created = repo.repo.head.target
    repo.repo.references.create("refs/heads/another", created)
    repo.repo.set_head("refs/heads/another")
    assert not processor.undo() and processor.can_undo
    assert repo.repo.head.target == created
    assert repo.repo.references["refs/heads/main"].target == created


def test_command_rejects_reopened_checkout_after_path_change(committed_repo, tmp_path):
    _stage(committed_repo)
    cmd = CommitCommand(committed_repo, "mine", hooks=HookRun(tmp_path.resolve(), 10))
    with pytest.raises(GitError, match="working directory"):
        cmd.execute()


def test_unfinished_operation_blocks_hook_commit_undo(committed_repo):
    repo = committed_repo
    _stage(repo)
    processor = CommandProcessor()
    cmd = CommitCommand(repo, "mine", hooks=HookRun(Path(repo.path).resolve(), 10))
    processor.execute(cmd)
    created = repo.repo.head.target
    (Path(repo.storage.path) / "CHERRY_PICK_HEAD").write_text(f"{created}\n")
    assert not processor.undo() and processor.can_undo
    assert repo.repo.head.target == created


def test_revoking_consent_on_disk_takes_effect_without_switching(committed_repo, tmp_path):
    config = _config(committed_repo, tmp_path)
    vm = MainViewModel(config_path=config)
    vm.set_repository(committed_repo)
    assert vm.commit_hooks.enabled
    _hook(committed_repo, "pre-commit", "echo ran > executed\nexit 1")
    _stage(committed_repo)
    save_config(config, {"commit_hooks_trusted_paths": []})
    vm.commit_changes("trusted setting removed")
    assert not vm.commit_hooks.enabled
    assert not (Path(committed_repo.path) / "executed").exists()
    assert committed_repo.head_commit.message.strip() == "trusted setting removed"
