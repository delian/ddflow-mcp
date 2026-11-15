"""Release 1.0 is a testable acceptance checklist (`docs/ddflow/release-1.0.md`).

The falsifier for the definition is "an item of the checklist is not testable"
(D-scope-focus-2026-11 item 7). This test holds that falsifier three ways: every checklist
row must carry a measurable criterion, every repo artifact it names must exist, and the
checklist rows themselves — not the surrounding prose — must name each of the decision's
eight items and the company admin persona. A vague or dangling item fails here instead of
shipping in a release that cannot itself be verified.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "ddflow" / "release-1.0.md"

#: The items release 1.0 must name in the checklist rows (decision D-scope-focus-2026-11 item 7).
REQUIRED_MARKERS = (
    "30 min",  # 1 install + first task
    "20 min",  # 2 median gate time
    "5%",  # 2 forced completions
    "2 s",  # 3 reads at 1M events
    "1M events",  # 3
    "company bundle",  # 4 company admin persona is IN 1.0
    "three harnesses",  # 6 harness contract as data
    "24 h",  # 7 no crashed worktree older than
    "per mode",  # 8 remote operation documented per mode
)

#: A word-bound "port" (item 5): a bare substring matches "export"/"exported" too.
_PORT = re.compile(r"\bport\b")

#: A measurable criterion: a quantity with a unit, a bounded comparison, or a boolean probe.
_QUANTITY = re.compile(
    r"\d[\d,]*(?:\s*(?:min|s\b|%|M\b|h\b|hours?|days?|events))"
    r"|(?:under\s+\d|at\s+most\s+\d|at\s+least\s+(?:\d+|three)|fewer\s+than\s+\d+)"
    r"|(?:every\s|each\s|per mode|one layer|three-valued|written down|three harnesses"
    r"|open bugs)"
)


def _checklist_rows(text: str) -> list[tuple[str, str, str]]:
    """The `(num, criterion, verified_by)` rows of the checklist table, in order."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == "## Checklist")
    rows: list[tuple[str, str, str]] = []
    started = False
    for ln in lines[start + 1 :]:
        if not ln.startswith("|"):
            if started:
                break
            continue
        cells = [c.strip() for c in ln.strip("|").split("|")]
        if not cells or cells[0] in ("", "#") or set(cells[0]) <= set("-: "):
            continue
        started = True
        rows.append((cells[0], cells[1], cells[2]))
    return rows


def _backtick_tokens(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


def _artifacts(cell: str) -> list[str]:
    """Repo path tokens a `Verified by` cell names, resolved against the repo root.

    Every whitespace token of every backtick span that contains a `/` is a repo path; a
    `ddflow <verb> <noun>` command has no slash and is not a path, and ``--flag`` value
    arguments have no slash either.
    """
    out: list[str] = []
    for span in _backtick_tokens(cell):
        for token in span.split():
            if "/" in token:
                out.append(token.rstrip("/"))
    return out


def _criteria(text: str) -> str:
    return " ".join(c for _n, c, _v in _checklist_rows(text))


def test_the_checklist_has_eight_testable_items():
    text = DOC.read_text("utf-8")

    rows = _checklist_rows(text)
    assert len(rows) == 8, f"expected 8 checklist items, found {len(rows)}"

    for num, criterion, verified in rows:
        assert criterion, f"item {num}: no acceptance criterion"
        assert _QUANTITY.search(criterion), (
            f"item {num}: criterion is not testable (no threshold or probe): {criterion!r}"
        )
        arts = _artifacts(verified)
        assert arts, f"item {num}: 'Verified by' names no repo artifact: {verified!r}"


def test_every_named_artifact_exists():
    text = DOC.read_text("utf-8")
    for num, _criterion, verified in _checklist_rows(text):
        for art in _artifacts(verified):
            assert (ROOT / art).exists(), f"item {num}: named artifact does not exist: {art}"


def test_the_checklist_rows_name_each_decision_item_and_the_company_admin_persona():
    text = DOC.read_text("utf-8")
    by_num = {num: crit for num, crit, _v in _checklist_rows(text)}
    criteria = _criteria(text)
    for marker in REQUIRED_MARKERS:
        assert marker in criteria, (
            f"checklist rows do not name release item marker {marker!r}: {criteria!r}"
        )
    else:
        assert _PORT.search(by_num["5"]), f"every dependency behind a port: {by_num['5']!r}"
    # The numeric bound binds to the open-bugs row, not any row that happens to say "under 20".
    assert "open bugs" in by_num["7"] and "under 20" in by_num["7"], by_num["7"]
    # The company admin persona is IN 1.0, and it is an acceptance row, not deferred prose.
    assert "company admin persona" in by_num["4"]
    # No GUI or board.
    assert "No GUI and no board" in text
