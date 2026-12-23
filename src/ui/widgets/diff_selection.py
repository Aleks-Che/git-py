"""Map displayed diff rows to exact changes and complete hunks of the compact patch."""
from __future__ import annotations

from collections.abc import Sequence

from src.core.diff_parser import DiffLineType, ParsedDiffLine

_CHANGED = (DiffLineType.ADDITION, DiffLineType.DELETION)


def _clipped(line: ParsedDiffLine) -> bool:
    return line.line_number is None and line.text.startswith("… diff truncated")


class DiffSelectionMap:
    """A display projection only. File identity and mutation guards belong to the VM."""

    def __init__(
        self, compact: Sequence[ParsedDiffLine], visible: Sequence[ParsedDiffLine],
    ) -> None:
        groups: list[list[ParsedDiffLine]] = []
        incomplete: set[int] = set()
        positions: dict[ParsedDiffLine, tuple[int, int]] = {}
        self.hunk_at: dict[int, int] = {}
        self.actions: dict[int, ParsedDiffLine] = {}
        self.blocked: set[int] = set()
        number = -1
        for i, line in enumerate(compact):
            if line.line_type == DiffLineType.HEADER:
                number = -1
            elif line.line_type == DiffLineType.HUNK:
                number = len(groups)
                groups.append([])
            if number < 0:
                continue
            if _clipped(line):
                incomplete.add(number)
            if line.line_type in _CHANGED:
                groups[number].append(line)
            if visible is compact:
                self.hunk_at[i] = number
            if line.line_number is not None:
                # ParsedDiffLine includes the exact text and both side coordinates.
                # A repeated line in a different position is a different action.
                positions[line] = (i, number) if line not in positions else (-1, -1)

        # A full-document patch normally has one artificial @@ header. Never
        # treat it as one big hunk: anchor each row in the compact patch instead.
        for source, line in enumerate(visible):
            if _clipped(line):
                self.blocked.add(source)
                continue
            index, hunk = positions.get(line, (-1, -1))
            if index < 0:
                if line.line_type in _CHANGED:
                    self.blocked.add(source)
                continue
            if visible is not compact:
                self.hunk_at[source] = hunk
            if line.line_type in _CHANGED:
                self.actions[source] = compact[index]
        displayed = set(self.actions.values())
        self.hunks = tuple(
            tuple(group) if i not in incomplete and displayed.issuperset(group) else ()
            for i, group in enumerate(groups)
        )

    def selected(
        self, sources: set[int], side: DiffLineType | None = None,
    ) -> tuple[ParsedDiffLine, ...]:
        # Check the whole displayed interval before narrowing it to a split side.
        # A clipped source is a neutral marker, never an addition or deletion.
        if not self.blocked.isdisjoint(sources):
            return ()
        return tuple(
            self.actions[i] for i in sorted(sources)
            if i in self.actions and (side is None or self.actions[i].line_type == side)
        )
