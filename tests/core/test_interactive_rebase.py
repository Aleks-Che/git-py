"""Real Git rebase sequences in disposable local repositories."""
from dataclasses import replace
from pathlib import Path

import pytest
from src.core import interactive_rebase
from src.core.exceptions import GitError
from src.core.interactive_rebase import (
    STATE_FILENAME,
    abort_interactive_rebase,
    continue_interactive_rebase,
    read_interactive_rebase,
    start_interactive_rebase,
)
from src.core.rebase_plan import read_rebase_plan
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git


def _run(repo, *args):
    return _git(repo.path, list(args)).decode().rstrip("\n")


@pytest.fixture
def repo(committed_repo):
    _run(committed_repo, "config", "user.name", "Tester")
    _run(committed_repo, "config", "user.email", "t@example.org")
    return committed_repo


def _commit(repo, message, value=None, path="hello.txt"):
    if value is not None:
        (Path(repo.path) / path).write_bytes(value)
        _run(repo, "add", "--", path)
    _run(repo, "commit", "--allow-empty", "--no-gpg-sign", "-m", message)


def _conflict(repo):
    _commit(repo, "first", b"first\n")
    _commit(repo, "second", b"second\n")
    plan = read_rebase_plan(repo, count=2)
    return replace(plan, steps=plan.steps[::-1])


def _resolve(repo, text):
    (Path(repo.path) / "hello.txt").write_bytes(text)
    _run(repo, "add", "hello.txt")


def _finished(repo, result):
    assert result.result_sha == _run(repo, "rev-parse", "HEAD")
    assert result.plan.branch == _run(repo, "symbolic-ref", "--short", "HEAD")
    assert read_interactive_rebase(repo) is None
    assert not Path(repo.storage.path, "rebase-merge").exists()


def test_reword_multiline_text_never_enters_a_command(repo):
    _commit(repo, "before", b"one\n")
    plan = read_rebase_plan(repo, count=1)
    message = "Первый заголовок\n\n# useful text\nexec touch danger\n' $(touch danger) \"\n"
    edited = replace(plan.steps[0], action="reword", new_message=message)
    result = start_interactive_rebase(repo, replace(plan, steps=(edited,)))
    _finished(repo, result)
    assert _run(repo, "log", "-1", "--format=%B") == message.rstrip("\n")
    assert not Path(repo.path, "danger").exists()


def test_fold_and_drop(repo):
    for name in ("first", "second", "third", "fourth"):
        _commit(repo, name, b"file\n", name)
    plan = read_rebase_plan(repo, count=4)
    one, two, three, four = plan.steps
    result = start_interactive_rebase(repo, replace(plan, steps=(
        replace(one, action="reword", new_message="renamed"),
        replace(two, action="squash"),
        replace(three, action="fixup"),
        replace(four, action="drop"),
    )))
    _finished(repo, result)
    assert _run(repo, "log", "-1", "--format=%B") == "renamed\n\nsecond"
    assert _run(repo, "rev-parse", "HEAD^") == plan.base_sha
    assert Path(repo.path, "third").exists() and not Path(repo.path, "fourth").exists()


@pytest.mark.parametrize("action", ["fixup", "squash"])
@pytest.mark.parametrize("keep_current", [False, True])
def test_conflict_while_folding_preserves_reviewed_message(repo, action, keep_current):
    _commit(repo, "first", b"first\n")
    _commit(repo, "remove", b"middle\n")
    _commit(repo, "last", b"last\n")
    plan = read_rebase_plan(repo, count=3)
    one, two, three = plan.steps
    plan = replace(plan, steps=(
        replace(one, action="reword", new_message="renamed"),
        replace(two, action="drop"),
        replace(three, action=action),
    ))
    paused = start_interactive_rebase(repo, plan)
    assert paused.step == 3 and not paused.result_sha
    text = "first" if keep_current else "manual"
    _resolve(repo, (text + "\n").encode())
    _finished(repo, continue_interactive_rebase(repo, read_interactive_rebase(repo)))
    assert _run(repo, "rev-parse", "HEAD^") == plan.base_sha
    assert _run(repo, "show", "HEAD:hello.txt") == text
    message = "renamed\n\nlast" if action == "squash" else "renamed"
    assert _run(repo, "log", "-1", "--format=%B") == message


def test_two_conflicts_survive_restart_and_use_original_plan(repo):
    plan = _conflict(repo)
    first = start_interactive_rebase(repo, plan)
    assert not first.error and not first.result_sha and first.step == 1
    assert Path(repo.repo.path, STATE_FILENAME).is_file()
    with pytest.raises(GitError, match="Resolve"):
        continue_interactive_rebase(repo, first)
    restarted = RepositoryManager(repo.path)
    try:
        assert read_interactive_rebase(restarted) == first
        _resolve(restarted, b"manual one\n")
        second = continue_interactive_rebase(restarted, first)
        assert not second.error and not second.result_sha and second.step == 2
        assert second.plan == plan and read_interactive_rebase(restarted) == second
        with pytest.raises(GitError):
            continue_interactive_rebase(restarted, first)
        _resolve(restarted, b"manual two\n")
        _finished(restarted, continue_interactive_rebase(restarted, second))
        assert _run(restarted, "show", "HEAD^:hello.txt") == "manual one"
        assert _run(restarted, "show", "HEAD:hello.txt") == "manual two"
    finally:
        restarted.close()


def test_abort_restores_original_commit_and_files(repo):
    plan = _conflict(repo)
    current = start_interactive_rebase(repo, plan)
    abort_interactive_rebase(repo, current)
    assert _run(repo, "rev-parse", "HEAD") == plan.original_sha
    assert _run(repo, "status", "--porcelain") == ""
    assert read_interactive_rebase(repo) is None


@pytest.mark.parametrize("kind", ["json", "owner", "todo", "done", "policy", "authors",
                                  "changed-head", "changed-branch", "switched-branch"])
def test_corrupt_or_external_operation_never_executes_an_unreviewed_todo(repo, kind):
    plan = _conflict(repo)
    current = start_interactive_rebase(repo, plan)
    admin = Path(repo.repo.path)
    folder = admin / "rebase-merge"
    if kind == "json":
        (admin / STATE_FILENAME).unlink()
    elif kind == "owner":
        (folder / "git-py-owner").unlink()
    elif kind == "todo":
        (folder / "git-rebase-todo").write_bytes(b"exec touch danger\n")
    elif kind == "done":
        (folder / "done").write_bytes(b"pick " + plan.base_sha.encode() + b"\n")
    elif kind == "policy":
        (folder / "update-refs").write_bytes(b"refs/heads/another\n")
    elif kind == "authors":
        (folder / "author-script").write_bytes(b"touch danger\n")
    elif kind == "changed-head":
        _run(repo, "update-ref", "HEAD", plan.original_sha)
    elif kind == "changed-branch":
        _run(repo, "update-ref", "refs/heads/main", plan.base_sha)
    elif kind == "switched-branch":
        _run(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    before = (admin / "HEAD").read_bytes(), (admin / "index").read_bytes()
    with pytest.raises(GitError):
        read_interactive_rebase(repo)
    for action in (continue_interactive_rebase, abort_interactive_rebase):
        with pytest.raises(GitError):
            action(repo, current)
    assert before == ((admin / "HEAD").read_bytes(), (admin / "index").read_bytes())
    assert not Path(repo.path, "danger").exists() and folder.exists()


@pytest.mark.parametrize("kind", ["staged", "unstaged", "untracked"])
def test_other_edits_survive_failed_continue_and_abort(repo, kind):
    _commit(repo, "stable", b"before\n", "other")
    current = start_interactive_rebase(repo, _conflict(repo))
    _resolve(repo, b"resolution\n")
    target = Path(repo.path, "new" if kind == "untracked" else "other")
    target.write_bytes(b"external\n")
    if kind == "staged":
        _run(repo, "add", "other")
    for action in (continue_interactive_rebase, abort_interactive_rebase):
        with pytest.raises(GitError):
            action(repo, current)
        assert target.read_bytes() == b"external\n"
        assert read_interactive_rebase(repo) == current


def test_ignored_directory_does_not_block_continue_or_abort(repo):
    _commit(repo, "ignore tools", b".venv/\n", ".gitignore")
    target = Path(repo.path, ".venv", "tool")
    target.parent.mkdir()
    target.write_bytes(b"local")
    plan = _conflict(repo)
    first = start_interactive_rebase(repo, plan)
    _resolve(repo, b"edited\n")
    second = continue_interactive_rebase(repo, first)
    assert second.step == 2 and not second.result_sha
    abort_interactive_rebase(repo, second)
    assert target.read_bytes() == b"local"
    assert _run(repo, "rev-parse", "HEAD") == plan.original_sha


def test_empty_commits_empty_message_and_drop_between_squash(repo):
    _run(repo, "commit", "--allow-empty", "--allow-empty-message", "-m", "")
    _commit(repo, "base of fold", b"file\n", "folder")
    _commit(repo, "skipped")
    _commit(repo, "folded", b"other\n", "new")
    plan = read_rebase_plan(repo, count=4)
    empty, base, skip, fold = plan.steps
    result = start_interactive_rebase(repo, replace(plan, steps=(
        empty, base, replace(skip, action="drop"), replace(fold, action="squash"),
    )))
    _finished(repo, result)
    assert _run(repo, "log", "-1", "--format=%B") == "base of fold\n\nfolded"
    assert _run(repo, "log", "-1", "--format=%B", "HEAD^") == ""
    assert _run(repo, "rev-parse", "HEAD~2") == plan.base_sha


def test_git_config_cannot_rewrite_other_refs_or_invoke_editors(repo, monkeypatch):
    _commit(repo, "first", b"a", "first")
    _run(repo, "branch", "middle")
    before = _run(repo, "rev-parse", "middle")
    _commit(repo, "fixup! first", b"b", "second")
    for name in ("commit.gpgSign", "rebase.autoSquash", "rebase.autoStash", "rebase.updateRefs",
                 "rebase.abbreviateCommands", "rebase.rebaseMerges"):
        _run(repo, "config", name, "true")
    for name in ("sequence.editor", "core.editor", "gpg.program", "core.fsmonitor"):
        _run(repo, "config", name, "touch danger")
    _run(repo, "config", "rebase.instructionFormat", "%s%nexec touch danger")
    monkeypatch.setenv("GIT_EDITOR", "touch danger")
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", "touch danger")
    plan = read_rebase_plan(repo, count=2)
    result = start_interactive_rebase(repo, replace(plan, steps=plan.steps[::-1]))
    _finished(repo, result)
    assert not Path(repo.path, "danger").exists()
    assert _run(repo, "rev-parse", "middle") == before
    assert _run(repo, "log", "-2", "--format=%s") == "first\nfixup! first"
    assert not _run(repo, "stash", "list")


def test_linked_worktree_uses_private_git_directory(repo, linked_worktree):
    primary = repo.head_info()
    plan = _conflict(linked_worktree)
    state = start_interactive_rebase(linked_worktree, plan)
    assert read_interactive_rebase(linked_worktree) == state
    assert read_interactive_rebase(repo) is None
    assert Path(linked_worktree.repo.path, STATE_FILENAME).exists()
    abort_interactive_rebase(linked_worktree, state)
    assert repo.head_info() == primary and not _run(repo, "status", "--porcelain")


def test_external_abort_cleans_both_markers_and_foreign_rebase_stays_external(repo):
    state = start_interactive_rebase(repo, _conflict(repo))
    _run(repo, "rebase", "--abort")
    assert read_interactive_rebase(repo) is None
    folder = Path(repo.repo.path, "rebase-merge")
    folder.mkdir()
    (folder / "interactive").write_bytes(b"")
    assert read_interactive_rebase(repo) is None
    with pytest.raises(GitError):
        abort_interactive_rebase(repo, state)


def test_empty_manual_resolution_does_not_discard_the_selected_commit(repo):
    plan = _conflict(repo)
    first = start_interactive_rebase(repo, plan)
    _resolve(repo, _git(repo.path, ["show", "HEAD:hello.txt"]))
    result = continue_interactive_rebase(repo, first)
    _finished(repo, result)
    assert _run(repo, "rev-parse", "HEAD~2") == plan.base_sha


def test_sequence_editor_rejects_last_moment_switch_to_another_branch(repo, monkeypatch):
    _commit(repo, "original", b"text")
    plan = read_rebase_plan(repo, count=1)
    _run(repo, "branch", "other")
    edit = replace(plan.steps[0], action="reword", new_message="would rewrite")
    run = interactive_rebase._Git.run

    def race(self, args, **kwargs):
        if "rebase" in args:
            _run(repo, "switch", "other")
        return run(self, args, **kwargs)

    monkeypatch.setattr(interactive_rebase._Git, "run", race)
    with pytest.raises(GitError):
        start_interactive_rebase(repo, replace(plan, steps=(edit,)))
    assert _run(repo, "branch", "--show-current") == "other"
    assert _run(repo, "rev-parse", "main") == _run(repo, "rev-parse", "other") == plan.original_sha
    assert not Path(repo.repo.path, "rebase-merge").exists()
