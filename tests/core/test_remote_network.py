"""Real upstream transfers behind both the local and SSH command transports."""
from __future__ import annotations

from dataclasses import replace

import pytest
from src.core.exceptions import DirtyWorkTreeError, GitError, MergeConflictError
from src.core.remote import network
from src.core.remote.history import apply_pull
from src.core.remote.mutation import verify_snapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import CompletedRemoteCommand, LocalTransport, SshTransport


@pytest.fixture
def upstream(tmp_path, interactive_history):
    root, git = interactive_history
    bare = tmp_path / "upstream with space.git"
    git("clone", "-q", "--bare", "--no-local", str(root), str(bare))
    git("remote", "add", "origin", bare.as_posix())

    def origin(*args):
        return git("-C", str(bare), *args)

    return root, git, origin


def _track(git, start="main~1"):
    git("checkout", "-qb", "client", start)
    git("config", "branch.client.remote", "origin")
    git("config", "branch.client.merge", "refs/heads/main")


def _commit(root, git, path="one"):
    (root / path).write_bytes(b"client change\n")
    git("commit", "-qam", "client change")
    return git("rev-parse", "HEAD")


def _spy(monkeypatch, repo):
    network_calls = []
    real = repo.transport.run_network

    def send(args, **kwargs):
        network_calls.append((args, kwargs))
        return real(args, **kwargs)

    monkeypatch.setattr(repo.transport, "run_network", send)
    return network_calls


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_fetch_one_then_all_isolated_from_files_and_index(upstream, monkeypatch):
    root, git, origin = upstream
    origin("branch", "release", "main~2")
    _track(git)
    (root / "one").write_bytes(b"stage\n")
    git("add", "one")
    (root / "one").write_bytes(b"work\n")
    head = git("rev-parse", "HEAD")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        calls = _spy(monkeypatch, repo)
        network.fetch(repo, "origin", ["refs/heads/main"], timeout=75)
        assert calls[0][1]["timeout"] == 75
        assert git("branch", "-r") == "origin/main"
        assert git("rev-parse", "origin/main") == origin("rev-parse", "main")
        network.fetch(repo)
        assert git("rev-parse", "origin/release") == origin("rev-parse", "release")
        assert repo.head_info() == (head, "client")
        assert git("show", ":one") == "stage" and (root / "one").read_bytes() == b"work\n"
        with pytest.raises(DirtyWorkTreeError):
            network.prepare_pull(repo)
        assert len(calls) == 2


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_publish_with_lease_then_push_to_differently_named_upstream(upstream):
    root, git, origin = upstream
    git("checkout", "-qb", "client")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        result = network.push(repo, "origin", "refs/heads/client:refs/heads/release/v1",
                              publish=True, set_upstream=True)
        assert result is None
        assert git("rev-parse", "--abbrev-ref", "@{u}") == "origin/release/v1"
        assert origin("rev-parse", "release/v1") == git("rev-parse", "HEAD")
        new = _commit(root, git)
        git("tag", "-a", "secret", "-m", "private")
        git("config", "push.followTags", "true")
        repo.refresh()
        progress = []
        network.push(repo, progress=progress.append)
        assert origin("rev-parse", "release/v1") == new
        assert origin("rev-parse", "main") != new and not origin("tag")
        assert progress and all(0 <= percent <= 100 for percent in progress)
        network.push(repo, refspec="HEAD:refs/heads/release/v1")  # already up to date


@pytest.mark.parametrize("same_tip", [False, True])
def test_first_publication_never_claims_an_existing_branch(upstream, same_tip):
    root, git, origin = upstream
    original = origin("rev-parse", "main")
    if not same_tip:
        _commit(root, git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(GitError, match="already exists"):
            network.push(repo, publish=True, set_upstream=True)
        assert origin("rev-parse", "main") == original
        assert not git("for-each-ref", "--format=%(upstream)", "refs/heads/main")


def test_publication_reports_partial_success_if_tracking_fails(upstream, monkeypatch):
    root, git, origin = upstream
    git("checkout", "-qb", "client")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()

        def fail(*args):
            raise GitError("config locked")

        monkeypatch.setattr(network, "run", fail)
        assert "Published" in network.push(repo, publish=True, set_upstream=True)
        assert origin("rev-parse", "client") == git("rev-parse", "HEAD")
        assert not git("for-each-ref", "--format=%(upstream)", "refs/heads/client")


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_pull_single_fetch_over_shell_then_push(upstream, ssh_shell, monkeypatch):
    root, git, origin = upstream
    _track(git)
    ssh = SshTransport(SshTarget("example.invalid"), "~/linear history", control_master=False)
    with RemoteRepositoryManager(ssh) as repo:
        repo.open()
        calls = _spy(monkeypatch, repo)
        preview = network.prepare_pull(repo, "origin", "refs/heads/main")
        assert (preview.ahead, preview.behind) == (0, 1)
        assert preview.fetched == origin("rev-parse", "main")
        assert preview.head == git("rev-parse", "HEAD") != preview.fetched
        assert preview.branch == "client" and preview.upstream == "main"
        assert preview._targets is not None
        assert not apply_pull(repo, preview, "ff-only")
        assert git("rev-parse", "HEAD") == preview.fetched
        new = _commit(root, git)
        repo.refresh()
        network.push(repo)
        assert origin("rev-parse", "main") == new
        assert [args[0] for args, _ in calls] == ["fetch", "push"]
        assert all("--progress" in args for args, _ in calls)
        assert all("upstream with space.git" not in cmd for cmd in ssh_shell)


@pytest.mark.parametrize("strategy", ["ff-only", "merge", "rebase"])
def test_diverged_pull_strategies_single_fetch(upstream, strategy, monkeypatch):
    root, git, origin = upstream
    _track(git)
    client = _commit(root, git)
    tip = origin("rev-parse", "main")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        calls = _spy(monkeypatch, repo)
        if strategy == "ff-only":
            with pytest.raises(GitError, match="Fast-forward"):
                network.pull(repo, strategy=strategy)
            assert git("rev-parse", "HEAD") == client
        else:
            assert network.pull(repo, strategy=strategy) == (strategy == "merge")
            parents = git("show", "-s", "--format=%P", "HEAD").split()
            assert parents == ([client, tip] if strategy == "merge" else [tip])
            assert git("show", ":one") == "client change" and git("show", ":two") == "modify two"
        assert len(calls) == 1 and calls[0][0][0] == "fetch"


def test_rebase_avoids_previously_published_commits(upstream):
    root, git, origin = upstream
    _track(git)
    published = _commit(root, git)
    git("update-ref", "refs/remotes/origin/main", published)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        preview = network.prepare_pull(repo)
        assert "published" in preview.rebase_error
        with pytest.raises(GitError, match="published"):
            apply_pull(repo, preview, "rebase")
        with pytest.raises(GitError, match="published"):
            apply_pull(repo, replace(preview, rebase_error=""), "rebase")
        assert git("rev-parse", "HEAD") == published != origin("rev-parse", "main")


def test_rebase_checks_for_publication_while_reviewing_preview(upstream):
    root, git, _ = upstream
    _track(git)
    unpublished = _commit(root, git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        preview = network.prepare_pull(repo)
        assert not preview.rebase_error
        git("update-ref", "refs/remotes/origin/other", unpublished)
        with pytest.raises(GitError, match="published"):
            apply_pull(repo, preview, "rebase")
        assert git("rev-parse", "HEAD") == unpublished


def test_pull_conflict_preserves_server_operation(upstream):
    root, git, origin = upstream
    _track(git)
    client = _commit(root, git, "two")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(MergeConflictError) as error:
            network.pull(repo)
        assert error.value.source_oid == origin("rev-parse", "main")
        assert git("rev-parse", "HEAD") == client
        assert repo.is_merge_in_progress()


def test_fetch_changed_checkout_or_url_stops_before_merge(upstream, monkeypatch):
    root, git, _ = upstream
    _track(git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        original = repo.transport.run_network

        def changed(args, **kwargs):
            result = original(args, **kwargs)
            git("checkout", "-qb", "another")
            return result

        monkeypatch.setattr(repo.transport, "run_network", changed)
        with pytest.raises(GitError, match="changed during fetch"):
            network.prepare_pull(repo)
        assert git("rev-parse", "HEAD") == git("rev-parse", "client")
        git("remote", "set-url", "origin", "https://example.invalid/replacement")
        with pytest.raises(GitError, match="settings changed"):
            network.fetch(repo)


@pytest.mark.parametrize("option,value", [
    ("remote.origin.uploadpack", "unsupported"),
    ("remote.origin.vcs", "custom"),
    ("remote.origin.fetch", "+refs/heads/*:refs/heads/*"),
    ("remote.origin.mirror", "true"),
    ("core.gitproxy", "custom"),
    ("remote.origin.url", "ext::unsupported"),
    ("remote.origin.url", "https://user:secret@example.invalid/repo"),
])
def test_network_refuses_unsafe_settings_before_transfer(upstream, option, value, monkeypatch):
    root, git, _ = upstream
    git("config", option, value)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        monkeypatch.setattr(repo.transport, "run_network", lambda *a, **k: pytest.fail("transfer"))
        with pytest.raises(GitError) as error:
            network.fetch(repo)
        assert "secret" not in str(error.value)


def test_refuse_arbitrary_refspecs_and_symbolic_tracking(upstream, monkeypatch):
    root, git, _ = upstream
    _track(git)
    git("symbolic-ref", "refs/remotes/origin/main", "refs/heads/client")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        monkeypatch.setattr(repo.transport, "run_network", lambda *a, **k: pytest.fail("transfer"))
        for spec in (":refs/heads/main", "+HEAD:refs/heads/main", "HEAD:refs/heads/other"):
            with pytest.raises(GitError):
                network.push(repo, "origin", spec)
        for spec in ("--all", "+refs/heads/main:refs/heads/client", "refs/heads/*"):
            with pytest.raises(GitError):
                network.fetch(repo, "origin", [spec])
        for method in (network.fetch, network.prepare_pull, network.push):
            with pytest.raises(GitError, match="symbolic"):
                method(repo)


def test_refused_push_does_not_expose_upstream_diagnostics(upstream, monkeypatch):
    root, git, _ = upstream
    _track(git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()

        def failure(*args, **kwargs):
            return CompletedRemoteCommand(
                b"!\told:refs/heads/main\t[rejected] (fetch first)\n",
                b"fatal: remote diagnostic with secret contents", 1,
            )

        monkeypatch.setattr(repo.transport, "run_network", failure)
        with pytest.raises(GitError, match="Push rejected") as error:
            network.push(repo)
        assert "secret" not in str(error.value)


def test_push_to_fork_respects_push_remote_and_keeps_pull_target(upstream, tmp_path):
    root, git, origin = upstream
    fork = tmp_path / "fork.git"
    git("clone", "-q", "--bare", "--no-local", str(root), str(fork))
    git("remote", "add", "fork", fork.as_uri())
    _track(git, "main")
    git("config", "branch.client.pushRemote", "fork")
    new = _commit(root, git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(GitError, match="destination"):
            network.push(repo, "origin")
        network.push(repo, "fork", "refs/heads/client:refs/heads/client")
        assert git("-C", str(fork), "rev-parse", "client") == new
        assert origin("rev-parse", "main") != new
        preview = network.prepare_pull(repo, "origin")
        assert (preview.ahead, preview.behind) == (1, 0)
        assert preview.fetched == origin("rev-parse", "main")


def test_revalidate_settings_between_worker_check_and_transfer(upstream, monkeypatch):
    root, git, _ = upstream
    _track(git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        calls = _spy(monkeypatch, repo)
        verify_snapshot(repo)
        git("remote", "set-url", "origin", root.as_posix())
        with pytest.raises(GitError, match="settings changed"):
            network.push(repo)
        assert not calls


def test_prepare_pull_rejects_stale_tracking_after_transfer(upstream, monkeypatch):
    root, git, _ = upstream
    _track(git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        original = repo.transport.run_network

        def different_tip(*args, **kwargs):
            result = original(*args, **kwargs)
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            return result

        monkeypatch.setattr(repo.transport, "run_network", different_tip)
        with pytest.raises(GitError, match="fetched upstream"):
            network.prepare_pull(repo)
        assert git("rev-parse", "HEAD") == git("rev-parse", "main~1")


def test_actual_non_fast_forward_does_not_rewrite_remote(upstream):
    root, git, origin = upstream
    _track(git)
    old = origin("rev-parse", "main")
    local = _commit(root, git)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(GitError, match="Push rejected"):
            network.push(repo)
        assert origin("rev-parse", "main") == old
        assert git("rev-parse", "HEAD") == local
