"""Project a parsed Git patch onto unified and aligned rows, without changing its actions."""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from itertools import zip_longest

from src.core.diff_parser import DiffLineType, ParsedDiffLine

_ADD = DiffLineType.ADDITION
_DELETE = DiffLineType.DELETION
_CONTEXT = DiffLineType.CONTEXT
_CHANGED = (_ADD, _DELETE)
_EOF = "\\ No newline at end of file"

# Limit both per-pair and whole-preview SequenceMatcher work. Very long lines
# still have their ordinary change colour and exact Git coordinates.
_MAX_INLINE_LENGTH = 512
_MAX_MATCH_COST = 600_000
_MAX_INLINE_RANGES = 2_000
_MAX_LINE_PAIRS = 128
Span = tuple[int, int]  # half-open Python character offsets including the patch prefix


@dataclass(frozen=True)
class DiffCell:
    source_index: int | None
    line: ParsedDiffLine
    spans: tuple[Span, ...] = ()

    @property
    def changed(self) -> bool:
        return self.line.line_type in _CHANGED


GAP = DiffCell(None, ParsedDiffLine(DiffLineType.EMPTY, "", None))


@dataclass(frozen=True)
class AlignedRow:
    left: DiffCell
    right: DiffCell


@dataclass(frozen=True)
class DiffAlignment:
    unified: tuple[DiffCell, ...] = ()
    rows: tuple[AlignedRow, ...] = ()
    ignored: int = 0

    def change_starts(self, split: bool) -> tuple[int, ...]:
        """One navigation stop per run, even for an unequal replacement."""
        starts = []
        previous = False
        for i, row in enumerate(self.rows if split else self.unified):
            cells = (row.left, row.right) if split else (row,)
            changed = any(c.changed for c in cells)
            if changed and not previous:
                starts.append(i)
            if not any(c.line.text == _EOF for c in cells):
                previous = changed
        return tuple(starts)


@dataclass
class InlineBudget:
    """Bound character comparisons and highlighting across a whole preview."""

    cost: int = _MAX_MATCH_COST
    ranges: int = _MAX_INLINE_RANGES
    pairing: int = _MAX_MATCH_COST

    def compare(
        self, old: str, new: str, *, patch_prefix: bool = False, ignore_whitespace: bool = False,
    ) -> tuple[tuple[Span, ...], tuple[Span, ...]]:
        cost = len(old) * len(new)
        if (max(len(old), len(new)) > _MAX_INLINE_LENGTH or self.cost < cost
                or self.ranges <= 0):
            return (), ()
        self.cost -= cost
        if patch_prefix:
            old, new = old[1:], new[1:]
        if ignore_whitespace:
            old, new = "".join(old.split()), "".join(new.split())
        matcher = SequenceMatcher(None, old, new, autojunk=False)
        left, right = [], []
        for kind, a1, a2, b1, b2 in matcher.get_opcodes():
            if kind == "equal":
                continue
            if a1 != a2:
                left.append((a1, a2))
            if b1 != b2:
                right.append((b1, b2))
        count = len(left) + len(right)
        if count > min(32, self.ranges):
            return (), ()
        self.ranges -= count
        return tuple(left), tuple(right)


def _key(cell: DiffCell, ignore: bool) -> str:
    text = cell.line.text[1:]
    return "".join(text.split()) if ignore else text


def _inline(
    left: DiffCell, right: DiffCell, ignore: bool, budget: InlineBudget,
) -> tuple[DiffCell, DiffCell]:
    spans = budget.compare(
        left.line.text, right.line.text, patch_prefix=True, ignore_whitespace=ignore,
    )
    if not any(spans):
        return left, right

    def marked(cell: DiffCell, ranges: tuple[Span, ...]) -> DiffCell:
        if ignore:
            offsets = [i for i, c in enumerate(cell.line.text[1:], 1) if not c.isspace()]
            mapped = tuple((offsets[i], offsets[j - 1] + 1) for i, j in ranges)
        else:
            mapped = tuple((i + 1, j + 1) for i, j in ranges)
        return replace(cell, spans=mapped)

    return marked(left, spans[0]), marked(right, spans[1])


@dataclass(frozen=True)
class _Entry:
    cell: DiffCell
    marker: DiffCell = GAP


def _pairs(
    old: list[_Entry], new: list[_Entry], budget: InlineBudget,
) -> Iterator[tuple[_Entry | None, _Entry | None]]:
    """Find ordered counterparts for a small replacement with extra lines.

    Every entry on the shorter side is paired. Choose where to put the gaps by
    maximising similarity, preferring earlier matches on ties. Both the DP table
    and all character comparisons are bounded before doing any matching.
    """
    count = len(old) * len(new)
    if not count or len(old) == len(new) or count > _MAX_LINE_PAIRS:
        yield from zip_longest(old, new)
        return
    short, long = (old, new) if len(old) < len(new) else (new, old)
    cost = sum(len(e.cell.line.text) + 12 for e in short) * sum(
        len(e.cell.line.text) + 12 for e in long
    )
    if cost > budget.pairing or any(len(e.cell.line.text) > _MAX_INLINE_LENGTH
                                   for e in short + long):
        yield from zip_longest(old, new)
        return
    budget.pairing -= cost
    a = [_key(e.cell, True) for e in short]
    b = [_key(e.cell, True) for e in long]
    m, n = len(a), len(b)
    scores = [[0.0] * (n + 1) for _ in range(m + 1)]
    take = [[False] * n for _ in range(m)]
    for i in reversed(range(m)):
        for j in reversed(range(i, n - m + i + 1)):
            ratio = SequenceMatcher(None, a[i], b[j], autojunk=False).ratio()
            match = scores[i + 1][j + 1] + (ratio if ratio >= 0.5 else 0)
            skip = scores[i][j + 1] if n - j > m - i else -1
            take[i][j] = match >= skip
            scores[i][j] = max(match, skip)
    i = 0
    for j, entry in enumerate(long):
        other = short[i] if i < m and take[i][j] else None
        if other is not None:
            i += 1
        yield (other, entry) if short is old else (entry, other)


def _context(cell: DiffCell, old: bool) -> DiffCell:
    info = cell.line
    number = info.old_line_number if old else info.new_line_number
    if number is None or number == info.line_number:
        return cell
    return replace(cell, line=info._replace(line_number=number or None))


def align_diff(
    lines: Sequence[ParsedDiffLine], *, ignore_whitespace: bool = False,
    keep_headers: bool = False,
) -> DiffAlignment:
    """Keep immutable source coordinates, including when a display cell is blank."""
    unified: list[DiffCell] = []
    rows: list[AlignedRow] = []
    ignored = 0
    budget = InlineBudget()
    i = 0
    while i < len(lines):
        cell = DiffCell(i, lines[i])
        if not cell.changed:
            i += 1
            if keep_headers or cell.line.line_type != DiffLineType.HEADER:
                unified.append(cell)
                rows.append(AlignedRow(_context(cell, True), _context(cell, False)))
            continue
        old: list[_Entry] = []
        new: list[_Entry] = []
        while i < len(lines) and lines[i].line_type in _CHANGED:
            if new and lines[i].line_type == _DELETE:
                break
            change = DiffCell(i, lines[i])
            i += 1
            marker = GAP
            if i < len(lines) and lines[i].text == _EOF:
                marker = DiffCell(i, lines[i])
                i += 1
            (old if change.line.line_type == _DELETE else new).append(_Entry(change, marker))

        # Preserve Git's exact deletion-before-addition order in unified mode.
        additions: list[DiffCell] = []
        for before, after in _pairs(old, new, budget):
            left = before.cell if before else GAP
            right = after.cell if after else GAP
            marker_left = before.marker if before else GAP
            marker_right = after.marker if after else GAP
            equivalent = (
                ignore_whitespace and before and after
                and (marker_left is GAP) == (marker_right is GAP)
                and _key(left, True) == _key(right, True)
            )
            if equivalent:
                ignored += 1
                info = ParsedDiffLine(
                    _CONTEXT, " " + right.line.text[1:], right.line.new_line_number,
                    left.line.old_line_number, right.line.new_line_number,
                )
                right = DiffCell(right.source_index, info)
                # The review filter hides styling, but copying from Before
                # must still yield the whitespace of the original file.
                original = info._replace(text=" " + left.line.text[1:])
                left = _context(DiffCell(left.source_index, original), True)
                unified.extend(additions)
                additions.clear()
                unified.append(right)
                if marker_right is not GAP:
                    unified.append(marker_right)
            else:
                if before and after:
                    left, right = _inline(left, right, ignore_whitespace, budget)
                if before:
                    unified.append(left)
                    if marker_left is not GAP:
                        unified.append(marker_left)
                if after:
                    additions.append(right)
                    if marker_right is not GAP:
                        additions.append(marker_right)
            rows.append(AlignedRow(left, right))
            if marker_left is not GAP or marker_right is not GAP:
                rows.append(AlignedRow(marker_left, marker_right))
        unified.extend(additions)
    return DiffAlignment(tuple(unified), tuple(rows), ignored)
