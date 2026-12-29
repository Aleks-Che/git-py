import pytest
from src.core.exceptions import DirtyWorkTreeError
from src.core.repository import RepositoryManager
from src.viewmodels.commands import (
    CheckoutCommand,
    CheckoutCommitCommand,
    CommandProcessor,
    CommitCommand,
    CreateBranchCommand,
)
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel


@pytest.mark.parametrize("interactive_history", ["sha256"], indirect=True)
@pytest.mark.parametrize("detached", [False, True])
def test_sha256_checkout_protects_ignored_files_and_history(interactive_history, detached):
    root, git = interactive_history
    before = git("rev-parse", "HEAD")
    git("switch", "-qc", "target")
    path = root / "collision"
    path.write_bytes(b"target\n")
    git("add", "collision")
    git("commit", "-qm", "add collision")
    target = git("rev-parse", "HEAD")
    git("switch", "-q", "--detach", before)
    (root / ".gitignore").write_bytes(b"collision\nother\n")
    path.write_bytes(b"local only\n")
    other = root / "other"
    other.write_bytes(b"keep me\n")
    manager = RepositoryManager(str(root))
    try:
        proc = CommandProcessor()
        cmd = CheckoutCommitCommand(manager, target) if detached else CheckoutCommand(
            manager, "target",
        )
        with pytest.raises(DirtyWorkTreeError):
            proc.execute(cmd)
        assert path.read_bytes() == b"local only\n" and not proc.can_undo
        path.rename(root / "local")
        proc.execute(cmd)
        assert manager.head_info() == (target, "HEAD" if detached else "target")
        path.write_bytes(b"new local content\n")
        assert not proc.undo() and proc.can_undo
        assert path.read_bytes() == b"new local content\n"
        path.write_bytes(b"target\n")
        assert proc.undo()
        assert manager.head_info() == (before, "HEAD")
        path.write_bytes(b"local again\n")
        assert not proc.redo() and proc.can_redo
        assert path.read_bytes() == b"local again\n"
        path.unlink()
        assert proc.redo()
        assert manager.head_info() == (target, "HEAD" if detached else "target")
        assert other.read_bytes() == b"keep me\n"
        assert (root / "local").read_bytes() == b"local only\n"
    finally:
        manager.close()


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
