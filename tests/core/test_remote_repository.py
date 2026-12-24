"""Verify the remote read API against real local Git and RepositoryManager."""
from __future__ import annotations

import os
import subprocess
from dataclasses import replace

import pygit2
import pytest
from src.core.exceptions import GitError, InvalidRefError, RepositoryNotFoundError
from src.core.models import FileChange, FileStatus, RemoteInfo
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import LocalTransport
from src.core.repository import RepositoryManager


def _git(root, *args, conflict=False):
    p = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=Тестер", "-c", "user.email=t@dev.invalid",
         "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false",
         "-c", f"core.hooksPath={os.devnull}", *args],
        capture_output=True, timeout=15,
        env=os.environ | {"GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file"},
    )
    assert p.returncode == (1 if conflict else 0), p.stderr.decode("utf-8", "replace")
    return p.stdout.decode("utf-8").strip()


class _CountingTransport(LocalTransport):
    """Count transport roundtrips, independent of how many Git commands are batched."""

    def __init__(self, path):
        super().__init__(path)
        self.trips = []

    def _read_many(self, commands, seconds, data):
        self.trips.append((commands, seconds, data))
        return super()._read_many(commands, seconds, data)


def test_reject_implicit_current_directory_or_incorrect_repository(tmp_path):
    with pytest.raises(RepositoryNotFoundError):
        RemoteRepositoryManager(LocalTransport())
    for path in (tmp_path, tmp_path / "missing"):
        with RemoteRepositoryManager(LocalTransport(path)) as repo:
            with pytest.raises(RepositoryNotFoundError):
                repo.open()
            assert not repo.is_open
            with pytest.raises(GitError, match="No repository"):
                repo.get_raw_status()


def test_empty_and_unborn_head_with_worktree(tmp_git_repo):
    (tmp_git_repo / "тест").write_bytes(b"hello")
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        assert not repo.is_open and not repo.is_bare
        repo.open()
        assert repo.path == str(tmp_git_repo) and repo.is_open and not repo.is_bare
        assert repo.head_info() == (None, None)
        assert repo.tags == repo.branches == repo.stash_list == repo.list_remotes() == []
        assert repo.get_history() == repo.get_all_history() == []
        assert repo.count_all_history() == 0
        assert repo.get_status() == [FileChange("тест", FileStatus.UNTRACKED)]
        with pytest.raises(GitError, match="unborn"):
            _ = repo.head_commit
    assert not repo.is_open


def test_metadata_history_and_worker_cache_use_two_trips(
    committed_repo, tmp_git_repo, tmp_path,
):
    for index in range(75):
        committed_repo.repo.references.create(
            f"refs/heads/topic-{index}", committed_repo.repo.head.target,
        )
    transport = _CountingTransport(tmp_git_repo)
    with RemoteRepositoryManager(transport, timeout=67) as repo:
        repo.open()
        assert repo.head_info() == committed_repo.head_info()
        assert repo.branches == committed_repo.branches
        assert not repo.is_merge_in_progress() and not repo.is_rebase_in_progress()
        assert repo.tags == repo.stash_list == repo.get_status() == []
        assert len(transport.trips) == 1
        history = repo.get_all_history()
        assert history == committed_repo.get_all_history()
        assert repo.count_all_history() == committed_repo.count_all_history()
        assert repo.head_commit == committed_repo.head_commit
        assert repo.get_commit(history[1].sha) == history[1]
        assert [seconds for _, seconds, _ in transport.trips] == [67, 67]
        # Neither the UI nor another worker can mutate the cached models.
        history[0].parents.clear()
        repo.branches[0].name = "corrupted"
    with pytest.raises(GitError, match="same server"):
        repo.reader(LocalTransport(tmp_path))
    new = _CountingTransport(tmp_git_repo)
    with repo.reader(new) as other:
        assert other.is_open and other.timeout == 67
        assert other.branches == committed_repo.branches
        assert other.head_commit == committed_repo.head_commit
        assert other.count_all_history() == 2
        assert new.trips == []
        assert other.get_all_history(max_count=1) == [committed_repo.head_commit]
        assert len(new.trips[0][0]) == 1


def test_branches_tracking_tags_and_remotes(committed_repo, tmp_git_repo):
    local = committed_repo

    def git(*args):
        return _git(tmp_git_repo, *args)

    oid = local.head_commit.sha
    git("remote", "add", "upstream", "https://forge.invalid/р.git")
    git("config", "remote.upstream.push", "refs/heads/main:refs/heads/release")
    git("update-ref", "refs/remotes/upstream/release", "HEAD~1")
    git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/release")
    git("symbolic-ref", "refs/remotes/upstream/broken", "refs/remotes/upstream/absent")
    git("branch", "--set-upstream-to", "upstream/release", "main")
    git("tag", "простой", "HEAD~1")
    git("tag", "-a", "аннотированный", "-m", "версия\n\nтекст")
    git("branch", "feature", "HEAD~1")
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        repo.open()
        branches = {b.name: b for b in repo.branches}
        assert branches["main"].ahead == 1 and branches["main"].behind == 0
        assert branches["main"].upstream_sha == branches["upstream/HEAD"].target_sha
        assert branches["main"] == next(b for b in local.branches if b.name == "main")
        assert "upstream/broken" not in branches
        assert {t.name: t for t in repo.tags} == {t.name: t for t in local.tags}
        assert repo.list_remotes() == [
            RemoteInfo(
                "upstream", "https://forge.invalid/р.git",
                "+refs/heads/*:refs/remotes/upstream/*", "refs/heads/main:refs/heads/release",
            )
        ]
        assert repo.get_history("feature") == local.get_history("feature")
        assert repo.get_history(max_count=1) == [local.head_commit]
        assert repo.get_commit(oid[:8]) == repo.get_commit("main") == local.head_commit
        assert repo.get_commit("аннотированный") == local.head_commit
        with pytest.raises(InvalidRefError):
            repo.get_history("unknown")
        for revision in ("unknown", "", "--all", "--format=%B", "bad\0option", "HEAD~1..HEAD"):
            with pytest.raises(InvalidRefError):
                repo.get_commit(revision)


def test_custom_upstream_non_commit_tags_and_log_options(committed_repo, tmp_git_repo):
    def git(*args):
        return _git(tmp_git_repo, *args)

    git("config", "log.showSignature", "true")
    git("config", "log.showNotes", "true")
    git("config", "log.decorate", "full")
    git("config", "format.pretty", "oneline")
    git("config", "color.ui", "always")
    git("config", "core.abbrev", "12")
    git("tag", "blob", "HEAD:hello.txt")
    git("tag", "-a", "tree", "-m", "annotated tree", "HEAD^{tree}")
    git("tag", "light")
    git("remote", "add", "mirror", "https://example.invalid/repo")
    git("config", "remote.mirror.fetch", "+refs/heads/*:refs/mirrors/mirror/*")
    git("update-ref", "refs/mirrors/mirror/release", "HEAD~1")
    git("config", "branch.main.remote", "mirror")
    git("config", "branch.main.merge", "refs/heads/release")
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        repo.open()
        assert [t.name for t in repo.tags] == ["light"]
        branch, = repo.branches
        assert branch.upstream == "refs/mirrors/mirror/release"
        assert branch.upstream_sha is None and (branch.ahead, branch.behind) == (1, 0)
        assert [c.sha for c in repo.get_all_history()] == [
            c.sha for c in committed_repo.get_all_history()
        ]
        assert repo.count_all_history() == committed_repo.count_all_history() == 2
        assert repo.head_commit.short_sha == repo.head_commit.sha[:7]
        for ref in ("blob", "tree", "HEAD:hello.txt"):
            with pytest.raises(InvalidRefError):
                repo.get_commit(ref)


def test_status_matches_local_even_with_staged_and_unstaged_changes(
    committed_repo, tmp_git_repo,
):
    tracked = tmp_git_repo / "hello.txt"
    tracked.write_bytes(b"staged\n")
    _git(tmp_git_repo, "add", "hello.txt")
    tracked.write_bytes(b"more\n")
    added = tmp_git_repo / "каталог"
    added.mkdir()
    (added / "файл [x].bin").write_bytes(b"\0\xff")
    old_index = (tmp_git_repo / ".git/index").read_bytes()
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        repo.open()
        assert repo.get_raw_status() == committed_repo.get_raw_status()
        assert set(repo.get_raw_status()) == {"hello.txt", "каталог/файл [x].bin"}
        assert repo.get_status() == repo.get_status_from_raw(committed_repo.get_raw_status())
        assert repo.get_status() == committed_repo.get_status()
        repo.get_raw_status().clear()
        assert len(repo.get_status()) == 2
        assert old_index == (tmp_git_repo / ".git/index").read_bytes()
        (tmp_git_repo / "new").write_bytes(b"more")
        assert "new" not in repo.get_raw_status()
        repo.refresh()
        assert "new" in repo.get_raw_status()


def test_conflicting_merge_and_rebase_use_real_markers(committed_repo, tmp_git_repo):
    def git(*args, **kwargs):
        return _git(tmp_git_repo, *args, **kwargs)

    git("checkout", "-b", "side", "HEAD~1")
    (tmp_git_repo / "hello.txt").write_text("different\n")
    git("commit", "-am", "topic")
    git("checkout", "main")
    git("merge", "side", conflict=True)
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        repo.open()
        assert repo.is_merge_in_progress() and not repo.is_rebase_in_progress()
        assert repo.get_raw_status() == {"hello.txt": int(pygit2.GIT_STATUS_CONFLICTED)}
        assert repo.get_status() == [FileChange("hello.txt", FileStatus.CONFLICTED)]
        git("merge", "--abort")
        git("rebase", "side", conflict=True)
        repo.refresh()
        assert repo.is_rebase_in_progress() and not repo.is_merge_in_progress()
        assert repo.head_info()[1] == "HEAD"
        assert not any(b.is_head for b in repo.branches)
        git("rebase", "--abort")
        repo.refresh()
        assert not repo.is_rebase_in_progress() and not repo.is_merge_in_progress()


@pytest.mark.parametrize("algorithm", ["sha1", "sha256"])
def test_stash_detached_worktree_and_crlf_history(tmp_path, algorithm):
    root = tmp_path / "папка с пробелами"
    root.mkdir()

    def git(*args):
        return _git(root, *args)

    git("init", "--object-format=" + algorithm, "-b", "main")
    git("config", "core.autocrlf", "true")
    file = root / "текст.txt"
    file.write_bytes(b"first\r\n")
    git("add", "--", file.name)
    git("commit", "-m", "Первая версия")
    file.write_bytes(b"second\r\n")
    git("stash", "push", "-m", "Кириллица")
    git("checkout", "--detach")
    git("commit", "--allow-empty", "-m", "Отдельный коммит")
    local = RepositoryManager(str(root))
    transport = _CountingTransport(root)
    with RemoteRepositoryManager(transport) as repo:
        repo.open()
        assert repo.get_status() == []
        assert repo.head_info() == local.head_info() == (git("rev-parse", "HEAD"), "HEAD")
        assert len(repo.stash_list) == 1 and repo.stash_list == local.stash_list
        stash = repo.stash_list[0]
        assert repo.get_commit(stash.sha).parents[0] == stash.parent_sha
        assert len(transport.trips) == 1
        assert repo.get_all_history() == local.get_all_history()
        assert repo.count_all_history() == 2
        assert len(transport.trips) == 2
        assert len(repo.get_all_history(extra_tips=[stash.sha])) > 2
        assert repo.count_all_history() == 2
        assert len(repo.get_all_history(extra_tips=[repo.head_commit.sha] * 101)) == 2
        assert transport.trips[-1][2]  # large tip sets travel on stdin
        with pytest.raises(InvalidRefError):
            repo.get_all_history(extra_tips=["--all"])


def test_bare_repository_without_worktree_then_with_history(committed_repo, tmp_git_repo, tmp_path):
    bare = tmp_path / "bare.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    with RemoteRepositoryManager(LocalTransport(bare)) as repo:
        repo.open()
        assert repo.is_bare and repo.get_raw_status() == {} and repo.get_history() == []
        _git(tmp_git_repo, "push", str(bare), "main")
        repo.refresh()
        assert repo.is_bare and repo.head_info() == committed_repo.head_info()
        assert repo.get_all_history() == committed_repo.get_all_history()
        assert repo.get_status() == [] and repo.stash_list == []


def test_linked_checkout_uses_its_own_head_index_and_operation_markers(
    committed_repo, tmp_git_repo, tmp_path,
):
    linked = tmp_path / "linked checkout"
    _git(tmp_git_repo, "worktree", "add", "--detach", str(linked), "HEAD~1")
    (linked / "local-only").write_bytes(b"data")
    _git(linked, "add", "local-only")
    (tmp_git_repo / ".git/MERGE_HEAD").write_text(committed_repo.head_commit.sha + "\n")
    with RemoteRepositoryManager(LocalTransport(linked)) as repo:
        repo.open()
        assert repo.head_info() == (committed_repo.head_commit.parents[0], "HEAD")
        assert repo.get_raw_status() == {"local-only": int(pygit2.GIT_STATUS_INDEX_NEW)}
        assert not repo.is_merge_in_progress()
        admin = _git(linked, "rev-parse", "--absolute-git-dir")
        (linked / admin / "rebase-apply").mkdir()
        repo.refresh()
        assert repo.is_rebase_in_progress()


def test_tag_only_and_extra_tips_are_topological_and_do_not_change_count(
    committed_repo, tmp_git_repo,
):
    repo = committed_repo.repo
    head = committed_repo.head_commit
    sig = pygit2.Signature("a", "a@b", head.committer_time, 0)
    tree = repo[repo.head.target].tree_id
    extra = repo.create_commit(None, sig, sig, "hidden", tree, [repo.head.target])
    tag_tip = repo.create_commit(None, sig, sig, "only via tag", tree, [repo.head.target])
    repo.references.create("refs/tags/recovered", tag_tip)
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as remote:
        remote.open()
        assert [c.sha for c in remote.get_all_history()] == [
            str(tag_tip), head.sha, head.parents[0],
        ]
        history = remote.get_all_history(extra_tips=[str(extra)])
        assert {c.sha for c in history[:2]} == {str(extra), str(tag_tip)}
        assert [c.sha for c in history[2:]] == [head.sha, head.parents[0]]
        assert remote.count_all_history() == 3


def test_history_is_pinned_and_failed_refresh_preserves_previous_snapshot(
    committed_repo, tmp_git_repo, monkeypatch,
):
    with RemoteRepositoryManager(LocalTransport(tmp_git_repo)) as repo:
        repo.open()
        old = repo.head_info()
        _git(tmp_git_repo, "commit", "--allow-empty", "-m", "external update")
        assert repo.get_all_history()[0].sha == old[0]
        assert repo.count_all_history() == 2
        original = repo.transport.run_batch

        def stale(commands, **opts):
            results = original(commands, **opts)
            results[1] = replace(results[1], stdout=old[0].encode() + b"\n")
            return results

        monkeypatch.setattr(repo.transport, "run_batch", stale)
        with pytest.raises(GitError, match="HEAD changed"):
            repo.refresh()
        assert repo.head_info() == old
        monkeypatch.setattr(repo.transport, "run_batch", original)
        repo.refresh()
        assert repo.head_info() != old and repo.count_all_history() == 3
