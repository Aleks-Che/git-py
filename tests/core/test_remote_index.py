"""Index mutations through local Git and the exact SSH invocation on an isolated repo."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from src.core.diff_parser import filter_staged_diff_lines, parse_diff_lines
from src.core.exceptions import GitError
from src.core.remote import operations as ops
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


@pytest.fixture(params=["sha1", "sha256"])
def repository(tmp_path, request):
    root = tmp_path / "Проект 'index'"
    root.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=Tester", "-c", "user.email=t@example.org",
             "-c", "commit.gpgsign=false", *args],
            capture_output=True, check=True,
        ).stdout

    git("init", "--initial-branch=main", f"--object-format={request.param}")
    git("config", "core.autocrlf", "false")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        yield root, git, repo


def _line(repo, path, text, *, staged=False):
    patch = repo.get_workdir_file_diff_text(path, staged=staged)
    return next(line for line in parse_diff_lines(patch) if line.text == text)


def test_stage_unborn_literal_paths_and_batch_history(repository):
    root, git, repo = repository
    names = ["-filename", "Код [1].txt", "folder/'$(echo)'"]
    (root / "folder").mkdir()
    (root / "Код 1.txt").write_bytes(b"not selected")
    for item in names:
        (root / item).write_bytes(b"\0binary\xff")
    repo.open()
    change = ops.stage_files(repo, names + names)
    assert all(value is None for value in change.before.values())
    assert set(git("ls-files", "-z").split(b"\0")[:-1]) == {item.encode() for item in names}
    staged = git("ls-files", "--stage", "-z")
    change.restore(repo, undo=True)
    assert not git("ls-files")
    (root / names[0]).write_bytes(b"not the staged version")
    change.restore(repo, undo=False)
    assert git("ls-files", "--stage", "-z") == staged
    reverse = ops.unstage_files(repo, names)
    assert not git("ls-files")
    reverse.restore(repo, undo=True)
    assert git("ls-files", "--stage", "-z") == staged
    assert (root / names[0]).read_bytes() == b"not the staged version"


def test_stage_modified_deleted_and_new_together(repository):
    root, git, repo = repository
    (root / "edit").write_bytes(b"base")
    (root / "drop").write_bytes(b"kept")
    git("add", ".")
    git("commit", "-m", "root")
    initial = git("ls-files", "--stage", "-z")
    (root / "edit").write_bytes(b"staged")
    git("add", "edit")
    before = git("ls-files", "--stage", "-z")
    (root / "edit").write_bytes(b"working")
    (root / "drop").unlink()
    (root / "new").write_bytes(b"added")
    paths = ["edit", "drop", "new"]
    repo.open()
    change = ops.stage_files(repo, paths)
    assert git("ls-files") == b"edit\nnew\n"
    assert git("show", ":edit") == b"working"
    after = git("ls-files", "--stage", "-z")
    change.restore(repo, undo=True)
    assert git("ls-files", "--stage", "-z") == before
    change.restore(repo, undo=False)
    unstage = ops.unstage_files(repo, paths)
    assert git("ls-files", "--stage", "-z") == initial
    unstage.restore(repo, undo=True)
    assert git("ls-files", "--stage", "-z") == after
    assert not (root / "drop").exists()
    assert (root / "new").read_bytes() == b"added"


def test_stage_line_preserves_crlf_and_unstage_respects_index(repository, monkeypatch):
    root, git, repo = repository
    name = "Код [а] ' &.txt"
    file = root / name
    file.write_bytes(b"first\r\nold\r\nlast")
    git("add", ".")
    git("commit", "-m", "root")
    file.write_bytes(b"first\r\nmid\r\nlast")
    git("add", ".")
    file.write_bytes(b"first\r\nnew\r\nlast")
    repo.open()
    applied = []
    original = repo.transport.run_guarded

    def record(args, **kw):
        if "apply" in args:
            assert "--cached" in args and kw.get("stdin_bytes")
            applied.append(kw["stdin_bytes"])
        return original(args, **kw)

    monkeypatch.setattr(repo.transport, "run_guarded", record)
    remove = ops.stage_diff_line(repo, name, _line(repo, name, "-mid"))
    assert git("show", ":" + name) == b"first\r\nlast"
    add = ops.stage_diff_line(repo, name, _line(repo, name, "+new"))
    assert git("show", ":" + name) == file.read_bytes()
    restore = ops.unstage_diff_line(repo, name, _line(repo, name, "-old", staged=True))
    assert git("show", ":" + name) == b"first\r\nold\r\nnew\r\nlast"
    ops.unstage_diff_line(repo, name, _line(repo, name, "+new", staged=True))
    assert git("show", ":" + name) == git("show", "HEAD:" + name)
    assert len(applied) == 4
    assert file.read_bytes() == b"first\r\nnew\r\nlast"
    assert remove.after == add.before and add.after == restore.before


def test_repeated_line_and_missing_final_newline(repository):
    root, git, repo = repository
    name = "text"
    file = root / name
    file.write_bytes(b"first\nsame\nmiddle\nsame\n")
    git("add", ".")
    git("commit", "-m", "root")
    file.write_bytes(b"first\nsame\nmiddle\nextra\nsame\nend")
    repo.open()
    add = ops.stage_diff_line(repo, name, _line(repo, name, "+end"))
    assert git("show", ":text") == b"first\nsame\nmiddle\nsame\nend"
    add.restore(repo, undo=True)
    ops.stage_diff_line(repo, name, _line(repo, name, "+extra"))
    assert git("show", ":text") == b"first\nsame\nmiddle\nextra\nsame\n"


def test_head_relative_rows_follow_local_click_order_and_filtered_positions(committed_repo):
    root = Path(committed_repo.path)
    file = root / "hello.txt"
    initial = file.read_bytes()
    file.write_bytes(initial + b"1\n2\n3\n4\n5\n")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        original = repo.get_workdir_file_diff_text(file.name)
        expected = initial
        for value in ("5", "1", "2", "4", "3"):
            staged = repo.get_workdir_file_diff_text(file.name, staged=True)
            visible, _ = filter_staged_diff_lines(original, staged)
            source = visible if value in ("2", "4") else original
            line = next(row for row in parse_diff_lines(source) if row.text == "+" + value)
            ops.stage_diff_line(repo, file.name, line)
            expected += value.encode() + b"\n"
            assert repo.read_file_content(file.name, staged=True).data == expected


def test_refuse_intent_to_add_and_missing_saved_blobs(committed_repo):
    root = Path(committed_repo.path)
    (root / "intent").write_bytes(b"content")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.transport.run(["add", "--intent-to-add", "intent"])
        repo.open()
        with pytest.raises(GitError, match="intent-to-add"):
            ops.stage_file(repo, "intent")
        (root / "intent").unlink()
        with pytest.raises(GitError, match="intent-to-add"):
            ops.snapshot_index_entry(repo, "intent")
        (root / "empty").write_bytes(b"")
        repo.transport.run(["add", "--", "empty"])
        assert ops.snapshot_index_entry(repo, "empty")
        before = ops.snapshot_index_entry(repo, "hello.txt")
        with pytest.raises(GitError, match="no longer available"):
            ops.restore_index_entry(repo, "hello.txt", ("f" * 40, 0o100644))
        assert ops.snapshot_index_entry(repo, "hello.txt") == before
        assert repo.transport.run(["diff", "--cached", "--name-only"]).stdout == b"empty\n"


@pytest.mark.parametrize("old,new,click", [(b"", b"x\n", "+x"), (b"x\n", b"", "-x")])
def test_empty_file_boundary(tmp_git_repo, make_commit, old, new, click):
    make_commit("root", {"empty": old.decode()})
    file = tmp_git_repo / "empty"
    file.write_bytes(new)
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        repo.open()
        original = repo.read_file_content(file.name, staged=True).data
        ops.stage_diff_line(repo, file.name, _line(repo, file.name, click))
        assert repo.read_file_content(file.name, staged=True).data == new
        ops.unstage_diff_line(repo, file.name, _line(repo, file.name, click, staged=True))
        assert repo.read_file_content(file.name, staged=True).data == original


def test_stale_preview_and_invalid_rows_do_not_modify_index(committed_repo):
    file = Path(committed_repo.path) / "hello.txt"
    file.write_bytes(b"head\nnext\n")
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as repo:
        repo.open()
        before = ops.snapshot_index_entry(repo, file.name)
        patch = repo.get_workdir_file_diff_text(file.name)
        line = _line(repo, file.name, "+head")
        file.write_bytes(b"head\nchanged\n")
        with pytest.raises(GitError, match="diff changed"):
            ops.stage_diff_line(repo, file.name, line, expected_patch=patch)
        with pytest.raises(GitError):
            ops.stage_diff_line(repo, file.name, parse_diff_lines(patch)[0])
        file.write_bytes(b"deleted\n")
        with pytest.raises(GitError, match="diff changed"):
            ops.stage_diff_line(repo, file.name, line)
        assert ops.snapshot_index_entry(repo, file.name) == before


def test_invalid_selection_rejected_as_a_whole(tmp_git_repo, make_commit):
    make_commit("root", {"tracked": "text\n"})
    (tmp_git_repo / "tracked").write_bytes(b"change\n")
    (tmp_git_repo / "only-in-worktree").write_bytes(b"data")
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        repo.open()
        before = ops.snapshot_index_entry(repo, "tracked")
        for path in ("", "missing", ".", "../file", ".git/config", "/home/user", "tracked/sub"):
            with pytest.raises(GitError):
                ops.stage_files(repo, ["tracked", path])
        with pytest.raises(GitError):
            ops.snapshot_index_entry(repo, "tracked/sub")
        assert ops.snapshot_index_entry(repo, "tracked") == before


def test_snapshot_rejects_special_index_modes_and_directory_conflicts(committed_repo):
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as repo:
        repo.open()
        blob, _ = ops.snapshot_index_entry(repo, "hello.txt")
        for mode, oid, path in (
            ("160000", repo.head_info()[0], "submodule"),
            ("120000", blob, "link"),
            ("100755", blob, "folder/executable"),
        ):
            repo.transport.run(["update-index", "--add", "--cacheinfo", mode, oid, path])
        repo.transport.run(["update-index", "--skip-worktree", "hello.txt"])
        for path in ("submodule", "submodule/file", "link", "folder", "hello.txt"):
            with pytest.raises(GitError):
                ops.snapshot_index_entry(repo, path)
        assert ops.snapshot_index_entry(repo, "folder/executable") == (blob, 0o100755)


def test_repair_clears_stale_size_preserves_partial_index_and_refuses_edits(
    committed_repo, make_stale_index,
):
    paths = make_stale_index(committed_repo)
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"staged")
    committed_repo.repo.index.add("hello.txt")
    committed_repo.repo.index.write()
    (root / "hello.txt").write_bytes(b"additional changes")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        entries = ops.snapshot_index_entries(repo, [*paths, "hello.txt"])
        assert set(paths) <= repo.get_raw_status().keys()
        with pytest.raises(GitError, match="real unstaged"):
            ops.repair_file_status(repo, [*paths, "hello.txt"])
        ops.repair_file_status(repo, paths)
        repo.refresh()
        assert set(repo.get_raw_status()) == {"hello.txt"}
        assert ops.snapshot_index_entries(repo, entries) == entries
        assert (root / "hello.txt").read_bytes() == b"additional changes"


def test_ssh_patch_and_restore_with_special_path(committed_repo, ssh_shell):
    root = Path(committed_repo.path)
    path = "Пример '$(touch UNEXPECTED)' [1].txt"
    (root / path).write_bytes(b"base\n")
    transport = LocalTransport(root)
    transport.run(["add", "--", path])
    transport.run(["-c", "user.name=T", "-c", "user.email=t@example.org", "-c",
                   "commit.gpgsign=false", "commit", "-m", "path"])
    (root / path).write_bytes(b"base\nselected\nignored\n")
    ssh = SshTransport(SshTarget("example.invalid"), str(root), control_master=False)
    with RemoteRepositoryManager(ssh) as repo:
        repo.open()
        change = ops.stage_diff_line(repo, path, _line(repo, path, "+selected"))
        assert repo.read_file_content(path, staged=True).data == b"base\nselected\n"
        change.restore(repo, undo=True)
        assert repo.read_file_content(path, staged=True).data == b"base\n"
        assert not (root / "UNEXPECTED").exists()
        assert any("apply" in command and "--cached" in command for command in ssh_shell)
        assert all("+selected" not in command for command in ssh_shell)
