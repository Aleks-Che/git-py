"""Real Git reads through a worker-owned LocalTransport instead of an SSH server."""
from __future__ import annotations

import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event, get_ident

import pytest
from src.core.exceptions import AuthError, NetworkError, SshConnectionError
from src.core.models import FileChange, FileContent, FileStatus
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.viewmodels import remote_repository_viewmodel as remote
from src.viewmodels.graph_viewmodel import WIP_SHA
from src.viewmodels.repo_tabs_viewmodel import RepoTab

_SERVER = SshTarget("server", user="dev", port=2222, from_config=True)
_TAB = RepoTab("~/linear history", _SERVER)


@dataclass
class _Session:
    vm: remote.RemoteRepositoryViewModel
    clients: list[LocalTransport] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    busy: list[bool] = field(default_factory=list)
    graphs: list[list[dict]] = field(default_factory=list)
    updates: list[tuple[RepoTab, str | None, int]] = field(default_factory=list)

    def received(self):
        if self.vm.snapshot:
            self.updates.append((self.vm.tab, self.vm.snapshot.head[0], get_ident()))

    def idle(self):
        # Also drain invalidated requests whose results must not reach the VM.
        return not self.vm.busy and not self.vm._history._workers and not self.vm._detail._workers


@pytest.fixture
def session(qtbot, tmp_path, monkeypatch, request):
    class Reader(LocalTransport):
        def __init__(self, target, path, *, control_master):
            super().__init__(tmp_path / path.removeprefix("~/"))
            self.target = target
            self.options = (path, control_master)
            self.worker = get_ident()
            self.calls = []
            state.clients.append(self)

        def _read_many(self, commands, seconds, data):
            self.calls.append((get_ident(), seconds, [args[0] for args in commands]))
            return super()._read_many(commands, seconds, data)

    monkeypatch.setattr(remote, "SshTransport", Reader)
    vm = remote.RemoteRepositoryViewModel({
        "remote_call_timeout_s": 17, "remote_control_master": False, "graph_history_limit": 2,
        **getattr(request, "param", {}),
    })
    state = _Session(vm)
    vm.graph.graph_updated.connect(state.graphs.append)
    vm.snapshot_changed.connect(state.received)
    vm.error_occurred.connect(state.errors.append)
    vm.busy_changed.connect(state.busy.append)
    yield state
    vm.deactivate()
    qtbot.waitUntil(state.idle, timeout=10000)


@contextmanager
def _hold_first_result(monkeypatch, *, fail=False):
    """Block after a real read completes, but before its outcome reaches Qt."""
    ready, release = Event(), Event()
    original = LocalTransport.close

    def delayed(client):
        original(client)
        if not ready.is_set():
            ready.set()
            if not release.wait(10):
                raise TimeoutError("Test did not release the reader")
            if fail:
                raise NetworkError("Old server disconnected")

    with monkeypatch.context() as patch:
        patch.setattr(LocalTransport, "close", delayed)
        try:
            yield ready
        finally:
            release.set()


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_snapshot_groups_branches_and_worker_options(qtbot, interactive_history, session):
    root, git = interactive_history
    history = git("rev-list", "HEAD").splitlines()
    git("branch", "topic", "HEAD~1")
    git("tag", "v1", "HEAD")
    git("remote", "add", "origin", "https://example.invalid/team/project.git")
    git("update-ref", "refs/remotes/origin/upstream", history[1])
    (root / "one").write_bytes(b"stash draft\n")
    git("stash", "push", "-qm", "draft")
    stash = git("rev-parse", "refs/stash")
    (root / "one").write_bytes(b"index\n")
    git("add", "one")
    (root / "one").write_bytes(b"worktree\n")
    (root / "two").unlink()
    (root / "Пример [1].txt").write_bytes(b"new")
    before_index = (root / ".git/index").read_bytes()
    vm = session.vm
    vm.activate(_TAB)
    assert vm.busy and vm.snapshot is None
    vm.refresh()
    qtbot.waitUntil(session.idle)
    assert not session.errors
    assert session.busy == [True, False]
    assert session.updates == [(_TAB, history[0], get_ident())]
    client, = session.clients
    assert client.target == _SERVER and client.options == (_TAB.path, False)
    assert client.worker != get_ident() and client._closed
    assert 1 <= len(client.calls) <= 3
    assert all(t == client.worker and timeout == 17 for t, timeout, _ in client.calls)
    assert vm.snapshot.head == (history[0], "main")
    assert not vm.snapshot.operation
    assert vm.snapshot.total == 4 and vm.snapshot.limit == 2
    assert vm.graph.truncated_count == 2
    rows = session.graphs[-1]
    assert rows == vm.snapshot.rows
    assert [r["sha"] for r in rows if r["kind"] == "commit"] == history[:2]
    assert [r["sha"] for r in rows if r["kind"] == "stash"] == [stash]
    assert rows[0]["sha"] == WIP_SHA and rows[0]["uncommitted_count"] == 3
    assert vm.branches.current_branch_name() == "main"
    assert vm.branches.branch_tips() == {
        "refs/heads/main": history[0], "refs/heads/topic": history[1],
        "refs/remotes/origin/upstream": history[1],
    }
    assert [tag.name for tag in vm.branches.tags()] == ["v1"]
    assert [item.name for item in vm.branches.remotes()] == ["origin"]
    assert [item.sha for item in vm.branches.stash_list()] == [stash]
    assert vm.groups["Staged"] == [FileChange("one", FileStatus.MODIFIED)]
    assert {item.path: item.status for item in vm.groups["Unstaged"]} == {
        "one": FileStatus.MODIFIED, "two": FileStatus.DELETED,
        "Пример [1].txt": FileStatus.UNTRACKED,
    }
    assert (root / ".git/index").read_bytes() == before_index
    vm.deactivate()
    assert session.graphs[-1] == [] and not vm.branches.branch_tips() and not vm.groups
    assert vm.tab is vm.snapshot is vm.commit is vm.preview is None


@pytest.mark.parametrize("session", [{"graph_history_limit": 1}], indirect=True)
def test_reveal_hidden_graph_parent_in_same_ssh_snapshot(qtbot, interactive_history, session):
    _, git = interactive_history
    history = git("rev-list", "HEAD").splitlines()
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    assert len(vm.snapshot.rows) == 1
    git("commit", "--allow-empty", "-qm", "outside the snapshot")
    scrolled = []
    vm.graph.scroll_to_commit_requested.connect(scrolled.append)
    vm.graph.reveal_commit(history[-1])
    qtbot.waitUntil(session.idle, timeout=10000)
    assert not session.errors
    assert [row["sha"] for row in vm.snapshot.rows] == history
    assert vm.commit.sha == history[-1]
    assert scrolled == [history[-1]]
    assert all(c.worker != get_ident() and c._closed for c in session.clients)


def test_history_pages_pin_tips_until_refresh(qtbot, interactive_history, session):
    _, git = interactive_history
    history = git("rev-list", "HEAD").splitlines()
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    git("commit", "--allow-empty", "-qm", "arrived on the server")
    vm.graph.load_more_commits()
    vm.graph.load_more_commits()
    qtbot.waitUntil(session.idle)
    assert not session.errors
    assert [r["sha"] for r in vm.snapshot.rows] == history
    assert vm.snapshot.total == vm.snapshot.limit == 4
    assert vm.graph.truncated_count == 0
    vm.graph.load_more_commits()
    assert not vm.busy and len(session.clients) == 2
    assert "status" not in session.clients[1].calls[0][2]
    vm.refresh()
    qtbot.waitUntil(session.idle)
    assert vm.snapshot.limit == 4 and vm.snapshot.total == 5
    assert vm.snapshot.head == (git("rev-parse", "HEAD"), "main")
    assert vm.graph.truncated_count == 1
    assert len(session.clients) == 3 and all(c._closed for c in session.clients)


@pytest.mark.parametrize("session", [{
    "remote_call_timeout_s": 23, "remote_control_master": True, "graph_history_limit": 1,
}], indirect=True)
def test_busy_spans_both_workers_when_a_preview_closes_during_pagination(
    qtbot, interactive_history, session, monkeypatch,
):
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    assert vm.snapshot.limit == 1 and vm.graph.truncated_count == 3
    session.busy.clear()
    with _hold_first_result(monkeypatch) as ready:
        vm.graph.load_more_commits()
        qtbot.waitUntil(ready.is_set)
        vm.open_file("one", content=True)
        vm.close_preview()
        assert vm.busy and session.busy == [True]
    qtbot.waitUntil(session.idle)
    assert not session.errors and not vm.preview
    assert session.busy == [True, False]
    assert vm.snapshot.limit == 2 and vm.graph.truncated_count == 2
    assert len(session.clients) == 3
    assert all(c.options == (_TAB.path, True) and c._closed for c in session.clients)
    assert all(seconds == 23 for c in session.clients for _, seconds, _ in c.calls)


@pytest.mark.parametrize("operation", ["merge", "rebase"])
def test_conflicts_are_read_only_and_grouped_once(
    qtbot, interactive_history, session, operation,
):
    root, git = interactive_history
    git("checkout", "-qb", "side", "HEAD~1")
    (root / "two").write_bytes(b"conflicting on side\n")
    git("add", "two")
    git("commit", "-qm", "side")
    result = subprocess.run(
        ["git", "-C", str(root), operation, "main"], capture_output=True, check=False,
    )
    assert result.returncode == 1 and git("ls-files", "-u")
    before = (root / "two").read_bytes()
    session.vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    assert not session.errors
    assert session.vm.snapshot.operation == f"{operation.title()} in progress"
    assert session.vm.groups == {"Conflicts": [FileChange("two", FileStatus.CONFLICTED)]}
    assert (root / "two").read_bytes() == before
    assert git("ls-files", "-u")


def test_unborn_detached_and_local_tab_switch(qtbot, interactive_history, session, tmp_path):
    _, git = interactive_history
    subprocess.run(["git", "init", "-q", "-b", "new", str(tmp_path / "empty")], check=True)
    vm = session.vm
    vm.activate(RepoTab("~/empty", _SERVER))
    qtbot.waitUntil(session.idle)
    assert not session.errors
    assert vm.snapshot.head == (None, None)
    assert vm.snapshot.total == 0 and not vm.snapshot.rows and not vm.groups
    git("checkout", "--detach", "-q", "HEAD~1")
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    assert not session.errors
    assert vm.snapshot.head == (git("rev-parse", "HEAD"), "HEAD")
    assert vm.branches.current_branch_name() == "HEAD"
    vm.activate(RepoTab(str(tmp_path)))
    assert not vm.tab and not vm.snapshot and not vm.busy
    assert len(session.clients) == 2


@pytest.mark.parametrize("fail", [False, True])
def test_late_read_after_switch_cannot_replace_new_session(
    qtbot, interactive_history, session, monkeypatch, fail,
):
    _, git = interactive_history
    next_tab = RepoTab(_TAB.path, SshTarget("another-server"))
    vm = session.vm
    with _hold_first_result(monkeypatch, fail=fail) as ready:
        vm.activate(_TAB)
        qtbot.waitUntil(ready.is_set)
        git("commit", "--allow-empty", "-qm", "new checkout")
        vm.activate(next_tab)
        assert vm.tab == next_tab and vm.busy and not vm.snapshot
    qtbot.waitUntil(session.idle)
    assert not session.errors
    assert session.updates == [(next_tab, git("rev-parse", "HEAD"), get_ident())]
    assert vm.snapshot.rows[0]["subject"] == "new checkout"
    assert len(session.clients) == 2 and all(c._closed for c in session.clients)


@pytest.mark.parametrize("fail", [False, True])
def test_tab_closed_by_busy_listener_rejects_pending_result(
    qtbot, interactive_history, session, fail,
):
    vm = session.vm
    vm.busy_changed.connect(lambda busy: None if busy else vm.deactivate())
    vm.activate(RepoTab("~/missing", _SERVER) if fail else _TAB)
    qtbot.waitUntil(session.idle)
    assert not vm.tab and not vm.snapshot and not vm.groups
    assert not session.updates and not session.errors


@pytest.mark.parametrize("failure", [NetworkError("Server unavailable"), RuntimeError("secret")])
def test_read_errors_hide_unexpected_diagnostics_and_retry(
    qtbot, interactive_history, session, monkeypatch, failure,
):
    def fail(*args, **kwargs):
        raise failure

    vm = session.vm
    with monkeypatch.context() as patch:
        patch.setattr(LocalTransport, "run_batch", fail)
        vm.activate(_TAB)
        qtbot.waitUntil(session.idle)
    assert not vm.snapshot and not vm.groups and session.clients[0]._closed
    assert len(session.errors) == 1 and "secret" not in session.errors[0]
    if isinstance(failure, NetworkError):
        assert session.errors[0] == str(failure)
    vm.refresh()
    qtbot.waitUntil(session.idle)
    assert vm.snapshot and len(session.errors) == 1
    assert session.busy == [True, False, True, False]


def test_retry_delay_caps_resets_and_stops_on_auth_failure(qtbot, session, monkeypatch):
    vm = session.vm
    timer = vm._reconnect_timer
    failure = SshConnectionError("SSH disconnected.")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(LocalTransport, "run_batch", fail)
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    assert vm.offline and not timer.isActive() and not vm.auto_reconnect
    vm.apply_remote_settings({"remote_auto_reconnect": True})
    for delay in (5000, 10000, 20000, 40000, 60000, 60000):
        assert timer.isActive() and timer.interval() == delay
        # Advance only the single-shot timer. Every attempt still uses a real worker.
        with qtbot.waitSignal(vm.error_occurred):
            timer.start(1)
        qtbot.waitUntil(session.idle)
    assert len(session.clients) == 7
    vm.refresh()
    assert not timer.isActive()
    qtbot.waitUntil(session.idle)
    assert timer.isActive() and timer.interval() == 5000
    vm.apply_remote_settings({"remote_auto_reconnect": False})
    assert not timer.isActive() and vm.offline
    vm.apply_remote_settings({"remote_auto_reconnect": True})
    failure = AuthError("Access denied.")
    with qtbot.waitSignal(vm.error_occurred):
        timer.start(1)
    qtbot.waitUntil(session.idle)
    assert not timer.isActive() and not vm.offline and not vm.can_write
    assert session.errors[-1] == "Access denied."


@pytest.mark.parametrize("action", ["history", "details", "preview", "review"])
def test_loss_preserves_snapshot_and_disables_writes_until_full_read(
    qtbot, interactive_history, session, monkeypatch, action,
):
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    previous = vm.snapshot
    assert vm.can_write

    def disconnected(*args, **kwargs):
        raise SshConnectionError("SSH connection refused.")

    with monkeypatch.context() as patch:
        if action == "history":
            patch.setattr(remote.RemoteRepositoryManager, "get_all_history", disconnected)
            vm.refresh()
        else:
            patch.setattr(remote, "SshTransport", disconnected)
            if action == "details":
                vm.select_commit(previous.head[0])
            elif action == "preview":
                vm.open_file("one", content=True)
            else:
                vm.review_files("edit", ["one"])
        qtbot.waitUntil(session.idle)
        assert vm.offline and not vm.can_write and vm.snapshot is previous
        assert session.errors == ["SSH connection refused."] and not vm.pending_sha
        vm.open_file("one")
        vm.select_commit(previous.head[0])
        assert not vm.busy
    vm.refresh()
    qtbot.waitUntil(session.idle)
    assert not vm.offline and vm.can_write and vm.snapshot is not previous


@pytest.mark.parametrize("paginate", [False, True])
def test_read_started_before_disconnect_cannot_reenable_writes(
    qtbot, interactive_history, session, monkeypatch, paginate,
):
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    previous = vm.snapshot
    vm.apply_remote_settings({"remote_auto_reconnect": True})

    def disconnected(*args, **kwargs):
        raise SshConnectionError("SSH disconnected.")

    with _hold_first_result(monkeypatch) as ready:
        if paginate:
            vm.graph.load_more_commits()
        else:
            vm.refresh()
        qtbot.waitUntil(ready.is_set)
        with monkeypatch.context() as patch:
            patch.setattr(remote, "SshTransport", disconnected)
            vm.select_commit(previous.head[0])
            qtbot.waitUntil(lambda: vm.offline)
    qtbot.waitUntil(session.idle)
    assert vm.snapshot is previous and not vm.can_write and vm.offline
    assert vm._reconnect_timer.isActive()
    vm.refresh()
    qtbot.waitUntil(session.idle)
    assert vm.can_write and vm.snapshot is not previous and not vm.offline


@pytest.mark.parametrize("action", ["retry", "switch", "close_on_success"])
def test_connection_listener_can_retry_switch_or_close_during_delivery(
    qtbot, interactive_history, session, monkeypatch, action,
):
    vm = session.vm
    next_tab = RepoTab(_TAB.path, SshTarget("other-server"))
    transport = remote.SshTransport
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise SshConnectionError("SSH disconnected.")
        return transport(*args, **kwargs)

    def connection_changed():
        if vm.offline and action == "switch":
            vm.activate(next_tab)
        elif vm.offline and action == "retry":
            vm.refresh()
        elif not vm.offline and action == "close_on_success":
            vm.deactivate()

    monkeypatch.setattr(remote, "SshTransport", fail_once)
    vm.connection_changed.connect(connection_changed)
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    if action == "close_on_success":
        assert vm.offline
        vm.refresh()
        qtbot.waitUntil(session.idle)
        assert vm.tab is vm.snapshot is None
        assert not vm.branches.branch_tips() and session.graphs[-1] == []
    else:
        expected = next_tab if action == "switch" else _TAB
        assert vm.tab == expected and not vm.offline and vm.can_write
        assert [tab for tab, *_ in session.updates] == [expected]


def test_live_options_affect_new_workers_only(qtbot, interactive_history, session, monkeypatch):
    vm = session.vm
    with _hold_first_result(monkeypatch) as ready:
        vm.activate(_TAB)
        qtbot.waitUntil(ready.is_set)
        vm.apply_remote_settings({"remote_call_timeout_s": 31, "remote_control_master": True})
    qtbot.waitUntil(session.idle)
    vm.select_commit(vm.snapshot.head[0])
    qtbot.waitUntil(session.idle)
    vm.graph.load_more_commits()
    qtbot.waitUntil(session.idle)
    assert [client.options[1] for client in session.clients] == [False, True, True]
    assert [{seconds for _, seconds, _ in client.calls}
            for client in session.clients] == [{17}, {31}, {31}]


def test_invalid_path_never_opens_transport(qtbot, session):
    session.vm.activate(RepoTab("https://user:secret@example.invalid/repo", _SERVER))
    qtbot.waitUntil(session.idle)
    assert len(session.errors) == 1 and "secret" not in session.errors[0]
    assert not session.clients and not session.vm.snapshot


def test_commit_selection_and_each_wip_side_have_distinct_previews(
    qtbot, interactive_history, session,
):
    root, git = interactive_history
    head = git("rev-parse", "HEAD")
    (root / "two").write_bytes(b"index version\n")
    git("add", "two")
    (root / "two").write_bytes(b"working version\n")
    (root / "one").unlink()
    extra = "добавлен [1].bin"
    (root / extra).write_bytes(b"\0\xff")
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    before_index = (root / ".git/index").read_bytes()

    def preview(path, **options):
        vm.open_file(path, **options)
        assert vm.busy
        qtbot.waitUntil(session.idle)
        assert not session.errors
        assert vm.preview.path == path and vm.preview.staged == options.get("staged", False)
        return vm.preview

    staged = preview("two", staged=True)
    assert "-modify two\n+index version" in staged.patch and staged.content is None
    working = preview("two")
    assert "-index version\n+working version" in working.patch
    assert preview("two", staged=True, content=True).content == FileContent(b"index version\n")
    assert preview("two", content=True).content == FileContent(b"working version\n")
    assert preview("one", content=True).content == FileContent(b"modify one\n", True)
    assert preview(extra, content=True).content == FileContent(b"\0\xff")
    assert "Binary files" in preview(extra).patch
    vm.graph.select_commit(head)
    qtbot.waitUntil(session.idle)
    assert not session.errors and not vm.preview
    assert vm.commit.sha == head and vm.commit.message.strip() == "modify two"
    assert vm.groups == {"Changed files": [FileChange("two", FileStatus.MODIFIED)]}
    assert "-prerequisite\n+modify two" in preview("two").patch
    assert preview("two", content=True).content == FileContent(b"modify two\n")
    vm.graph.load_more_commits()
    qtbot.waitUntil(session.idle)
    assert vm.commit.sha == head and vm.preview.content.data == b"modify two\n"
    vm.graph.select_commit(WIP_SHA)
    assert not vm.busy and vm.preview is vm.commit is None
    assert vm.groups == vm.snapshot.groups
    assert all(c._closed and c.worker != get_ident() for c in session.clients)
    assert all(seconds == 17 for c in session.clients for _, seconds, _ in c.calls)
    assert (root / ".git/index").read_bytes() == before_index
    assert (root / "two").read_bytes() == b"working version\n"


def test_stash_and_root_selection_follow_explicit_revisions(qtbot, interactive_history, session):
    root, git = interactive_history
    initial = git("rev-parse", "HEAD~3")
    (root / "one").write_bytes(b"saved work\n")
    git("stash", "push", "-qm", "draft")
    stash = git("rev-parse", "refs/stash")
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    vm.select_commit(stash)
    qtbot.waitUntil(session.idle)
    assert not session.errors and vm.commit.sha == stash
    assert vm.groups == {"Changed files": [FileChange("one", FileStatus.MODIFIED)]}
    vm.open_file("one", content=True)
    qtbot.waitUntil(session.idle)
    assert vm.preview.content == FileContent(b"saved work\n")
    vm.select_commit(initial)
    qtbot.waitUntil(session.idle)
    assert not session.errors and vm.commit.sha == initial and not vm.commit.parents
    assert vm.groups["Changed files"] == [
        FileChange("one", FileStatus.NEW), FileChange("two", FileStatus.NEW),
    ]


@pytest.mark.parametrize("replace", ["wip", "close", "switch", "newer"])
def test_late_detail_is_discarded_after_navigation(
    qtbot, interactive_history, session, monkeypatch, replace,
):
    _, git = interactive_history
    latest, previous = git("rev-parse", "HEAD", "HEAD~1").splitlines()
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    selected, previews = [], []
    vm.selection_changed.connect(lambda: selected.append(vm.commit.sha if vm.commit else None))
    vm.preview_changed.connect(lambda: previews.append(vm.preview))
    with _hold_first_result(monkeypatch) as ready:
        if replace in ("wip", "newer"):
            vm.select_commit(latest)
        else:
            vm.open_file("two", content=True)
        qtbot.waitUntil(ready.is_set)
        if replace == "wip":
            vm.select_commit(WIP_SHA)
        elif replace == "newer":
            vm.select_commit(previous)
        elif replace == "switch":
            vm.activate(RepoTab(_TAB.path, SshTarget("other")))
        else:
            vm.close_preview()
    qtbot.waitUntil(session.idle)
    assert not session.errors and latest not in selected and not any(previews)
    if replace == "newer":
        assert vm.commit.sha == previous
    else:
        assert vm.commit is vm.preview is None


def test_bad_file_and_commit_can_be_retried_without_reopening(qtbot, interactive_history, session):
    _, git = interactive_history
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    initial = vm.snapshot
    vm.open_file("../secret", content=True)
    qtbot.waitUntil(session.idle)
    assert len(session.errors) == 1 and not vm.preview
    vm.select_commit("missing-commit-secret")
    qtbot.waitUntil(session.idle)
    assert len(session.errors) == 2 and not vm.commit
    assert all("secret" not in msg for msg in session.errors)
    vm.select_commit(git("rev-parse", "HEAD"))
    qtbot.waitUntil(session.idle)
    assert vm.snapshot is initial and vm.commit.sha == initial.head[0]
    assert len(session.errors) == 2 and all(c._closed for c in session.clients)


def test_selecting_another_commit_retires_old_files_immediately(
    qtbot, interactive_history, session, monkeypatch,
):
    _, git = interactive_history
    latest, previous = git("rev-parse", "HEAD", "HEAD~1").splitlines()
    vm = session.vm
    vm.activate(_TAB)
    qtbot.waitUntil(session.idle)
    vm.select_commit(latest)
    qtbot.waitUntil(session.idle)
    vm.open_file("one", content=True)
    qtbot.waitUntil(session.idle)
    assert vm.commit.sha == latest and vm.preview
    with _hold_first_result(monkeypatch) as ready:
        vm.select_commit(previous)
        qtbot.waitUntil(ready.is_set)
        assert vm.pending_sha == previous and not vm.groups and vm.preview is None
        vm.open_file("one", content=True)
    qtbot.waitUntil(session.idle)
    assert vm.commit.sha == previous and not vm.preview and not vm.pending_sha
    vm.select_commit("missing")
    qtbot.waitUntil(session.idle)
    assert len(session.errors) == 1
    assert not vm.pending_sha and not vm.commit and vm.groups == vm.snapshot.groups
