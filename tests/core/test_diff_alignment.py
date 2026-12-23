"""Alignment preserves Git coordinates independently of the visible row numbers."""
import pytest
from src.core import diff_alignment
from src.core.diff_alignment import GAP, align_diff
from src.core.diff_parser import DiffLineType, parse_diff_lines


def test_unbalanced_replacements_and_real_line_numbers():
    lines = parse_diff_lines(
        "diff --git a/a b/a\n@@ -8,4 +10,3 @@\n before\n-old\n-removed\n+new\n after\n"
        "@@ -30 +34,2 @@\n context\n+created\n",
    )
    result = align_diff(lines)
    assert [cell.line for cell in result.unified] == lines[1:]
    first, before, change, extra, after, second, context, added = result.rows
    assert (first.left.line.line_number, first.right.line.line_number) == (8, 10)
    assert (before.left.line.line_number, before.right.line.line_number) == (8, 10)
    assert change.left.line is lines[3] and change.right.line is lines[5]
    assert (change.left.source_index, change.right.source_index) == (3, 5)
    assert extra.left.line is lines[4] and extra.right is GAP
    assert (after.left.line.line_number, after.right.line.line_number) == (11, 12)
    assert second.left.line.line_number == 30 and context.right.line.line_number == 34
    assert added.left is GAP and added.right.line.line_number == 35
    assert result.change_starts(split=True) == (2, 7)
    assert result.change_starts(split=False) == (2, 8)


def test_eof_annotations_stay_on_their_own_side():
    marker = "\\ No newline at end of file"
    patch = f"@@ -1 +1 @@\r\n-before\r\n{marker}\r\n+after\r\n{marker}\r\n"
    lines = parse_diff_lines(patch)
    result = align_diff(lines)
    assert [cell.line for cell in result.unified] == lines
    assert len(result.rows) == 3
    assert result.rows[1].left.line.text == "-before"
    assert result.rows[1].right.line.text == "+after"
    assert result.rows[2].left.line.text == result.rows[2].right.line.text == marker
    assert result.change_starts(split=False) == (1,)
    only_old = align_diff(
        parse_diff_lines(f"@@ -1 +1 @@\n-a b\n{marker}\n+ab\n"), ignore_whitespace=True,
    )
    assert not only_old.ignored
    assert only_old.rows[-1].left.line.text == marker
    assert only_old.rows[-1].right is GAP


def test_whitespace_projection_does_not_destroy_original_actions():
    lines = parse_diff_lines("@@ -1,2 +1,3 @@\n-a b\n-old\n+extra\n+a\t b\n+new\n")
    exact = align_diff(lines)
    review = align_diff(lines, ignore_whitespace=True)
    assert review.ignored == 1
    assert review.rows[1].left is GAP
    assert review.rows[1].right.line.text == "+extra"
    assert review.rows[2].left.line.line_type == DiffLineType.CONTEXT
    assert review.rows[2].left.line.text == " a b"
    assert review.rows[2].right.line.text == " a\t b"
    assert not review.rows[2].right.changed
    assert review.rows[3].left.line is lines[2] and review.rows[3].right.line is lines[5]
    assert align_diff(lines) == exact
    assert [c.line for c in exact.unified] == lines


@pytest.mark.parametrize("ignore", [False, True])
def test_character_offsets_include_prefix_and_unicode(ignore):
    a = "-😀 Hello world"
    b = "+😀 Hallo world"
    change = align_diff(parse_diff_lines(f"{a}\n{b}\n"), ignore_whitespace=ignore).rows[0]
    assert [a[i:j] for i, j in change.left.spans] == ["e"]
    assert [b[i:j] for i, j in change.right.spans] == ["a"]


def test_limits_apply_before_expensive_matching(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A long line was passed to SequenceMatcher")

    monkeypatch.setattr(diff_alignment, "SequenceMatcher", forbidden)
    text = "@@ -1 +1 @@\n-" + ("ab" * 10_000) + "\n+" + ("ac" * 10_000)
    result = align_diff(parse_diff_lines(text))
    assert not result.rows[1].left.spans and not result.rows[1].right.spans
    assert result.rows[1].left.changed and result.rows[1].right.changed


def test_empty_and_metadata_only_inputs():
    assert align_diff([]).rows == ()
    text = "diff --git a/a b/a\nBinary files a/a and b/a differ\n"
    lines = parse_diff_lines(text)
    assert align_diff(lines).unified == ()
    metadata = align_diff(lines, keep_headers=True)
    assert [c.line for c in metadata.unified] == lines
    assert metadata.change_starts(split=True) == ()


@pytest.mark.parametrize("reverse", [True, False])
def test_aligns_similar_line_after_an_unrelated_insertion(reverse):
    original = "    return output.write_text(report)"
    inserted = "    output.parent.mkdir(exist_ok=True)"
    replacement = '    return output.write_text(report, "utf-8")'
    if reverse:
        body = f"-{inserted}\n-{replacement}\n+{original}"
    else:
        body = f"-{original}\n+{inserted}\n+{replacement}"
    parsed = parse_diff_lines(f"@@ -7 +7,2 @@\n{body}\n")
    result = align_diff(parsed)
    _, gap, pair = result.rows
    assert (gap.right if reverse else gap.left) is GAP
    assert (gap.left if reverse else gap.right).line.text[1:] == inserted
    actual = pair.left if reverse else pair.right
    assert actual.line.text[1:] == replacement
    assert [actual.line.text[i:j] for i, j in actual.spans] == [', "utf-8"']
    assert [c.line for c in result.unified] == parsed


def test_unequal_large_replacement_uses_linear_fallback(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A large replacement should use positional alignment")

    monkeypatch.setattr(diff_alignment, "SequenceMatcher", forbidden)
    patch = ("-" + "x" * 700 + "\n") * 160 + ("+" + "a" * 700 + "\n") * 200
    result = align_diff(parse_diff_lines(patch))
    assert len(result.rows) == 200 and result.rows[160].left is GAP
