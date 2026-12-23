"""A successful selection is a single history entry, even across hunks."""
from pathlib import Path

import pytest
from src.core.diff_parser import DiffLineType, parse_diff_lines
from src.core.exceptions import GitError
from src.core.partial_patch import read_selection_diff
from src.viewmodels.commands import CommandProcessor
from src.viewmodels.selection_commands import (
    DiscardSelectionCommand,
    StageSelectionCommand,
    UnstageSelectionCommand,
)

_PATH = "hello.txt"
_ORIGINAL = b"start\r\n" + b"gap\r\n" * 10 + b"end"
_MODIFIED = b"changed\r\n" + b"gap\r\n" * 10 + b"tail"


def _stage(manager, data):
    repo = manager.repo
    (Path(repo.workdir) / _PATH).write_bytes(data)
    repo.index.add(_PATH)
    repo.index.write()


def _data(manager):
    repo = manager.repo
    return repo[repo.index[_PATH].id].data, (Path(repo.workdir) / _PATH).read_bytes()


def _command(manager, cls, limit=None):
    repo = manager.repo
    _stage(manager, _ORIGINAL)
    sig = repo.head.peel().author
    repo.create_commit("HEAD", sig, sig, "base", repo.index.write_tree(), [repo.head.target])
    staged = cls is UnstageSelectionCommand
    if staged:
        _stage(manager, _MODIFIED)
    target = Path(repo.workdir) / _PATH
    target.write_bytes(b"other edits" if staged else _MODIFIED)
    text, snapshot = read_selection_diff(manager.path, _PATH, staged)
    assert snapshot is not None
    rows = parse_diff_lines(text)
    assert sum(r.line_type == DiffLineType.HUNK for r in rows) == 2
    changes = [r for r in rows if r.line_type in (DiffLineType.ADDITION, DiffLineType.DELETION)]
    if limit is None:
        limit = len(_MODIFIED)
    command = cls(manager, snapshot, changes, max_backup_bytes=limit)
    changes.clear()  # A subsequent widget selection cannot change a queued command.
    return command


@pytest.mark.parametrize(("cls", "after"), [
    (StageSelectionCommand, (_MODIFIED, _MODIFIED)),
    (UnstageSelectionCommand, (_ORIGINAL, b"other edits")),
    (DiscardSelectionCommand, (_ORIGINAL, _ORIGINAL)),
])
def test_one_history_entry_exact_undo_and_redo(qapp, committed_repo, cls, after):
    mgr = committed_repo
    proc = CommandProcessor()
    cmd = _command(mgr, cls)
    before = _data(mgr)
    proc.execute(cmd)
    assert proc.peek_undo_command() is cmd
    assert _data(mgr) == after
    assert proc.undo()
    assert _data(mgr) == before
    assert proc.peek_undo_command() is None
    assert proc.redo()
    assert _data(mgr) == after
    assert proc.peek_redo_command() is None


@pytest.mark.parametrize("cls", [
    StageSelectionCommand, UnstageSelectionCommand, DiscardSelectionCommand,
])
@pytest.mark.parametrize("redo", [False, True])
def test_history_does_not_overwrite_new_edits(qapp, committed_repo, cls, redo):
    mgr = committed_repo
    proc = CommandProcessor()
    errors = []
    proc.error_occurred.connect(errors.append)
    cmd = _command(mgr, cls)
    proc.execute(cmd)
    if redo:
        assert proc.undo()
    target = Path(mgr.path) / _PATH
    if cls is DiscardSelectionCommand:
        target.write_bytes(b"another program changed this file")
    else:
        working = target.read_bytes()
        _stage(mgr, b"independently staged")
        target.write_bytes(working)
    external = _data(mgr)
    assert not (proc.redo() if redo else proc.undo())
    assert _data(mgr) == external
    assert (proc.peek_redo_command() if redo else proc.peek_undo_command()) is cmd
    assert len(errors) == 1


def test_discard_limit_checked_before_history_changes(qapp, committed_repo):
    mgr = committed_repo
    proc = CommandProcessor()
    cmd = _command(mgr, DiscardSelectionCommand, limit=len(_MODIFIED) - 1)
    with pytest.raises(GitError, match="limit"):
        proc.execute(cmd)
    assert proc.peek_undo_command() is None
    assert _data(mgr) == (_ORIGINAL, _MODIFIED)
