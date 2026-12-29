"""History preserves exact .gitignore bytes, existence and concurrent changes."""
from pathlib import Path

import pytest
from src.viewmodels.commands import CommandProcessor, IgnoreCommand


@pytest.mark.parametrize("original", [None, b"", b"*.log", b"*.old\n*.log\r\n"])
def test_ignore_round_trip_and_duplicate_preserves_redo(committed_repo, qapp, original):
    path = Path(committed_repo.path) / ".gitignore"
    if original is not None:
        path.write_bytes(original)
    history = CommandProcessor(max_undo=10)
    command = IgnoreCommand(committed_repo, "*.tmp")
    history.execute(command)
    written = path.read_bytes()
    assert written.startswith(original or b"")
    assert written.splitlines()[-1] == b"*.tmp"
    history.execute(IgnoreCommand(committed_repo, "*.tmp"))
    assert history.peek_undo_command() is command
    assert history.undo()
    assert (path.read_bytes() if path.exists() else None) == original
    assert not history.can_undo
    if original:
        history.execute(IgnoreCommand(committed_repo, "*.log"))
        assert not history.can_undo
        assert history.peek_redo_command() is command
    assert history.redo()
    assert path.read_bytes() == written


@pytest.mark.parametrize("redo", [False, True])
def test_ignore_rejects_an_external_edit(committed_repo, qapp, redo):
    path = Path(committed_repo.path) / ".gitignore"
    history = CommandProcessor(max_undo=10)
    command = IgnoreCommand(committed_repo, "*.tmp")
    history.execute(command)
    if redo:
        assert history.undo()
    path.write_bytes(b"external\n*.tmp\n")
    errors = []
    history.error_occurred.connect(errors.append)
    if redo:
        assert not history.redo()
        assert history.peek_redo_command() is command
    else:
        assert not history.undo()
        assert history.peek_undo_command() is command
    assert errors and path.read_bytes() == b"external\n*.tmp\n"
