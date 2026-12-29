"""Guard one explicit remote ref, its local checkout and the inverse transition."""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import pygit2

from src.core.branch_transition import Upstream, local_tip, switch_branch, upstream
from src.core.checkout import CheckoutChange, _destination
from src.core.discard import DiscardScope, discard_files, tracked_versions
from src.core.exceptions import GitError, InvalidRefError
from src.core.head_state import HeadState, read_head, require_idle
from src.core.pull_strategy import _fetch_version, _hidden_entries
from src.core.repository import RepositoryManager
from src.core.status import read_status

_ERRORS = (KeyError, ValueError, OSError, TypeError, pygit2.GitError)
_CHANGED = "The branch, index or working files changed. Review the checkout again."


@dataclass(frozen=True)
class FetchTarget:
    remote: str
    branch: str
    tracking_ref: str
    previous: tuple[int, int, int] | None

    @property
    def refspec(self) -> str:
        return f"+refs/heads/{self.branch}:{self.tracking_ref}"


def prepare_fetch(manager: RepositoryManager, source: str) -> FetchTarget:
    """Only fetch a single, fully qualified ref from a configured remote."""
    remote, _, branch = source.partition("/")
    ref = f"refs/remotes/{source}"
    repo = manager.repo
    try:
        if (not branch or not remote or remote.startswith("-")
                or not pygit2.reference_is_valid_name(ref)
                or not pygit2.reference_is_valid_name(f"refs/heads/{branch}")):
            raise InvalidRefError(f"Invalid remote branch: {source!r}")
        if any(
            name and "/" in name and source.startswith(name + "/") for name in repo.remotes.names()
        ):
            raise InvalidRefError(f"Cannot unambiguously identify the remote for {source!r}.")
        return FetchTarget(remote, branch, ref, _fetch_version(Path(repo.path) / "FETCH_HEAD"))
    except _ERRORS as exc:
        raise GitError(f"Cannot fetch {source!r}: {exc}") from exc


def fetched_tip(manager: RepositoryManager, target: FetchTarget) -> str:
    """A missing remote branch can leave an older tracking ref on disk."""
    repo = manager.repo
    try:
        oid = repo.lookup_reference(target.tracking_ref).target
        path = Path(repo.path) / "FETCH_HEAD"
        if (isinstance(oid, pygit2.Oid) and isinstance(repo[oid], pygit2.Commit)
                and _fetch_version(path) not in (None, target.previous)):
            with path.open("rb") as stream:
                if stream.read(len(str(oid)) + 1) == str(oid).encode("ascii") + b"\t":
                    return str(oid)
    except _ERRORS as exc:
        raise GitError(f"Cannot resolve {target.tracking_ref}: {exc}") from exc
    raise GitError(f"Cannot verify the fetched branch {target.tracking_ref}. Fetch again.")


@dataclass(frozen=True)
class CheckoutReview:
    directory: Path
    git_dir: Path
    source: str
    head: HeadState
    local: str | None
    upstream: Upstream
    discard: DiscardScope | None = None

    @property
    def branch(self) -> str:
        return self.source.split("/", 1)[1]


@dataclass(frozen=True)
class FetchedCheckout:
    before: CheckoutReview
    after: CheckoutReview
    diverged: bool


def review_checkout(
    manager: RepositoryManager, source: str, *, force: bool,
) -> CheckoutReview:
    """The UI confirms these exact tracked versions. Untracked files are never discarded."""
    repo = manager.repo
    try:
        if not repo.workdir or "/" not in source:
            raise GitError("Remote checkout requires a working directory and remote branch.")
        require_idle(repo)
        branch = source.split("/", 1)[1]
        local = local_tip(repo, branch)
        head = read_head(repo)
        discard = None
        if force and local is not None:
            repo.index.read(force=True)
            if repo.index.conflicts or _hidden_entries(manager):
                raise GitError("Resolve conflicts or hidden index entries before resetting.")
            status = tuple(sorted(
                (path, flags) for path, flags in read_status(repo).items()
                if flags != pygit2.GIT_STATUS_WT_NEW
            ))
            if status:
                versions = tracked_versions(repo, tuple(path for path, _ in status))
                discard = DiscardScope(repo.head.shorthand, status, versions)
        return CheckoutReview(
            Path(repo.workdir).resolve(), Path(repo.path).resolve(), source, head, local,
            upstream(repo, branch), discard,
        )
    except _ERRORS as exc:
        raise GitError(f"Cannot review checkout of {source!r}: {exc}") from exc


def _publish(
    manager: RepositoryManager, before: CheckoutReview, after: CheckoutReview,
) -> None:
    """Use SAFE checkout for files, then change only the reviewed branch and upstream."""
    name = before.branch
    if review_checkout(manager, before.source, force=bool(before.discard)) != before:
        raise GitError(_CHANGED)
    # Discard only confirmed tracked paths, with a temporary rollback copy until
    # the complete transition succeeds. Never save those bytes in command history.
    discarded = None
    if before.discard:
        paths = tuple(path for path, _ in before.discard.status)
        limit = sum(
            (before.directory / path).stat().st_size for path in paths
            if (before.directory / path).is_file()
        )
        discarded = discard_files(manager, paths, limit, before.head.oid, before.discard)
    try:
        switch_branch(
            manager, CheckoutChange(before.directory, before.head, after.head), name,
            before.local, after.local, tracking=(before.upstream, after.upstream),
        )
    except GitError as exc:
        try:
            if discarded:
                discarded.apply(manager, undo=True)
        except (GitError, *_ERRORS) as error:
            raise GitError(f"{exc} Cannot safely restore the checkout: {error}") from exc
        raise


def apply_checkout(
    manager: RepositoryManager, review: CheckoutReview, fetched: str, *, force: bool,
) -> FetchedCheckout:
    repo = manager.repo
    try:
        remote, branch = review.source.split("/", 1)
        local = review.local
        diverged = bool(
            local and local != fetched and not repo.descendant_of(fetched, local)
        )
        target = local if diverged and not force else fetched
        ref = f"refs/heads/{branch}"
        after = replace(
            review, head=HeadState(target, ref), local=target,
            upstream=(remote, ref), discard=None,
        )
        _publish(manager, review, after)
        # A prior destructive approval never applies to Redo.
        return FetchedCheckout(replace(review, discard=None), after, diverged and not force)
    except _ERRORS as exc:
        raise GitError(f"Cannot check out {review.source!r}: {exc}") from exc


def undo_checkout(manager: RepositoryManager, change: FetchedCheckout) -> CheckoutReview:
    """Restore the old local ref and upstream, following a different original branch."""
    before = change.before
    try:
        if not before.head.oid:
            raise GitError("Cannot restore an unborn branch after remote checkout.")
        if before.head.branch and before.head.branch != before.branch:
            before = replace(before, head=_destination(manager.repo, before.head.branch, False))
        _publish(manager, change.after, before)
        return before
    except _ERRORS as exc:
        raise GitError(f"Cannot undo remote checkout: {exc}") from exc

