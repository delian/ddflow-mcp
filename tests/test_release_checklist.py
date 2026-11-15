"""Release 1.0 is a testable acceptance checklist (`docs/ddflow/release-1.0.md`).

The falsifier for the definition is "an item of the checklist is not testable"
(D-scope-focus-2026-11 item 7). This test holds that falsifier: every checklist row must
carry a measurable criterion and every repo artifact it names must exist, so a vague or
dangling item fails here instead of shipping in a release that cannot itself be verified.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "ddflow" / "release-1.0.md"

#: The eight items release 1.0 must name, one marker phrase each (decision D-scope-focus-2026-11).
REQUIRED_MARKERS = (
    "30 min",  # install + first task
    "20 min",  # median gate time
    "5%",  # forced completions
    "2 s",  # reads at 1M events
    "company bundle",  # company admin persona is IN 1.0
    "port",  # every dependency behind a port
    "three harnesses",  # harness contract as data
    "24 h",  # crashed worktree age
    "per mode",  # remote operation documented per mode
)

#: A measurable criterion: a quantity with a unit, or a modest set of boolean probes.
_QUANTITY = re.compile(
    r"(?:\d+\s*(?:min|s\b|%|M\b|hours?|days?|events))"
    r"|(?:under\s+30\b|fewer than|at least three|faster than|every|one layer|three-valued"
    r"|written down)"
)

#: A repo artifact token: a path under a top-level dir ending in a code/doc extension or `/`.
_PATH = re.compile(r"(?:tests|ddflow|docs|scripts)/[A-Za-z0-9_./-]+(?:\.(?:py|md|toml)|/)")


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
    """Repo path tokens a `Verified by` cell names; commands (`ddflow perf report`) are not paths."""
    out: list[str] = []
    for span in _backtick_tokens(cell):
        first = span.split()[0]
        if _PATH.fullmatch(first):
            out.append(first.rstrip("/"))
    return out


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


def test_the_checklist_names_each_decision_item_and_the_company_admin_persona():
    text = DOC.read_text("utf-8")
    criteria = " ".join(c for _n, c, _v in _checklist_rows(text))
    for marker in REQUIRED_MARKERS:
        assert marker in text, f"checklist does not name release item marker {marker!r}"
    # The company admin persona is IN 1.0, not deferred.
    assert "company admin persona" in text
    assert "No GUI and no board" in text
