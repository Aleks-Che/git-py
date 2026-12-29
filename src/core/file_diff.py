"""Read per-file patches without materializing unrelated file contents."""
from __future__ import annotations

import os
from pathlib import Path

import pygit2

from src.core.exceptions import GitError
from src.core.name_status import file_pathspecs
from src.core.repository import RepositoryManager

# Full-document callers may request INT_MAX. libgit2's hunk merging uses
# twice the context width and can emit overlapping copies of the entire file
# if that calculation overflows. Keep the low 16 bits set for pygit2
# tree-to-tree bindings that narrow the option to an unsigned short.
MAX_PATCH_CONTEXT = (1 << 28) - 1


def extract_file_patch(diff: pygit2.Diff, path: str) -> str:
    """Inspect cheap deltas first: iterating Diff itself builds every patch."""
    normalized = path.casefold() if os.name == "nt" else path
    pieces = []
    try:
        for index, delta in enumerate(diff.deltas):
            paths = (delta.old_file.path or "", delta.new_file.path or "")
            if os.name == "nt":
                paths = tuple(item.casefold() for item in paths)
            if normalized in paths:
                pieces.append(diff[index].text or "")
    except (pygit2.GitError, KeyError, ValueError) as exc:
        raise GitError(f"Failed to diff {path!r}: {exc}") from exc
    return "".join(pieces)


def workdir_file_diff(
    manager: RepositoryManager, path: str, staged: bool = False, context_lines: int = 3,
) -> str:
    """Compare HEAD to the index or the index to the worktree, as selected."""
    context_lines = min(context_lines, MAX_PATCH_CONTEXT)
    if manager.cli:
        args = [
            "-c", "diff.autoRefreshIndex=false", "diff", "--no-ext-diff", "--no-textconv",
            "--no-color", f"-U{context_lines}",
        ]
        if staged:
            args.append("--cached")
        elif manager.get_raw_status().get(path) == pygit2.GIT_STATUS_WT_NEW:
            return manager.cli.git(*args, "--no-index", "--", os.devnull, path,
                                   allowed=(0, 1)).decode("utf-8", "replace")
        return manager.cli.text("--no-literal-pathspecs", *args, "--", *file_pathspecs(path))
    repo = manager.repo
    full = Path(repo.workdir) / path if repo.workdir else None
    try:
        if full is not None and not staged:
            try:
                with full.open("rb") as stream:
                    binary = b"\0" in stream.read(8192)
            except OSError:
                binary = False
            if binary:
                return f"Binary file {path} differs from the index.\n"

        repo.index.read(force=True)
        if not staged:
            if path not in repo.index:
                if full is None or not full.exists():
                    return f"New file: {path} (not found on disk)\n"
                content = full.read_text(encoding="utf-8", errors="replace")
                lines = content.splitlines() or [""]
                added = "\n".join(f"+{line}" for line in lines)
                return (
                    f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
                    f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
                    f"{added}\n"
                )

            return extract_file_patch(repo.diff(context_lines=context_lines), path)
        base = (
            repo[repo.TreeBuilder().write()] if repo.head_is_unborn
            else repo.head.peel(pygit2.Commit).tree
        )
        # Tree.diff_to_index ignores the context option on some pygit2 versions.
        # The index binding calls git_diff_tree_to_index with explicit options.
        return extract_file_patch(repo.index.diff_to_tree(base, context_lines=context_lines), path)
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Failed to diff {path!r}: {exc}") from exc


def read_workdir_file_diff(
    repo_path: str, path: str, staged: bool, context_lines: int,
) -> str:
    """Open a worker-owned handle; never share the GUI's repository with a thread."""
    manager = RepositoryManager(repo_path)
    try:
        return workdir_file_diff(manager, path, staged, context_lines)
    finally:
        manager.close()
