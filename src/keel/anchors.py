"""Hash-anchored reading and editing: lines are addressed as "12:a3f"; stale anchors are refused."""

from __future__ import annotations

import os
import re
import tempfile
import zlib
from pathlib import Path

_ANCHOR = re.compile(r"(\d+):([0-9a-f]{3})")


class StaleAnchor(ValueError):
    """An anchor no longer matches the file; the message carries fresh anchors to retry with."""


class BadEdit(ValueError):
    """Malformed edit, overlapping edits, or an anchor outside the file."""


def _tag(line: str) -> str:
    return f"{zlib.crc32(line.rstrip().encode('utf-8', 'surrogatepass')) & 0xFFF:03x}"


def _split(text: str) -> list[str]:
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _render(lines: list[str], start: int, stop: int) -> str:
    return "\n".join(f"{n}:{_tag(lines[n - 1])}|{lines[n - 1]}" for n in range(start, stop + 1))


def render(text: str, start: int = 1, limit: int | None = None) -> str:
    lines = _split(text)
    stop = len(lines) if limit is None else min(len(lines), start + limit - 1)
    return _render(lines, max(start, 1), stop)


def _parse(text: str) -> tuple[list[str], list[str]]:
    """Lines without endings, plus each line's own ending ("" if unterminated)."""
    parts = re.split(r"(\r?\n)", text)
    lines, ends = parts[0::2], parts[1::2]
    if lines[-1] == "":
        lines.pop()
    else:
        ends.append("")
    return lines, ends


def _resolve(lines: list[str], anchor: str, stale: list[str], zero_ok: bool = False) -> int:
    if zero_ok and anchor == "0":
        return 0
    match = _ANCHOR.fullmatch(str(anchor))
    if not match:
        raise BadEdit(f"malformed anchor {anchor!r}; expected like '12:a3f'")
    number = int(match[1])
    if not 1 <= number <= len(lines):
        raise BadEdit(f"anchor {anchor} is outside the file ({len(lines)} lines)")
    if _tag(lines[number - 1]) != match[2]:
        lo, hi = max(1, number - 3), min(len(lines), number + 3)
        stale.append(f"anchor {anchor} is stale; current lines:\n{_render(lines, lo, hi)}")
    return number


def _apply(text: str, edits: list[dict]) -> tuple[str, list[tuple[int, int]]]:
    lines, ends = _parse(text)
    crlf = ends.count("\r\n")
    majority = "\r\n" if crlf > ends.count("\n") else "\n"
    stale: list[str] = []
    plan = []  # (first line replaced, last line replaced, order, new lines, their ending)
    for order, edit in enumerate(edits):
        op = edit.get("op")
        if op not in ("replace", "insert_after", "delete"):
            raise BadEdit(f"unknown op {op!r}")
        if "at" not in edit:
            raise BadEdit("edit has no 'at'")
        first = _resolve(lines, edit["at"], stale, zero_ok=op == "insert_after")
        last = _resolve(lines, edit["to"], stale) if edit.get("to") else first
        if last < first:
            raise BadEdit(f"range end {edit['to']} is before start {edit['at']}")
        if op != "delete" and not isinstance(edit.get("text"), str):
            raise BadEdit(f"{op} needs 'text'")
        body = edit.get("text", "")
        new = [] if op == "delete" else _parse(body if body.endswith("\n") else body + "\n")[0]
        # new lines take the ending of the line they replace or follow
        near = last if op != "insert_after" else first
        end = (ends[near - 1] if near else ends[0] if ends else "") or majority
        if op == "insert_after":
            plan.append((first + 1, first, order, new, end))  # empty span after line `first`
        else:
            plan.append((first, last, order, new, end))
    if stale:
        raise StaleAnchor("\n".join(stale))
    spans = sorted(plan, key=lambda p: (p[0], p[2]))
    for a, b in zip(spans, spans[1:], strict=False):
        if b[0] <= a[1]:  # b starts inside a's replaced lines
            raise BadEdit(f"edits overlap near line {b[0]}")
    regions, shift = [], 0
    for start, stop, _, new, _ in spans:  # final-file line ranges, for the caller to show
        regions.append((start + shift, start + shift + len(new) - 1))
        shift += len(new) - (stop - start + 1)
    for start, stop, _, new, end in reversed(spans):
        lines[start - 1 : stop] = new
        ends[start - 1 : stop] = [end] * len(new)
    ends = [e or majority for e in ends]
    if lines and text and not text.endswith("\n"):
        ends[-1] = ""  # the file had no trailing newline
    return "".join(map("".join, zip(lines, ends, strict=True))), regions


def apply(text: str, edits: list[dict]) -> str:
    return _apply(text, edits)[0]


def edit_file(path: Path, edits: list[dict]) -> str:
    path = Path(path)
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BadEdit(f"{path} is not UTF-8; use the host's own editor") from None
    bom = text.startswith("\ufeff")
    text = text[1:] if bom else text
    result, regions = _apply(text, edits)
    descriptor, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write((("\ufeff" if bom else "") + result).encode("utf-8"))
        os.chmod(temp, path.stat().st_mode & 0o7777)
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise
    lines = _split(result)
    shown = []
    for start, stop in regions:  # deletions show the line that now sits at the gap
        lo, hi = max(1, min(start, stop) - 1), min(len(lines), max(stop, start) + 1)
        shown.append(_render(lines, lo, hi))
    return "\n--\n".join(dict.fromkeys(shown))
