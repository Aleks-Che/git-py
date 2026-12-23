from src.core.repository import RepositoryManager
from src.viewmodels.commands import (
    CheckoutCommand,
    CommandProcessor,
    CommitCommand,
    CreateBranchCommand,
)
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel


def test_sha256_stage_commit_branch_and_undo(repo256, qapp):
    mgr = RepositoryManager(str(repo256))
    panel = CommitPanelViewModel()
    panel.set_repository(mgr)
    path = "tr[ack].txt"
    (repo256 / path).write_bytes(b"first\n")
    panel.stage_file(path)
    assert path in panel.staged_files()
    panel.unstage_file(path)
    assert path not in panel.staged_files()
    panel.stage_file(path)
    processor = CommandProcessor()
    processor.execute(CommitCommand(mgr, "root"))
    root = mgr.head_commit.sha
    processor.execute(CreateBranchCommand(mgr, "topic"))
    processor.execute(CheckoutCommand(mgr, "topic"))
    assert mgr.head_info() == (root, "topic")
    (repo256 / path).write_bytes(b"second\n")
    panel.stage_file(path)
    processor.execute(CommitCommand(mgr, "second"))
    assert mgr.head_commit.parents == [root]
    processor.undo()
    assert mgr.head_info() == (root, "topic")
    assert mgr.read_file_content(path, staged=True).data == b"second\n"
    processor.redo()
    assert mgr.head_commit.parents == [root]
