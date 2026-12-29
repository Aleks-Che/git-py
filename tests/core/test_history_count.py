"""An exact total can be reused only for the same reachable history."""
import subprocess

from src.core.history_count import HistoryCountCache
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository


def test_native_pages_stop_at_limit_and_recount_new_tips(
    committed_repo, make_commit, monkeypatch,
):
    cache = HistoryCountCache()
    repo = committed_repo.repo
    walk = type(repo).walk
    visited = []

    class Walker:
        def __init__(self, native):
            self.push = native.push
            self.iterator = iter(native)

        def __iter__(self):
            for commit in self.iterator:
                visited.append(commit.id)
                yield commit

    monkeypatch.setattr(type(repo), "walk", lambda self, *args: Walker(walk(self, *args)))
    for expected in (2, 1):
        visited.clear()
        _, remaining = committed_repo.get_history_window(
            1, references=committed_repo.reference_snapshot(), counts=cache,
        )
        assert remaining == 1 and len(visited) == expected
    head = repo.head.target
    tip = str(make_commit("preview", parents=[head], ref=None))
    assert committed_repo.get_history_window(1, extra_tips=[tip], counts=cache)[1] == 2
    assert committed_repo.get_history_window(1, counts=cache)[1] == 1
    make_commit("advance", parents=[head])
    assert committed_repo.get_history_window(1, counts=cache)[1] == 2


def test_sha256_recounts_after_shallow_boundary_moves(repo256, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo256), *args]).strip()

    for i in range(3):
        git("commit", "--allow-empty", "-m", str(i))
    calls = []
    count = Sha256Repository.count_history

    def counted(self, tips):
        calls.append(tips)
        return count(self, tips)

    monkeypatch.setattr(Sha256Repository, "count_history", counted)
    cache = HistoryCountCache()

    def remaining(limit):
        manager = RepositoryManager(str(repo256))
        try:
            return manager.get_history_window(
                limit, references=manager.reference_snapshot(), counts=cache,
            )[1]
        finally:
            manager.close()

    assert remaining(1) == 2
    assert remaining(2) == 1 and len(calls) == 1
    shallow = repo256 / ".git" / "shallow"
    parent = git("rev-parse", "HEAD^")
    shallow.write_bytes(git("rev-parse", "HEAD") + b"\n")
    assert remaining(1) == 0
    shallow.write_bytes(parent + b"\n")
    assert remaining(1) == 1 and len(calls) == 3
    shallow.unlink()
    assert remaining(1) == 2
