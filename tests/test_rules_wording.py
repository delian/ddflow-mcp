"""Ratchet: the four enforced rules are defined once, and no doc hard-words independence.

D-plan-audit-answers-2026-12-06 (3): the written rules say what the code does. A document
that restates "must be from another model family" without the fallback (a different model
is accepted, recorded as tier `model`) contradicts `[agent].reviewer_independence`.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MARK = "four-enforced-rules:definition"
DRIVER = "ddflow/templates/drivers/implement-phase.md"
DOCS = [
    "CLAUDE.md",
    "AGENTS.md",
    "README.md",
    "docs/guide/workflow.md",
    "docs/ddflow/drivers/implement-phase.md",
    DRIVER,
    "ddflow/templates/prompts/help/gates.md",
    "ddflow/services/adopt/_rules.py",
]
HARD = re.compile(
    r"(must|has to|have to)\s+(come\s+|be\s+)?from\s+(a\s+)?(different|another|other)\s+(model\s+)?family"
    r"|a\s+\*\*different-family\*\*\s+(model|critic)",
    re.I,
)


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_the_four_rules_are_defined_once() -> None:
    holders = [
        p.relative_to(ROOT).as_posix()
        for p in list((ROOT / "docs").rglob("*.md"))
        + list((ROOT / "ddflow/templates").rglob("*.md"))
        + [ROOT / "README.md"]
        if MARK in p.read_text(encoding="utf-8")
    ]
    # the packaged template and its rendered copy are one definition
    assert sorted(holders) == sorted([DRIVER, "docs/ddflow/drivers/implement-phase.md"]), holders
    for rel in holders:
        assert _text(rel).count(MARK) == 1


def test_other_docs_link_to_the_definition_instead_of_restating_it() -> None:
    for rel in ("CLAUDE.md", "AGENTS.md", "README.md"):
        assert "implement-phase.md#the-four-enforced-rules" in _text(rel), rel
    assert "#glossary" in _text(DRIVER)


def test_no_doc_hard_words_reviewer_independence() -> None:
    for rel in DOCS:
        found = HARD.findall(_text(rel))
        assert not found, f"{rel} says a reviewer must be of another family: {found}"


def test_the_definition_names_the_fallback_and_the_exception_paths() -> None:
    d = " ".join(_text(DRIVER).split())
    for needle in (
        "tier `model`",
        "never recorded as `passed`",
        "Forced completion",
        "could-not-run",
        "Passed on refutation",
        "GATE-deferred-covered-completion",
    ):
        assert needle in d, needle
