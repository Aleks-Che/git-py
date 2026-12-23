"""Use real local remotes with different histories, no network."""

import pygit2
import pytest
from src.core import operations
from src.core.exceptions import GitError
from src.core.operations import pull
from src.core.remote_targets import remote_targets
from src.viewmodels import commands
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def routes(qapp, committed_repo, tmp_path):
    repo = committed_repo.repo
    servers = {}
    for name in ("origin", "mirror", "fork"):
        server = pygit2.init_repository(str(tmp_path / name), bare=True, initial_head="main")
        servers[name] = server
        remote = repo.remotes.create(name, server.path)
        remote.push(["refs/heads/main:refs/heads/team/topic"])
        remote.fetch()
    repo.branches.local["main"].upstream = repo.branches.remote["mirror/team/topic"]
    vm = MainViewModel(auto_fetch_enabled=False)
    vm.set_repository(committed_repo)
    errors = []
    vm.error_occurred.connect(errors.append)
    return vm, errors, repo, servers


def _advance(server, summary):
    topic = server.lookup_branch("team/topic")
    head = topic.peel()
    return server.create_commit(
        topic.name, head.author, head.author, summary, head.tree_id, [head.id],
    )


def test_auto_fetch_and_pull_use_mirror_even_when_origin_exists(routes):
    vm, errors, repo, servers = routes
    original = repo.head.target
    _advance(servers["origin"], "wrong")
    correct = _advance(servers["mirror"], "right")
    vm._on_auto_fetch_tick()
    assert repo.branches.remote["mirror/team/topic"].target == correct
    assert repo.branches.remote["origin/team/topic"].target == original
    assert repo.head.target == original
    newer = _advance(servers["mirror"], "right again")
    vm.pull_changes()
    assert not errors
    assert repo.head.target == newer
    assert repo.branches.remote["origin/team/topic"].target == original
    vm.undo()
    assert repo.head.target == original


def test_mismatched_remote_or_source_never_merges_stale_tracking_tip(routes):
    _, _, repo, servers = routes
    old = repo.head.target
    _advance(servers["mirror"], "cached")
    repo.remotes["mirror"].fetch()
    with pytest.raises(GitError, match="mirror/team/topic"):
        pull(repo, "origin")
    with pytest.raises(GitError, match="mirror/team/topic"):
        pull(repo, "mirror", "refs/heads/wrong")
    servers["mirror"].lookup_branch("team/topic").delete()
    with pytest.raises(GitError):
        pull(repo, "mirror")
    assert repo.head.target == old


def test_upstream_change_during_fetch_stops_before_merge(routes, monkeypatch):
    vm, errors, repo, servers = routes
    before = repo.head.target
    _advance(servers["mirror"], "new")
    fetch = operations.fetch

    def fetch_and_reconfigure(*args, **kwargs):
        fetch(*args, **kwargs)
        repo.config["branch.main.remote"] = "origin"

    monkeypatch.setattr(operations, "fetch", fetch_and_reconfigure)
    vm.pull_changes()
    assert errors and "Upstream changed" in errors[-1]
    assert repo.head.target == before


def test_push_uses_tracking_name_until_push_remote_overrides_it(routes):
    vm, errors, repo, servers = routes
    log = []
    vm.log_message.connect(log.append)
    head = repo.head.peel()
    new = repo.create_commit("HEAD", head.author, head.author, "publish", head.tree_id, [head.id])
    vm.push_changes()
    assert not errors
    assert servers["mirror"].lookup_branch("team/topic").target == new
    assert servers["origin"].lookup_branch("team/topic").target == head.id
    assert not servers["mirror"].lookup_branch("main")
    repo.config["remote.pushDefault"] = "origin"
    assert vm.remote_targets().push_remote == "origin"
    repo.config["branch.main.pushRemote"] = "fork"
    vm.push_changes()
    assert not errors
    assert servers["fork"].lookup_branch("main").target == new
    assert not servers["origin"].lookup_branch("main")
    assert vm.remote_targets().fetch == "mirror"
    assert any("Push to mirror/team/topic" in line for line in log)
    assert any("Push to fork/main" in line for line in log)


@pytest.mark.parametrize("kind", ["untracked", "detached", "invalid", "multiple"])
def test_ambiguous_push_is_blocked_but_explicit_push_is_preserved(routes, monkeypatch, kind):
    vm, errors, repo, _ = routes
    calls = []
    monkeypatch.setattr(commands, "push", lambda *args, **kwargs: calls.append(args[1:]))
    if kind == "untracked":
        repo.branches.local["main"].upstream = None
        assert not vm.remote_targets().fetch
    elif kind == "detached":
        repo.set_head(repo.head.target)
    elif kind == "invalid":
        repo.config["branch.main.pushRemote"] = "typo"
    else:
        repo.config["remote.mirror.push"] = "refs/heads/*:refs/heads/*"
    vm.push_changes()
    assert errors and not calls
    vm.push_changes("fork", "refs/heads/main")
    assert calls == [("fork", "refs/heads/main")]


def test_sha256_remote_routing(repo256):
    from src.core.repository import RepositoryManager

    mgr = RepositoryManager(str(repo256))
    git = mgr.cli.git
    git("commit", "--allow-empty", "-m", "root")
    git("remote", "add", "mirror", str(repo256.parent / "mirror"))
    git("remote", "add", "fork", str(repo256.parent / "fork"))
    git("config", "branch.main.remote", "mirror")
    git("config", "branch.main.merge", "refs/heads/renamed")
    git("config", "remote.pushDefault", "fork")
    target = remote_targets(mgr)
    assert target.fetch == "mirror" and target.upstream == "renamed"
    assert target.push_remote == "fork" and target.push_branch == "main"
