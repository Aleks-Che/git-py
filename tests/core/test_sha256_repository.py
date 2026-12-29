import subprocess

import pytest
from src.core.blame import read_blame
from src.core.exceptions import GitError, RepositoryNotFoundError
from src.core.file_history import read_file_history, read_file_revision
from src.core.models import FileChange, FileStatus
from src.core.operations import add_remote, fetch, list_remotes, push
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository
from src.core.staged_diff import read_staged_snapshot, staged_identity


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args]).decode().strip()


def test_file_history_reads_metadata_in_one_log(repo256, monkeypatch):
    path = repo256 / "a [1].txt"
    for i in range(5):
        path.write_text(str(i))
        git(repo256, "add", "--", path.name)
        git(repo256, "commit", "--author=Автор <author@example.org>", "-m", f"Шаг {i}\nbody")
    head = git(repo256, "rev-parse", "HEAD")
    timestamp = int(git(repo256, "log", "-1", "--format=%at"))
    calls = []
    run = subprocess.run

    def counted(args, *rest, **kwargs):
        calls.append(args)
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "run", counted)
    page = read_file_history(str(repo256), path.name, limit=3)
    assert page.anchor == head and page.next_offset == 3
    assert [r.message for r in page.revisions] == ["Шаг 4", "Шаг 3", "Шаг 2"]
    assert page.revisions[0].timestamp == timestamp
    assert all(r.author == "Автор" for r in page.revisions)
    assert sum("log" in args for args in calls) == 1


def test_sha256_history_and_count_share_detached_tips(repo256):
    for message in ("root", "middle", "tip"):
        git(repo256, "commit", "--allow-empty", "-m", message)
    tip = git(repo256, "rev-parse", "HEAD")
    git(repo256, "reset", "--soft", "HEAD~1")
    manager = RepositoryManager(str(repo256))
    assert manager.count_all_history() == 2
    tips = [tip, tip]
    history = manager.get_all_history(extra_tips=tips)
    assert history[0].sha == tip
    assert manager.count_all_history(extra_tips=tips) == len(history) == 3


def test_sha256_page_and_count_keep_the_same_tips_if_a_ref_moves(repo256, monkeypatch):
    for message in ("root", "initial"):
        git(repo256, "commit", "--allow-empty", "-m", message)
    manager = RepositoryManager(str(repo256))
    expected = manager.head_info()[0]
    original = Sha256Repository.history

    def move_head_after_log(self, tips, limit):
        history = original(self, tips, limit)
        git(repo256, "commit", "--allow-empty", "-m", "racing commit")
        return history

    monkeypatch.setattr(Sha256Repository, "history", move_head_after_log)
    rows, remaining = manager.get_history_window(1)
    assert [row.sha for row in rows] == [expected] and remaining == 1
    assert manager.head_info()[0] != expected


def test_sha256_history_and_refs(repo256, tmp_path_factory):
    mgr = RepositoryManager(str(repo256))
    assert mgr.is_open and not mgr.is_bare
    assert mgr.get_all_history() == [] and mgr.count_all_history() == 0
    path = "line [1].txt"
    (repo256 / path).write_bytes(b"first\n")
    git(repo256, "add", "--", path)
    git(repo256, "commit", "-m", "root")
    root = git(repo256, "rev-parse", "HEAD")
    git(repo256, "tag", "initial")
    git(repo256, "tag", "-a", "release", "-m", "multi\n\nline")
    (repo256 / path).write_bytes(b"second\n")
    git(repo256, "commit", "-am", "second\n\nbody")
    head = mgr.head_commit
    assert head.parents == [root] and len(head.sha) == len(root) == 64
    assert mgr.get_commit(root[:12]).sha == root
    assert mgr.count_all_history() == 2
    assert mgr.get_all_history(max_count=1) == [head]
    assert [c.sha for c in mgr.get_history()] == [head.sha, root]
    assert mgr.branches[0].target_sha == head.sha
    tags = mgr.tags
    assert [t.target_sha for t in tags] == [root, root]
    assert tags[1].is_annotated and tags[1].message.strip() == "multi\n\nline"
    assert mgr.get_commit_changes(root)[0].status == FileStatus.NEW
    assert "+first" in mgr.get_commit_file_diff_text(root, path)
    assert mgr.read_file_content(path, sha=head.sha).data == b"second\n"
    page = read_file_history(str(repo256), path)
    assert [r.sha for r in page.revisions] == [head.sha, root]
    assert read_file_revision(str(repo256), page.revisions[1]).text == "first\n"
    assert read_blame(str(repo256), head.sha, path).hunks[0].sha == head.sha

    linked = tmp_path_factory.mktemp("worktree") / "linked"
    git(repo256, "worktree", "add", "--detach", str(linked), root)
    assert RepositoryManager(str(linked)).head_info() == (root, "HEAD")
    with pytest.raises(RepositoryNotFoundError):
        mgr.open(str(repo256 / "missing"))
    assert mgr.head_info() == (head.sha, "main")
    mgr.close()
    assert not mgr.is_open


def test_sha256_remote_with_matching_format(repo256, tmp_path_factory):
    remote = tmp_path_factory.mktemp("remote")
    git(remote, "init", "--bare", "--object-format=sha256", "-b", "main")
    git(repo256, "commit", "--allow-empty", "-m", "root")
    mgr = RepositoryManager(str(repo256))
    add_remote(mgr, "origin", str(remote))
    assert [r.name for r in list_remotes(mgr)] == ["origin"]
    push(mgr, "origin", "refs/heads/main")
    fetch(mgr)
    git(repo256, "branch", "--set-upstream-to=origin/main", "main")
    branch = next(b for b in mgr.branches if b.is_head)
    assert branch.ahead == branch.behind == 0
    assert branch.upstream_sha == git(remote, "rev-parse", "HEAD")
    assert branch.upstream_ref == "refs/remotes/origin/main"
    # Recent Git versions also fetch the symbolic origin/HEAD alias.
    git(repo256, "remote", "set-head", "origin", "main")
    tracking = next(b for b in mgr.branches if b.is_remote and b.name == "origin/main")
    assert tracking.name == tracking.upstream == "origin/main"
    assert tracking.target_sha == branch.upstream_sha
    bare = RepositoryManager(str(remote))
    assert bare.is_bare and bare.head_commit.sha == mgr.head_commit.sha
    assert bare.get_status() == []


def test_sha256_commit_rename_selects_either_literal_path_only(repo256):
    source, destination = "-old [1].txt", "новый [1].txt"
    neighbours = ("-old 1.txt", "новый 1.txt")
    content = b"keep this long line\nand this second line\noriginal\n"
    (repo256 / source).write_bytes(content)
    for path in neighbours:
        (repo256 / path).write_bytes(b"other file\n")
    git(repo256, "add", ".")
    git(repo256, "commit", "-m", "root")
    git(repo256, "--literal-pathspecs", "mv", "--", source, destination)
    (repo256 / destination).write_bytes(content.replace(b"original", b"edited"))
    for path in neighbours:
        (repo256 / path).write_bytes(b"unrelated edit\n")
    git(repo256, "commit", "-am", "move and edit")
    git(repo256, "config", "diff.renames", "false")
    manager = RepositoryManager(str(repo256))
    changes = manager.get_commit_changes("HEAD")
    assert len(changes) == 3 and FileChange(destination, FileStatus.RENAMED) in changes
    full = manager.get_commit_diff_text("HEAD", context_lines=0)
    assert full.count("diff --git ") == 3 and "unrelated edit" in full
    selected = manager.get_commit_file_diff_text("HEAD", destination, context_lines=0)
    assert selected == manager.get_commit_file_diff_text("HEAD", source, context_lines=0)
    assert selected in full and selected.count("diff --git ") == 1
    assert f"rename from {source}\nrename to {destination}\n" in selected
    assert "-original\n+edited\n" in selected
    assert "unrelated edit" not in selected and "@@ -3 +3 @@" in selected
    assert manager.get_commit_file_diff_text("HEAD", "missing") == ""
    with pytest.raises(GitError):
        manager.get_commit_file_diff_text("HEAD", "\0")


def test_sha256_single_conflict_stage_never_serves_as_index_or_deletion(repo256):
    (repo256 / "file").write_bytes(b"committed\n")
    git(repo256, "add", "file")
    git(repo256, "commit", "-m", "root")
    oid = git(repo256, "rev-parse", "HEAD:file")
    # One remaining side of an unmerged entry still has no stage zero.
    subprocess.run(
        ["git", "update-index", "--index-info"], cwd=repo256, check=True,
        input=f"0 {'0' * 64}\tfile\n100644 {oid} 2\tfile\n".encode(),
    )
    manager = RepositoryManager(str(repo256))
    with pytest.raises(GitError, match="conflict"):
        manager.read_file_content("file", staged=True)
    assert git(repo256, "ls-files", "-u") == f"100644 {oid} 2\tfile"


def test_staged_ai_snapshot_uses_only_index_and_tracks_head(repo256):
    root = str(repo256)
    with pytest.raises(GitError, match="Stage some changes"):
        read_staged_snapshot(root, 1000)
    original = "one\ntwo\nthree\nfour\n"
    (repo256 / "old.txt").write_bytes(original.encode())
    (repo256 / "deleted.txt").write_bytes(b"deleted secret\n")
    git(repo256, "add", ".")
    assert read_staged_snapshot(root, 2000).branch == "main"  # unborn branch
    git(repo256, "commit", "-m", "root")
    git(repo256, "mv", "old.txt", "new [1].txt")
    git(repo256, "rm", "deleted.txt")
    name = repo256 / "new [1].txt"
    name.write_bytes(original.replace("four", "changed").encode())
    (repo256 / "icon.svg").write_bytes(b"<svg>image body</svg>")
    (repo256 / "blob.unknown").write_bytes(b"binary\x00body")
    (repo256 / "large.txt").write_bytes(b"large patch\n" * 1000)
    git(repo256, "add", ".")
    git(repo256, "config", "diff.renames", "false")
    before = staged_identity(root)
    name.write_bytes(b"unstaged secret\n")
    index = repo256 / ".git" / "index"
    index_bytes = index.read_bytes()
    snapshot = read_staged_snapshot(root, 1000)
    assert snapshot.identity == before
    assert index.read_bytes() == index_bytes
    assert 'Moved: "old.txt" -> "new [1].txt" (content changed)' in snapshot.diff
    assert "+changed" in snapshot.diff
    assert 'Deleted: "deleted.txt"' in snapshot.diff
    assert 'Added: "blob.unknown"' in snapshot.diff and 'Added: "icon.svg"' in snapshot.diff
    assert "Patch omitted: context size limit" in snapshot.diff and len(snapshot.diff) <= 1000
    assert all(s not in snapshot.diff for s in ("secret", "<svg>", "Binary files", "+large patch"))
    git(repo256, "switch", "-c", "same-tip")
    assert staged_identity(root) != before
    git(repo256, "switch", "main")
    assert staged_identity(root) == before
    git(repo256, "add", "--", name.name)
    assert staged_identity(root) != before


def test_staged_ai_snapshot_rejects_conflict(repo256):
    path = repo256 / "file"
    path.write_bytes(b"base\n")
    git(repo256, "add", "file")
    git(repo256, "commit", "-m", "root")
    git(repo256, "switch", "-c", "topic")
    path.write_bytes(b"on topic\n")
    git(repo256, "commit", "-am", "topic")
    git(repo256, "switch", "main")
    path.write_bytes(b"on main\n")
    git(repo256, "commit", "-am", "main")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo256, "merge", "topic")
    with pytest.raises(GitError, match="Resolve staged conflicts"):
        staged_identity(str(repo256))
    with pytest.raises(GitError, match="Resolve staged conflicts"):
        read_staged_snapshot(str(repo256), 1000)
