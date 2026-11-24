"""The architecture checklist of the review gates, as prompt data (RV-hex-reviewer-checklist).

The checklist is the `review_checklist` prompt (`ddflow/templates/prompts/review_checklist.md`,
overridable like every prompt by `[prompts].review_checklist` or `.ddflow/prompts/`): text an
operator edits, not code branches. It is rendered into the reviewer's system prompt and into the
instruction of each gate whose definition says `review_checklist = true`. An empty prompt removes it.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .. import prompts as PR


def text(repo: Path | None, overrides: Mapping[str, str] | None = None) -> str:
    """The checklist as plain text ('' when the operator emptied it)."""
    tmpl = PR.resolve("review_checklist", repo, dict(overrides or {}))
    return PR.render(tmpl).strip()


def system_prompt(repo: Path | None, overrides: Mapping[str, str], *, extra_rules: str = "") -> str:
    """The reviewer's system prompt with the checklist: ``review_system`` rendered with
    ``checklist`` and the reviewer's own ``extra_rules``."""
    return PR.render(
        PR.resolve("review_system", repo, dict(overrides)),
        extra_rules=extra_rules.strip(),
        checklist=text(repo, overrides),
    )
