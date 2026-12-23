"""First publication creates exactly one new remote ref, with a pinned source."""
from __future__ import annotations

import subprocess

import pygit2
import pytest
from src.core import branch_publication as publication
from src.core.exceptions import GitError
from src.core.remote_targets import remote_targets
from src.core.repository import RepositoryManager


def _publish(repo, source, *, track=False):
    return publication.publish_branch(
        repo, source, "mirror", "team/topic", set_upstream=track,
        ssh_key_path=None, timeout=30,
    )


@pytest.fixture
def mirror(committed_repo, tmp_path):
    bare = pygit2.init_repository(str(tmp_path / "mirror.git"), bare=True, initial_head="main")
    committed_repo.repo.remotes.create("mirror", bare.path)
    return bare


@pytest.mark.parametrize("track", [True, False])
def test_publish_exactly_one_branch(committed_repo, mirror, track):
    repo = committed_repo.repo
    head = repo.head.peel()
    repo.create_branch("other", head)
    repo.create_tag("v1", head.id, pygit2.GIT_OBJECT_COMMIT, head.author, "tag")
    repo.config["push.followTags"] = True
    repo.config["push.autoSetupRemote"] = True
    repo.config["remote.mirror.push"] = "refs/heads/*:refs/heads/*"
    source = publication.publication_source(committed_repo)
    assert _publish(committed_repo, source, track=track) is None
    assert mirror.listall_references() == ["refs/heads/team/topic"]
    assert mirror.lookup_branch("team/topic").target == head.id
    assert repo.branches.remote["mirror/team/topic"].target == head.id
    targets = remote_targets(committed_repo)
    assert targets.upstream == ("team/topic" if track else None)
    assert repo.head.target == head.id and repo.head.shorthand == "main"


def test_publish_sha256_with_upstream(repo256, tmp_path_factory):
    server = tmp_path_factory.mktemp("remote") / "bare.git"
    subprocess.run(
        ["git", "init", "--bare", "--object-format=sha256", str(server)], check=True,
    )
    manager = RepositoryManager(str(repo256))
    manager.cli.git("commit", "--allow-empty", "-m", "root")
    manager.cli.git("remote", "add", "mirror", str(server))
    source = publication.publication_source(manager)
    assert _publish(manager, source, track=True) is None
    assert remote_targets(manager).upstream == "team/topic"
    assert len(source.sha) == 64
    assert subprocess.check_output(
        ["git", "-C", str(server), "rev-parse", "refs/heads/team/topic"],
    ).decode().strip() == source.sha


@pytest.mark.parametrize("same_sha", [False, True])
def test_concurrent_publication_cannot_be_overwritten(committed_repo, mirror, same_sha):
    repo = committed_repo.repo
    source = publication.publication_source(committed_repo)
    head = repo.head.peel()
    # Another client creates the target after confirmation. Even a fast-forward
    # or the same SHA must not be reported as our own new publication.
    other = head.id if same_sha else head.parent_ids[0]
    repo.remotes["mirror"].push([f"{other}:refs/heads/team/topic"])
    with pytest.raises(GitError, match="already exists"):
        _publish(committed_repo, source, track=True)
    assert mirror.lookup_branch("team/topic").target == other
    assert not remote_targets(committed_repo).upstream


@pytest.mark.parametrize("event", ["head", "address", "upstream", "checkout"])
def test_context_change_since_confirmation_stops_push(committed_repo, mirror, event):
    repo = committed_repo.repo
    source = publication.publication_source(committed_repo)
    if event == "head":
        head = repo.head.peel()
        repo.create_commit("HEAD", head.author, head.author, "external", head.tree_id, [head.id])
    elif event == "address":
        repo.config["remote.mirror.url"] = mirror.path + "-moved"
    elif event == "upstream":
        repo.config["branch.main.merge"] = "refs/heads/another"
    else:
        repo.set_head(repo.create_branch("other", repo.head.peel()).name)
    with pytest.raises(GitError):
        _publish(committed_repo, source)
    assert not mirror.listall_references()


@pytest.mark.parametrize("setting,value", [
    ("pushurl", "another.git"),
    ("mirror", "true"),
    ("fetch", "+refs/heads/*:refs/heads/*"),
])
def test_ambiguous_destinations_or_unsafe_mappings_are_refused(
    committed_repo, mirror, setting, value,
):
    committed_repo.repo.config[f"remote.mirror.{setting}"] = value
    source = publication.publication_source(committed_repo)
    with pytest.raises(GitError):
        _publish(committed_repo, source)
    assert not mirror.listall_references()


def test_missing_or_detached_branch_cannot_be_published(committed_repo):
    with pytest.raises(GitError, match="Manage Remotes"):
        publication.publication_source(committed_repo)
    repo = committed_repo.repo
    repo.set_head(repo.head.target)
    with pytest.raises(GitError, match="local branch"):
        publication.publication_source(committed_repo)


def test_upstream_change_during_transfer_is_not_overwritten(committed_repo, mirror, monkeypatch):
    source = publication.publication_source(committed_repo)
    git = publication._git

    def update(*args, **kwargs):
        result = git(*args, **kwargs)
        if "push" in args[1]:
            committed_repo.repo.config["branch.main.merge"] = "refs/heads/elsewhere"
        return result

    monkeypatch.setattr(publication, "_git", update)
    warning = _publish(committed_repo, source, track=True)
    assert warning and "Published mirror/team/topic" in warning
    assert mirror.lookup_branch("team/topic")
    assert committed_repo.repo.config["branch.main.merge"] == "refs/heads/elsewhere"
