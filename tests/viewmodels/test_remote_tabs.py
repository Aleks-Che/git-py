"""Mixed local/SSH tab identities, selection and local-only path compatibility."""

from dataclasses import replace

import pytest
from src.core.remote.target import SshTarget
from src.utils.config import load_config, save_config
from src.viewmodels import repo_tabs_viewmodel
from src.viewmodels.repo_tabs_viewmodel import RepoTab, RepoTabViewModel


def test_remote_paths_never_go_through_local_filesystem(monkeypatch, tmp_path):
    vm = RepoTabViewModel()
    local = tmp_path.resolve().as_posix()
    remote = "~/Код проекта/Lib"
    original = repo_tabs_viewmodel.Path

    def local_only(path):
        assert path != remote
        return original(path)

    monkeypatch.setattr(repo_tabs_viewmodel, "Path", local_only)
    paths = []
    vm.tabs_changed.connect(paths.append)
    target = SshTarget(host="build", user="dev", port=2222, identity_file="private/key")
    assert vm.add_remote_tab(target, remote) == 0
    tab = vm.active_tab
    assert tab.kind == "remote"
    assert tab.path == remote
    assert tab.target == replace(target, identity_file="")
    assert target.identity_file == "private/key"
    assert tab.label == f"dev@build:2222:{remote}"
    assert vm.active_path is None
    assert vm.save_to_state() == {"paths": [], "active_path": None}

    assert vm.add_tab(local) == 1
    assert vm.entries == (tab, RepoTab(local))
    assert vm.active_tab.kind == "local"
    assert vm.active_path == vm.active_tab.key == local
    assert vm.add_remote_tab(replace(target, identity_file="another/key"), remote) == 0
    assert vm.count == 2
    assert paths == [[], [local]]
    assert vm.tabs == [local]
    saved = vm.save_to_state()
    assert saved == {"paths": [local], "active_path": None}
    vm.load_from_state(**saved)
    assert vm.entries == (RepoTab(local),)
    assert vm.active_path == local


def test_ssh_identity_distinguishes_alias_endpoint_and_case_sensitive_path():
    vm = RepoTabViewModel()
    target = SshTarget(host="host")
    for i, (endpoint, path) in enumerate((
        (target, "/repo"),
        (replace(target, from_config=True), "/repo"),
        (replace(target, user="git"), "/repo"),
        (replace(target, port=2022), "/repo"),
        (replace(target, host="other"), "/repo"),
        (target, "/Repo"),
        (replace(target, host="::1"), "/repo"),
    )):
        assert vm.add_remote_tab(endpoint, path) == i
        assert vm.active_tab.target == endpoint
    assert vm.active_tab.label == "[::1]:/repo"
    assert len({tab.key for tab in vm.entries}) == vm.count == 7
    assert vm.add_remote_tab(target, "/repo") == 0
    assert vm.active_tab is vm.entries[0]


def test_mixed_reorder_and_close_do_not_confuse_same_path_or_change_active_tab(tmp_path):
    vm = RepoTabViewModel()
    local = tmp_path.resolve().as_posix()
    other = (tmp_path / "other").resolve().as_posix()
    vm.add_tab(local)
    vm.add_remote_tab(SshTarget(host="build"), local)
    vm.add_tab(other)
    vm.add_remote_tab(SshTarget(host="dev"), local)
    first, build, second, dev = vm.entries
    changes = []
    vm.active_tab_changed.connect(lambda index: changes.append((index, vm.active_tab)))
    vm.move_tab(3, 0)
    vm.move_tab(3, 0)
    assert changes == [(0, dev), (1, dev)]
    assert vm.entries == (second, dev, first, build)
    assert vm.save_to_state() == {"paths": [other, local], "active_path": None}
    vm.close_to_right(1)
    assert vm.entries == (second, dev)
    vm.remove_tab(0)
    assert vm.active_tab == dev
    assert vm.tabs == []
    vm.add_tab(local)
    vm.close_others(0)
    assert vm.active_tab == dev
    assert vm.active_path is None
    vm.remove_tab(0)
    assert changes[-1] == (-1, None)


def test_explicit_freeze_preserves_selection_and_entries_until_unlock(tmp_path):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    target = SshTarget(host="dev")
    vm.add_remote_tab(target, "/srv/a")
    before = vm.entries
    active = vm.active_tab
    events = []
    vm.tabs_changed.connect(events.append)
    vm.active_tab_changed.connect(events.append)
    vm.set_locked(True)
    assert vm.locked
    vm.set_active_tab(0)
    vm.set_active_tab(-1)
    assert vm.add_tab(str(tmp_path / "new")) == -1
    assert vm.add_tab(str(tmp_path)) == -1
    assert vm.add_remote_tab(target, "/srv/b") == -1
    vm.move_tab(1, 0)
    vm.remove_tab(1)
    vm.close_others(0)
    vm.close_to_right(0)
    vm.clear()
    vm.load_from_state([], None)
    assert events == []
    assert vm.active_tab is active
    assert vm.entries == before
    vm.set_locked(False)
    assert vm.add_remote_tab(target, "/srv/b") == 2
    assert vm.active_tab.path == "/srv/b"


@pytest.mark.parametrize("selected", [-1, 0, 1, 2])
def test_restore_activates_at_most_one_tab_and_keeps_remote_paths_literal(
    tmp_path, monkeypatch, selected,
):
    source = RepoTabViewModel()
    local = tmp_path.resolve().as_posix()
    path = "~/Проекты/Repo's & <dir>"
    destination = SshTarget("host", "dev", 2222, identity_file="private/key")
    source.add_tab(local)
    source.add_remote_tab(destination, path)
    source.add_remote_tab(replace(destination, from_config=True), path)
    source.move_tab(2, 0)
    source.set_active_tab(selected)
    config = {"theme": "light"}
    source.save_to_config(config)
    assert config["recent_repos"] == [local]
    assert config["active_repo"] == (local if selected == 1 else None)
    assert config["active_repo_tab"] == selected
    settings = tmp_path / "settings.json"
    save_config(settings, config)
    assert "private/key" not in settings.read_text(encoding="utf-8")

    original = repo_tabs_viewmodel.Path

    def local_only(value):
        assert value != path
        return original(value)

    def no_connection(*args, **kwargs):
        pytest.fail("Restoring tab metadata must not contact an SSH server")

    monkeypatch.setattr(repo_tabs_viewmodel, "Path", local_only)
    monkeypatch.setattr("src.utils.config.Path", local_only)
    monkeypatch.setattr("src.core.remote.transport.SshTransport.__init__", no_connection)
    restored = RepoTabViewModel()
    notifications = []
    restored.entries_changed.connect(lambda old, new: notifications.append((old, new)))
    restored.tabs_changed.connect(notifications.append)
    restored.active_tab_changed.connect(notifications.append)
    data = load_config(settings)
    assert data["theme"] == "light"
    restored.load_from_config(data)
    assert restored.entries == source.entries
    assert restored.active_tab == source.active_tab
    assert notifications == [((), source.entries), [local], selected]


def test_background_clone_adds_once_without_stealing_selection(tmp_path):
    vm = RepoTabViewModel()
    target = SshTarget("dev")
    changes = []
    vm.active_tab_changed.connect(changes.append)
    assert vm.add_remote_tab(target, "/initial", activate=False) == 0
    first = vm.active_tab
    assert vm.add_tab(str(tmp_path), activate=False) == 1
    assert vm.add_remote_tab(target, "/clone", activate=False) == 2
    assert vm.add_tab(str(tmp_path), activate=False) == 1
    assert vm.add_remote_tab(target, "/clone", activate=False) == 2
    assert changes == [0] and vm.active_tab is first
    assert vm.count == 3
    vm.set_active_tab(-1)
    assert vm.add_tab(str(tmp_path), activate=False) == 1
    assert changes == [0, -1, 1]


@pytest.mark.parametrize(("operation", "args", "expected", "checked", "active"), [
    ("remove_tab", (1,), [0, 1, 2, 3], [1], 3),
    ("remove_tab", (3,), [0, 1, 2], [3], 2),
    ("close_others", (2,), [1, 2], [0, 1, 3], 2),
    ("close_to_right", (0,), [0, 1], [1, 2, 3], 0),
    ("clear", (), [1], [0, 1, 2, 3], 1),
])
def test_guard_checks_each_closing_session_and_keeps_only_blocked_tabs(
    tmp_path, operation, args, expected, checked, active,
):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget("dev"), "/busy")
    vm.add_tab(str(tmp_path / "b"))
    vm.add_remote_tab(SshTarget("dev"), "/idle")
    before = vm.entries
    calls = []

    def allow_close(tab):
        calls.append(tab)
        return tab is not before[1]

    vm.set_close_guard(allow_close)
    vm.set_active_tab(1)
    assert not vm.locked and vm.active_tab is before[1]
    vm.set_active_tab(3)
    events = []
    vm.entries_changed.connect(lambda old, new: events.append((old, new, vm.active_tab)))
    vm.active_tab_changed.connect(events.append)
    getattr(vm, operation)(*args)
    after = tuple(before[i] for i in expected)
    assert vm.entries == after
    assert vm.active_tab is before[active]
    assert calls == [before[i] for i in checked]
    assert events == ([] if after == before else [
        (before, after, before[active]), expected.index(active),
    ])
    vm.set_close_guard(None)
    vm.clear()
    assert not vm.entries and vm.active_index == -1


def test_guard_preserves_busy_selection_during_reorder_batch_close_and_restore(tmp_path):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget("dev"), "/busy")
    busy = vm.active_tab
    vm.set_close_guard(lambda tab: tab is not busy)
    vm.move_tab(1, 0)
    vm.add_remote_tab(SshTarget("dev"), "/idle", activate=False)
    vm.close_others(1)
    assert vm.active_tab is busy and vm.count == 2
    vm.load_from_state([], None)
    assert vm.active_tab is busy and vm.count == 2
    vm.clear()
    assert vm.active_tab is busy and vm.count == 1


def test_cancel_close_if_a_confirmation_nested_event_loop_reordered_tabs():
    vm = RepoTabViewModel()
    vm.add_remote_tab(SshTarget("dev"), "/a")
    vm.add_remote_tab(SshTarget("dev"), "/b")
    first, second = vm.entries
    guarded = []

    def reorder(tab):
        guarded.append(tab)
        vm.move_tab(1, 0)
        return True

    vm.set_close_guard(reorder)
    vm.clear()
    assert guarded == [first]
    assert vm.entries == (second, first)
    assert vm.active_tab is second


def test_closing_dirty_background_editor_restores_the_original_selection(tmp_path):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget("dev"), "/active")
    vm.add_tab(str(tmp_path / "edited"))
    vm.add_remote_tab(SshTarget("dev"), "/other")
    vm.set_active_tab(1)
    selected = vm.active_tab

    def finish_editing(tab):
        vm.set_active_tab(vm.entries.index(tab))
        return True

    vm.set_close_guard(finish_editing)
    vm.remove_tab(2)
    assert vm.active_tab is selected


def test_even_a_pasted_url_passed_directly_to_the_tab_model_is_never_serialized():
    vm = RepoTabViewModel()
    vm.add_remote_tab(SshTarget("dev"), "https://user:secret@host/repo")
    vm.add_remote_tab(SshTarget("other"), "~/safe")
    config = {}
    vm.save_to_config(config)
    assert "secret" not in str(config)
    assert config["active_repo_tab"] == 0
    assert config["repo_tabs"][0]["path"] == "~/safe"


def test_unselected_ssh_tabs_stay_dormant_on_reorder_and_close():
    vm = RepoTabViewModel()
    vm.load_from_config({
        "repo_tabs": [{"kind": "remote", "host": "build", "path": p} for p in ("/a", "/b", "/c")],
        "active_repo_tab": False,
    })
    assert vm.count == 3 and vm.active_index == -1
    active = []
    vm.active_tab_changed.connect(active.append)
    vm.move_tab(0, 1)
    vm.close_to_right(1)
    vm.close_others(0)
    assert vm.count == 1 and vm.active_tab is None
    vm.remove_tab(0)
    assert all(index == -1 for index in active)
