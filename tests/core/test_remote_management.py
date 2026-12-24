"""R7 edits only the chosen remote in the server repository."""
from __future__ import annotations

import pytest
from src.core.exceptions import GitError
from src.core.models import RemoteInfo
from src.core.remote import remotes
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_add_remove_undo_redo_and_branch_settings(interactive_history):
    root, git = interactive_history
    name = "team.dev/fork"
    url = "https://forge.invalid/проект.git"
    ref = f"refs/remotes/{name}/main"
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        added = remotes.add_remote(repo, name, url)
        expected = [RemoteInfo(name, url, f"+refs/heads/*:refs/remotes/{name}/*")]
        assert repo.list_remotes() == remotes.list_remotes(repo) == expected
        assert not repo.remote_has_credentials(name)
        with pytest.raises(GitError, match="already exist"):
            remotes.add_remote(repo, name, url)
        added.replay(repo, undo=True)
        assert not repo.list_remotes() and not git("remote")
        added.replay(repo, undo=False)
        assert repo.list_remotes() == expected
        git("remote", "set-url", "--push", name, "git@forge.invalid:fork.git")
        git("config", "--add", f"remote.{name}.push", "refs/heads/main:refs/heads/release")
        git("config", "--add", f"remote.{name}.push", "refs/heads/fix:refs/heads/fix")
        git("config", f"remote.{name}.tagopt", "--no-tags")
        git("config", "remote.pushdefault", name)
        git("config", "branch.main.pushremote", name)
        git("config", "branch.main.remote", name)
        git("config", "branch.main.merge", "refs/heads/main")
        git("update-ref", ref, "HEAD~1")
        git("symbolic-ref", f"refs/remotes/{name}/HEAD", ref)
        with pytest.raises(GitError, match="changed"):
            added.replay(repo, undo=True)
        repo.refresh()
        old = sorted(git("config", "--local", "--list").splitlines())
        tips = git("show-ref")
        change = remotes.remove_remote(repo, name)
        assert not git("remote") and not repo.list_remotes()
        assert not repo.remote_tracking(name)
        assert "branch.main.remote" not in repo.remote_config()
        change.replay(repo, undo=True)
        assert sorted(git("config", "--local", "--list").splitlines()) == old
        assert git("show-ref") == tips
        assert git("symbolic-ref", f"refs/remotes/{name}/HEAD") == ref
        assert git("rev-parse", "@{u}") == git("rev-parse", "HEAD~1")
        change.replay(repo, undo=False)
        assert not git("remote") and not repo.list_remotes()
        git("config", "branch.main.remote", "other")
        with pytest.raises(GitError, match="changed"):
            change.replay(repo, undo=True)
        assert git("config", "branch.main.remote") == "other" and not git("remote")


def test_ssh_custom_quotes_and_no_overwrite_after_external_edit(interactive_history, ssh_shell):
    root, git = interactive_history
    url = "../my team's repo; echo README.git"
    transport = SshTransport(SshTarget("example.invalid"), f"~/{root.name}", control_master=False)
    with RemoteRepositoryManager(transport) as repo:
        repo.open()
        change = remotes.add_remote(repo, "backup", url)
        assert remotes.list_remotes(repo)[0].url == url
        assert git("config", "remote.backup.url") == url
        change.replay(repo, undo=True)
        change.replay(repo, undo=False)
        removed = remotes.remove_remote(repo, "backup")
        removed.replay(repo, undo=True)
        git("remote", "set-url", "backup", "ssh://new/repo")
        with pytest.raises(GitError, match="changed"):
            removed.replay(repo, undo=False)
        assert git("config", "remote.backup.url") == "ssh://new/repo"
        assert ssh_shell


def test_revalidate_both_config_and_tips_even_after_worker_refresh(interactive_history):
    root, git = interactive_history
    git("remote", "add", "origin", "old.git")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        old = repo.remote_signature("origin")
        git("config", "remote.origin.pushurl", "new.git")
        repo.refresh()
        with pytest.raises(GitError, match="changed"):
            remotes.remove_remote(repo, "origin", expected=old)
        git("update-ref", "refs/remotes/origin/new", "HEAD")
        with pytest.raises(GitError, match="changed"):
            remotes.remove_remote(repo, "origin")
        assert git("remote") == "origin"
        assert git("rev-parse", "origin/new") == git("rev-parse", "HEAD")


def test_snapshot_hides_credentials_including_rewrites(interactive_history):
    root, git = interactive_history
    git("remote", "add", "origin", "short:repo")
    git("config", "url.https://u:secret@forge.invalid/.insteadOf", "short:")
    git("config", "remote.origin.pushurl", "ssh://user:othersecret@forge.invalid/repo")
    git("config", "remote.origin.mirror", "true")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        for result in (repo._state, repo.remote_config(), remotes.list_remotes(repo)):
            assert "secret" not in repr(result)
        assert repo.list_remotes()[0].url == "https://forge.invalid/repo"
        assert repo.remote_has_credentials("origin")
        previous = repo.remote_signature("origin")
        repo.remote_config()["remote.origin.mirror"].clear()
        assert repo.remote_config()["remote.origin.mirror"] == ["true"]
        with pytest.raises(GitError) as error:
            remotes.remove_remote(repo, "origin")
        assert "secret" not in str(error.value)
        assert git("remote") == "origin"
        git("config", "--unset", "url.https://u:secret@forge.invalid/.insteadOf")
        repo.refresh()
        assert repo.remote_signature("origin") != previous
        assert repo.remote_has_credentials("origin")
        git("config", "remote.origin.pushurl", "git@forge.invalid:repo")
        repo.refresh()
        assert not repo.remote_has_credentials("origin")


@pytest.mark.parametrize("url", [
    "ext::danger", "foreign::custom helper", "--upload-pack=cmd", " -option", "foo\nbar",
    "https://login:secret@host/repo", "https://secret@host/repo", "https://host:99999/repo",
    "https://host/repo?secret", "ssh://user:secret@host/repo", "file://evil/path",
    "git://host/-bad", "ssh://host/%00", "git@-bad:repo", "git@host:-bad", "//host/share",
])
def test_url_rejected_without_disclosure(url):
    with pytest.raises(GitError) as error:
        remotes.validate_remote_url(url)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("name", ["-f", "bad..name", ".bad", "x:y", "a\0b", "a b"])
def test_name_rejected(name):
    with pytest.raises(GitError):
        remotes.validate_remote_name(name)


@pytest.mark.parametrize("url", [
    "C:/users/my repo.git", "file:///C:/repo", "../other.git", "/srv/other", "git@host:repo",
    "ssh://user@host:22/team/project.git", "https://host/р.git", "git://host/repo", "foo.git",
])
def test_safe_url(url):
    remotes.validate_remote_url(url)


@pytest.mark.parametrize("lock", [
    "refs/remotes/origin/main.lock", "refs/remotes/origin/HEAD.lock", "config.lock",
    "packed-refs.lock",
])
def test_existing_lock_cannot_partially_remove_remote(interactive_history, lock):
    root, git = interactive_history
    git("remote", "add", "origin", "../bare.git")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git("branch", "--set-upstream-to=origin/main", "main")
    old = git("config", "--local", "--list"), git("show-ref")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        (root / ".git" / lock).touch()
        with pytest.raises(GitError, match="lock"):
            remotes.remove_remote(repo, "origin")
        assert old == (git("config", "--local", "--list"), git("show-ref"))


def test_rewrite_must_not_enable_external_helper(interactive_history):
    root, git = interactive_history
    with pytest.raises(GitError):
        remotes.validate_remote_url("x://custom/helper")
    git("config", "url.ext::abc.pushInsteadOf", "short:")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(GitError):
            remotes.add_remote(repo, "origin", "short:repo")
        assert not git("remote")


def test_changes_during_remove_preflight_are_not_lost(interactive_history, monkeypatch):
    root, git = interactive_history
    git("remote", "add", "origin", "../bare.git")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        batch = repo._batch

        def edit(commands):
            if commands[0][:2] == ("config", "--local"):
                git("remote", "set-url", "origin", "../replacement.git")
            return batch(commands)

        monkeypatch.setattr(repo, "_batch", edit)
        with pytest.raises(GitError, match="changed"):
            remotes.remove_remote(repo, "origin")
        assert git("remote", "get-url", "origin") == "../replacement.git"
