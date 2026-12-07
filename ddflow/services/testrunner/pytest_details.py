"""The whole message lines pytest printed for a failure whose one-line summary it CUT.

pytest's short summary keeps one line of a failure's reason, and ellipsizes a long repr
(``assert not ['a', 'b...``): a cut list proves nothing. The failure section above it prints the
assertion message whole, one ``E`` line each (a ratchet's offenders), so for a test whose reason
was cut those lines are kept (B17ded97c5f). A section too long to keep whole is not kept at all:
a partial list would read as fewer offenders than there are."""

from __future__ import annotations

import re

#: Lines and line length kept per test, and tests kept per run; past a cap nothing is kept.
DETAIL_LINES = 100
DETAIL_CHARS = 300
DETAIL_TESTS = 10
_ELLIPSIS = "..."
_SECTION = re.compile(r"^_+\s+(?P<name>.+?)\s+_+$")
_BANNER = re.compile(r"^={3,}")
_CAPTURE = re.compile(r"^-+\s+Captured .*-+$")
_MESSAGE = re.compile(r"^E(?: +(?P<text>.*))?$")


def _section_name(test_id: str) -> str:
    """pytest's section title of ``test_id``: ``f.py::C::test_y[p]`` is ``C.test_y[p]``."""
    _file, sep, rest = test_id.partition("::")  # a path may hold `[`; a parameter id `::`
    name, bracket, params = rest.partition("[")
    return (name.replace("::", ".") if sep else test_id) + bracket + params


def _sections(text: str) -> dict[str, list[list[str]]]:
    """``{section title: [message lines of each section of that title]}``."""
    found: dict[str, list[list[str]]] = {}
    body: list[str] | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if line == line.strip() and (m := _SECTION.match(line)):
            body = []
            found.setdefault(m["name"], []).append(body)
        elif _BANNER.match(line.strip()) or _CAPTURE.match(line.strip()):
            body = None  # captured output is not the assertion message
        elif body is not None and (m := _MESSAGE.match(line)) and (m["text"] or "").strip():
            body.append(m["text"].strip())
    return found


def failure_details(
    text: str,
    reasons: dict[str, str],
    lines: int = DETAIL_LINES,
    chars: int = DETAIL_CHARS,
    tests: int = DETAIL_TESTS,
) -> dict[str, list[str]]:
    """``{test id: whole message lines}`` for each id whose reason in ``reasons`` holds an
    ellipsis, when ``text`` has exactly one failure section of that name, holding message lines
    within the caps (``lines`` per section, ``chars`` per line, ``tests`` ids: the `[ci]`
    `detail_*` knobs, defaulting to the constants above)."""
    cut = [i for i, why in reasons.items() if _ELLIPSIS in why][: max(0, tests)]
    if not cut:
        return {}
    sections = _sections(text)
    out: dict[str, list[str]] = {}
    for test_id in cut:
        found = sections.get(_section_name(test_id)) or []
        if len(found) != 1 or not found[0] or len(found[0]) > lines:
            continue
        if any(len(line) > chars for line in found[0]):
            continue
        out[test_id] = found[0]
    return out
