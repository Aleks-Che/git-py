"""Per-file patch extraction must not read unrelated blobs."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pygit2
import pytest
from src.core.diff_parser import DiffLineType, parse_diff_lines
from src.core.exceptions import GitError
from src.core.file_diff import extract_file_patch, workdir_file_diff
from src.core.repository import RepositoryManager


def test_full_patch_maps_every_separated_change_once(committed_repo):
    repo = committed_repo.repo
    tip = repo.head.peel()
    path = Path(repo.workdir) / "hello.txt"

    def commit():
        return str(repo.create_commit(
            "HEAD", tip.author, tip.committer, "multi", repo.index.write_tree(), [repo.head.target],
        ))

    path.write_bytes(b"first\nremove\n" + b"kept\n" * 10 + b"last\n")
    committed_repo.stage_file(path.name)
    commit()
    path.write_bytes(b"insert\nfirst\n" + b"kept\n" * 10 + b"changed\n")
    compact = workdir_file_diff(committed_repo, path.name)
    limit = 2**31 - 1
    working = workdir_file_diff(committed_repo, path.name, context_lines=limit)
    committed_repo.stage_file(path.name)
    staged = workdir_file_diff(committed_repo, path.name, staged=True, context_lines=limit)
    committed = committed_repo.get_commit_file_diff_text(commit(), path.name, limit)

    def changes(patch):
        return [row for row in parse_diff_lines(patch)
                if row.line_type in (DiffLineType.ADDITION, DiffLineType.DELETION)]

    assert compact.count("\n@@ ") == 2
    for full in (working, staged, committed):
        assert full.count("\n@@ ") == 1
        assert full.splitlines().count(" kept") == 10
        assert changes(full) == changes(compact)


@pytest.mark.parametrize("interactive_history", ["sha256"], indirect=True)
def test_sha256_unstaged_diff_preserves_stat_metadata(interactive_history):
    root, git = interactive_history
    git("config", "diff.autoRefreshIndex", "true")
    (root / "copied").write_bytes((root / "one").read_bytes())
    git("update-index", "--add", "--cacheinfo", "100644", git("rev-parse", ":one"), "copied")
    index = root / ".git/index"
    before = index.read_bytes()
    manager = RepositoryManager(str(root))
    try:
        assert not workdir_file_diff(manager, "copied")
        assert index.read_bytes() == before
    finally:
        manager.close()


def test_only_selected_delta_materializes_patch():
    class Diff:
        deltas = [
            SimpleNamespace(old_file=SimpleNamespace(path=old), new_file=SimpleNamespace(path=new))
            for old, new in [('huge.bin', 'huge.bin'), ('before.txt', 'after.txt')]
        ]

        def __iter__(self):
            pytest.fail('Iterating patches loads unrelated file contents')

        def __getitem__(self, index):
            assert index == 1
            return SimpleNamespace(text='selected patch')

    assert extract_file_patch(Diff(), 'before.txt') == 'selected patch'
    assert extract_file_patch(Diff(), 'after.txt') == 'selected patch'
    assert extract_file_patch(Diff(), 'absent') == ''


def test_lazy_patch_errors_become_domain_errors():
    class Diff:
        deltas = [SimpleNamespace(
            old_file=SimpleNamespace(path='file'), new_file=SimpleNamespace(path='file'),
        )]

        def __getitem__(self, _index):
            raise pygit2.GitError('cannot read blob')

    with pytest.raises(GitError, match='cannot read blob'):
        extract_file_patch(Diff(), 'file')


def test_newborn_staged_diff_reads_index_version(tmp_git_repo):
    manager = RepositoryManager(str(tmp_git_repo))
    path = tmp_git_repo / 'new.txt'
    path.write_text('staged\n')
    manager.repo.index.add('new.txt')
    manager.repo.index.write()
    path.write_text('unstaged\n')
    text = workdir_file_diff(manager, 'new.txt', staged=True)
    assert '+staged' in text
    assert '+unstaged' not in text


def test_untracked_binary_is_not_decoded_as_text(tmp_git_repo, monkeypatch):
    manager = RepositoryManager(str(tmp_git_repo))
    (tmp_git_repo / 'new.bin').write_bytes(b'\0' + b'x' * 100_000)

    def unexpected(*_args, **_kwargs):
        pytest.fail('Binary detection must only read a small prefix')

    monkeypatch.setattr(Path, 'read_bytes', unexpected)
    monkeypatch.setattr(Path, 'read_text', unexpected)
    assert 'Binary file' in workdir_file_diff(manager, 'new.bin')
