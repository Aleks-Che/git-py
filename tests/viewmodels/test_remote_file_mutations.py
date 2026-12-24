"""Shared history contracts and stale-action guards on an SSH checkout."""
from __future__ import annotations

from pathlib import Path

import pytest
from src.core.exceptions import GitError
from src.core.remote.file_operations import ignore_pattern, review_delete, review_discard
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import LocalTransport
from src.viewmodels.commands import (
    CommandProcessor,
    DiscardChangesCommand,
    DiscardFileCommand,
    IgnoreCommand,
    StopTrackingCommand,
)
from src.viewmodels.remote_file_commands import DeleteFileCommand, RemoteSaveFileCommand


@pytest.fixture
def checkout(committed_repo):
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as repo:
        repo.open()
        yield repo, CommandProcessor(), Path(repo.path) / "hello.txt"


@pytest.mark.parametrize("kind", ["save", "delete", "discard", "discard_all"])
def test_remote_file_history_preserves_external_changes(checkout, kind):
    repo, processor, file = checkout
    errors = []
    processor.error_occurred.connect(errors.append)
    original = file.read_bytes()
    file.write_bytes(b"edited")
    if kind == "save":
        command = RemoteSaveFileCommand(repo, file.name, b"edited", b"saved")
        result = b"saved"
    elif kind == "delete":
        command = DeleteFileCommand(repo, file.name, reviewed=review_delete(repo, file.name))
        result = None
    elif kind == "discard":
        command = DiscardFileCommand(repo, file.name, reviewed=review_discard(repo, file.name))
        result = original
    else:
        command = DiscardChangesCommand(repo)
        result = original

    def assert_result():
        assert (file.read_bytes() if file.exists() else None) == result

    processor.execute(command)
    assert_result()
    assert processor.peek_undo_command() is command
    file.write_bytes(b"changed externally")
    assert not processor.undo() and errors
    assert processor.peek_undo_command() is command
    assert file.read_bytes() == b"changed externally"
    if result is None:
        file.unlink()
    else:
        file.write_bytes(result)
    assert processor.undo() and file.read_bytes() == b"edited"
    file.write_bytes(b"changed again")
    assert not processor.redo()
    assert file.read_bytes() == b"changed again" and processor.peek_redo_command() is command
    file.write_bytes(b"edited")
    assert processor.redo()
    assert_result()
    assert repo.transport.run(["show", ":hello.txt"]).stdout == original


def test_ignore_and_tracking_undo_redo_and_reject_index_replacement(checkout):
    repo, processor, file = checkout
    ignored = file.with_name(".gitignore")
    original = file.read_bytes()
    processor.execute(IgnoreCommand(repo, ignore_pattern(file.name)))
    assert ignored.read_bytes() == b"/hello.txt\n"
    tracking = StopTrackingCommand(repo, [file.name])
    processor.execute(tracking)
    assert not repo.transport.run(["ls-files"]).stdout
    file.write_bytes(b"another working copy")
    assert processor.undo()
    assert repo.transport.run(["show", ":hello.txt"]).stdout == original
    assert file.read_bytes() == b"another working copy"
    assert processor.undo() and not ignored.exists()
    assert processor.redo() and ignored.is_file()
    assert processor.redo()
    repo.transport.run(["add", "--force", file.name])
    assert not processor.undo() and processor.peek_undo_command() is tracking
    assert repo.transport.run(["show", ":hello.txt"]).stdout == b"another working copy"


def test_rejected_confirmation_does_not_change_history_or_index(checkout):
    repo, processor, file = checkout
    file.write_bytes(b"draft")
    review = review_discard(repo, file.name)
    command = DiscardFileCommand(repo, file.name, reviewed=review)
    repo.transport.run(["add", file.name])
    with pytest.raises(GitError, match="index"):
        processor.execute(command)
    assert not processor.can_undo and not processor.can_redo
    assert file.read_bytes() == b"draft"
    assert repo.transport.run(["show", ":hello.txt"]).stdout == b"draft"


def test_switch_to_same_head_on_another_branch_refuses_undo(checkout):
    repo, processor, file = checkout
    command = DeleteFileCommand(repo, file.name)
    processor.execute(command)
    repo.transport.run(["checkout", "-b", "other"])
    repo.refresh()
    assert not processor.undo()
    assert processor.peek_undo_command() is command and not file.exists()
