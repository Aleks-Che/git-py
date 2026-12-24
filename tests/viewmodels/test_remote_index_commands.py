"""Remote staging participates in the same history as other Git commands."""
from __future__ import annotations

from pathlib import Path

import pytest
from src.core.diff_parser import parse_diff_lines
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import LocalTransport
from src.viewmodels.commands import (
    CommandProcessor,
    RepairFileStatusCommand,
    StageDiffLineCommand,
    UnstageDiffLineCommand,
)
from src.viewmodels.remote_index_commands import StageFilesCommand


@pytest.fixture
def session(committed_repo):
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as repo:
        repo.open()
        yield repo, Path(committed_repo.path), CommandProcessor(max_undo=10)


def test_stage_exact_versions_together_and_preserve_unrelated_changes(session):
    repo, root, processor = session
    path = root / "hello.txt"
    original = path.read_bytes()
    path.write_bytes(b"selected")
    (root / "second").write_bytes(b"other")
    processor.execute(StageFilesCommand(repo, [path.name, "second"], staged=True))
    assert processor.peek_undo_command().name == "stage 2 files"
    path.write_bytes(b"subsequent edit")
    (root / "external").write_bytes(b"external")
    repo.transport.run(["add", "--", "external"])
    assert processor.undo()
    assert repo.read_file_content(path.name, staged=True).data == original
    assert repo.transport.run(["ls-files"]).stdout == b"external\nhello.txt\n"
    assert processor.redo()
    assert repo.read_file_content(path.name, staged=True).data == b"selected"
    processor.execute(StageFilesCommand(repo, [path.name, "second"], staged=False))
    assert repo.transport.run(["ls-files"]).stdout == b"external\nhello.txt\n"
    assert processor.undo()
    assert repo.read_file_content(path.name, staged=True).data == b"selected"
    assert processor.redo()
    assert repo.transport.run(["ls-files"]).stdout == b"external\nhello.txt\n"
    assert path.read_bytes() == b"subsequent edit"


@pytest.mark.parametrize("undo", [True, False])
def test_external_index_changes_leave_history_available(session, undo):
    repo, root, processor = session
    errors = []
    processor.error_occurred.connect(errors.append)
    file = root / "hello.txt"
    file.write_bytes(b"selected")
    command = StageFilesCommand(repo, [file.name], staged=True)
    processor.execute(command)
    if not undo:
        assert processor.undo()
    file.write_bytes(b"someone else's edit")
    repo.transport.run(["add", "--", file.name])
    if undo:
        assert not processor.undo()
        assert processor.peek_undo_command() is command
    else:
        assert not processor.redo()
        assert processor.peek_redo_command() is command
    assert errors and "index changed" in errors[-1]
    assert repo.read_file_content(file.name, staged=True).data == file.read_bytes()


def test_moved_head_blocks_undo_even_after_refresh(session, make_commit, committed_repo):
    repo, root, processor = session
    file = root / "hello.txt"
    file.write_bytes(b"selected")
    processor.execute(StageFilesCommand(repo, [file.name], staged=True))
    make_commit("external", parents=[committed_repo.repo.head.target])
    repo.refresh()
    assert not processor.undo()
    assert processor.can_undo
    assert repo.read_file_content(file.name, staged=True).data == file.read_bytes()


def test_line_commands_replay_selected_bytes_independent_of_worktree(session):
    repo, root, processor = session
    file = root / "hello.txt"
    original = file.read_bytes()
    selected = original + b"selected\n"
    file.write_bytes(selected + b"other\n")

    def command(staged):
        patch = repo.get_workdir_file_diff_text(file.name, staged=staged)
        line = next(row for row in parse_diff_lines(patch) if row.text == "+selected")
        cls = UnstageDiffLineCommand if staged else StageDiffLineCommand
        return cls(repo, file.name, line, expected_patch=patch)

    processor.execute(command(False))
    assert repo.read_file_content(file.name, staged=True).data == selected
    processor.execute(command(True))
    assert repo.read_file_content(file.name, staged=True).data == original
    file.write_bytes(b"unrelated edit\n")
    for action, expected in (
        (processor.undo, selected), (processor.undo, original),
        (processor.redo, selected), (processor.redo, original),
    ):
        assert action()
        assert repo.read_file_content(file.name, staged=True).data == expected
        assert file.read_bytes() == b"unrelated edit\n"


def test_repair_is_not_undoable(session, committed_repo, make_stale_index):
    repo, _, processor = session
    paths = make_stale_index(committed_repo)
    repo.refresh()
    processor.execute(RepairFileStatusCommand(repo, paths))
    repo.refresh()
    assert not repo.get_raw_status()
    assert not processor.can_undo
