"""The master-side delegate skill adopt writes into every harness's own skills directory (P-spawn.prompt).

One skill, `ddflow-delegate`, for every harness whose descriptor names a `[skills].dir`: the body is
the `delegate` workflow command as `ddflow prompts get delegate` renders it (so a project override
of that command changes the skill too), under the front matter a skill file needs. The text is the
same for every harness on purpose: the harness-specific part (route, argv, run_with, native call) is
what `ddflow spawn --plan --master auto` computes at the moment of use, from the descriptors. A
directory several harnesses share (`.agents/skills`) gets the one file once.
"""

from __future__ import annotations

from pathlib import Path

from .. import harnessreg as HR
from .. import prompts as P
from ._commands import write_managed_text
from ._refused import Refused

SKILL = "ddflow-delegate"
COMMAND = "delegate"
HEAD = (
    "---\n"
    f"name: {SKILL}\n"
    # quoted: a plain YAML scalar may not hold ": ", and a skill loader rejects the file
    'description: "Delegate a ddflow item to another coding agent through ddflow spawn: plan it, '
    'show the operator, start it, watch it without blocking, stop it, report."\n'
    "---\n"
)


def skill_path(harness: str, repo: Path | None = None) -> str:
    """The repo-relative skill file for ``harness``, "" when its descriptor names no skills dir.
    With ``repo`` the project's own descriptor overrides (`.ddflow/harnesses.d/`) are read."""
    h = next((x for x in HR.load_in(repo) if x.id == harness), None)
    sk = h.skills if h is not None else None
    if sk is None or sk.none or not sk.dir:
        return ""
    return f"{sk.dir.rstrip('/')}/{SKILL}/SKILL.md"


def write_delegate_skill(repo: Path, harness: str) -> list[str]:
    """Write (or refresh) the delegate skill for ``harness``; one action line, none without a dir."""
    rel = skill_path(harness, repo)
    if not rel:
        return []
    root = Path(repo).resolve()
    dest = (root / rel).resolve()
    if Path(rel).is_absolute() or root not in dest.parents:
        return [
            Refused(
                f"SKIPPED {rel}: the {harness} skills dir must stay inside the project "
                "(a relative path without `..`); fix [skills].dir in its descriptor override"
            )
        ]
    try:
        body = P.render_command(COMMAND, repo)
    except P.TemplateError as exc:
        return [Refused(f"SKIPPED {rel}: the delegate command could not be rendered: {exc}")]
    return [write_managed_text(repo, rel, HEAD + body, f"skills/{SKILL}")]
