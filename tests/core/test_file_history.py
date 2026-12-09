from pathlib import Path

import pygit2
import pytest
from src.core.blame import read_blame
from src.core.exceptions import GitError
from src.core.file_history import read_file_history, read_file_revision


def commit_index(repo, message):
    repo.index.write()
    sig = pygit2.Signature("Автор", "author@example.com", 1700000000, 0)
    parents = [] if repo.head_is_unborn else [repo.head.target]
    return str(repo.create_commit("HEAD", sig, sig, message, repo.index.write_tree(), parents))


@pytest.fixture
def renamed_file(tmp_git_repo):
    repo = pygit2.Repository(str(tmp_git_repo))
    old, new = "старое имя [1].txt", "new name [1].txt"
    (tmp_git_repo / old).write_bytes(b"one\ntwo\nthree\n")
    repo.index.add(old)
    added = commit_index(repo, "Add")
    (tmp_git_repo / old).rename(tmp_git_repo / new)
    repo.index.remove(old)
    repo.index.add(new)
    renamed = commit_index(repo, "Rename")
    (tmp_git_repo / new).write_bytes(b"one\nchanged\nthree\n")
    repo.index.add(new)
    edited = commit_index(repo, "Edit")
    (tmp_git_repo / new).unlink()
    repo.index.remove(new)
    deleted = commit_index(repo, "Delete")
    repo.free()
    return str(tmp_git_repo), old, new, [deleted, edited, renamed, added]


def test_follow_rename_across_pages_and_deleted_file(renamed_file):
    path, old, new, shas = renamed_file
    first = read_file_history(path, new, limit=2)
    assert [r.sha for r in first.revisions] == shas[:2]
    second = read_file_history(path, new, first.anchor, offset=first.next_offset, limit=2)
    assert [r.sha for r in second.revisions] == shas[2:]
    assert second.next_offset is None
    assert [r.path for r in second.revisions] == [new, old]
    assert second.revisions[0].old_path == old
    assert not read_file_revision(path, first.revisions[0]).can_blame
    root = read_file_revision(path, second.revisions[-1])
    assert root.text == "one\ntwo\nthree\n"
    assert "+one" in root.diff
    rename = read_file_revision(path, second.revisions[0])
    assert "rename from" in rename.diff


def test_blame_follows_old_path_and_ignores_worktree(renamed_file):
    path, old, new, shas = renamed_file
    (Path(path) / new).write_text("uncommitted")
    result = read_blame(path, shas[1], new)
    assert result.lines == ("one", "changed", "three")
    assert [h.sha for h in result.hunks] == [shas[3], shas[1], shas[3]]
    assert [h.path for h in result.hunks] == [old, new, old]
    assert [h.start for h in result.hunks] == [1, 2, 3]


def test_literal_paths_and_fixed_anchor(tmp_git_repo, make_commit):
    a = make_commit("one", {"a/same.txt": "A", "b/same.txt": "B", "[x].txt": "X"})
    b = make_commit("two", {"b/same.txt": "BB", "x.txt": "XX"}, [a])
    assert [r.sha for r in read_file_history(str(tmp_git_repo), "a/same.txt").revisions] == [str(a)]
    assert [r.sha for r in read_file_history(str(tmp_git_repo), "[x].txt").revisions] == [str(a)]
    assert read_file_history(str(tmp_git_repo), "b/same.txt", str(a)).anchor == str(a)
    assert read_file_history(str(tmp_git_repo), "b/same.txt").anchor == str(b)


def test_binary_empty_and_limits(tmp_git_repo):
    repo = pygit2.Repository(str(tmp_git_repo))
    for name, data in {"binary": b"a\0b", "empty": b"", "text": b"1\n2"}.items():
        (tmp_git_repo / name).write_bytes(data)
        repo.index.add(name)
    sha = commit_index(repo, "files")
    row = read_file_history(str(tmp_git_repo), "binary").revisions[0]
    assert not read_file_revision(str(tmp_git_repo), row).can_blame
    with pytest.raises(GitError, match="binary"):
        read_blame(str(tmp_git_repo), sha, "binary")
    assert not read_blame(str(tmp_git_repo), sha, "empty").lines
    with pytest.raises(GitError, match="limit"):
        read_blame(str(tmp_git_repo), sha, "text", max_lines=1)
    with pytest.raises(GitError, match="limit"):
        read_file_revision(str(tmp_git_repo), row, max_bytes=1)


def test_unborn_and_invalid_paths(tmp_git_repo):
    assert not read_file_history(str(tmp_git_repo), "missing").revisions
    for path in ("../escape", "/absolute", "C:/absolute", "", "a\0b"):
        with pytest.raises(GitError):
            read_file_history(str(tmp_git_repo), path)


def test_reads_preserve_index_head_and_worktree(committed_repo):
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"staged\n")
    committed_repo.repo.index.add("hello.txt")
    committed_repo.repo.index.write()
    (root / "hello.txt").write_bytes(b"unstaged\n")
    index = Path(committed_repo.repo.path) / "index"
    before = (index.read_bytes(), committed_repo.repo.head.target,
              (root / "hello.txt").read_bytes())
    row = read_file_history(str(root), "hello.txt").revisions[0]
    read_file_revision(str(root), row)
    read_blame(str(root), row.sha, row.path)
    assert before == (index.read_bytes(), committed_repo.repo.head.target,
                      (root / "hello.txt").read_bytes())


def test_merge_preview_uses_first_parent_and_blame_uses_both(tmp_git_repo):
    repo = pygit2.Repository(str(tmp_git_repo))
    sig = pygit2.Signature("tester", "t@example.com", 1700000000, 0)

    def make(text, parents):
        tree = repo.TreeBuilder()
        tree.insert("file", repo.create_blob(text), 0o100644)
        return repo.create_commit(None, sig, sig, text, tree.write(), parents)

    root = make("base\nkeep\n", [])
    main = make("main\nkeep\n", [root])
    side = make("base\nside\n", [root])
    merge = make("main\nside\n", [main, side])
    repo.create_reference("refs/heads/main", merge)
    repo.checkout_head()
    history = read_file_history(str(tmp_git_repo), "file")
    row = history.revisions[0]
    assert row.sha == str(merge)
    preview = read_file_revision(str(tmp_git_repo), row)
    assert "-keep\n+side" in preview.diff
    assert "-base" not in preview.diff
    blame = read_blame(str(tmp_git_repo), row.sha, row.path)
    assert [h.sha for h in blame.hunks] == [str(main), str(side)]


def test_linked_worktree_and_foreign_git_environment(linked_worktree, monkeypatch, tmp_path):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.setenv(key, str(tmp_path / "does-not-exist"))
    rows = read_file_history(linked_worktree.path, "hello.txt").revisions
    assert len(rows) == 2
    assert read_blame(linked_worktree.path, rows[-1].sha, "hello.txt").lines == ("hello",)


def test_history_errors_are_domain_errors(committed_repo, monkeypatch):
    import subprocess

    from src.core import file_history
    from src.core.exceptions import GitNotInstalledError

    def missing(*a, **k):
        raise FileNotFoundError()

    monkeypatch.setattr(file_history.subprocess, "run", missing)
    with pytest.raises(GitNotInstalledError):
        read_file_history(committed_repo.path, "hello.txt")

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("git", 60)

    monkeypatch.setattr(file_history.subprocess, "run", timeout)
    with pytest.raises(GitError, match="timed out"):
        read_file_history(committed_repo.path, "hello.txt")
