"""Mixed local/SSH tab identities, selection and local-only path compatibility."""

from dataclasses import replace

from src.core.remote.target import SshTarget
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


def test_locked_clone_preserves_selection_and_entries_until_explicit_unlock(tmp_path):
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
