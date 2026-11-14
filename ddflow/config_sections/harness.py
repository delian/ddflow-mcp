"""The `[harness]` section: which agent harnesses ddflow supports right now.

A new file here is a new section, nothing more registers. The harness descriptors
(`ddflow/harnesses/<id>.toml`) stay in the repository whatever this says; a SUSPENDED harness
is one ddflow does not offer or write (`services/harness_suspend.py`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ._docs import declare, knob

#: A harness id is what `ddflow/harnesses/<id>.toml` is named: lowercase, digits, `-` and `_`.
_HARNESS_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")


def _suspended_problem(v: object) -> str:
    """The `check` of `[harness].suspended`: empty for a list of harness ids."""
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        return 'must be a list of harness ids, e.g. ["glm"]'
    bad = [x for x in v if not _HARNESS_ID.fullmatch(x)]
    if bad:
        return f"{bad[0]!r} is not a harness id (lowercase letters, digits, - and _)"
    return ""


@declare("harness")
@dataclass
class HarnessConfig:
    """Which harnesses ddflow offers and writes for."""

    suspended: list[str] = knob(
        factory=lambda: ["glm"],
        doc='Harness ids whose support is SUSPENDED (default ["glm"]: ZCode, until the agent\'s code is of good quality; operator decision D-zcode-support-suspended-2026-11-14). A suspended harness keeps its descriptor, delta note and research, and still loads by name so an existing adoption does not crash, but ddflow offers and writes nothing for it: `ddflow adopt`, `setup` and `onboard` skip it (the "all agents" selection leaves it out; naming it is answered with a note, not a write), the companion registration and the docs refresh leave its files alone, `ddflow harness list` shows it as SUSPENDED with the resume line, and `ddflow doctor` notes a `.zcode/config.json` that an earlier adopt wrote (nothing deletes it). Resume one with `ddflow harness resume <id>` (or remove it from this list); suspend another with `ddflow harness suspend <id>`. Change it for the project (`ddflow config --set harness.suspended \'["glm"]\'`), for this machine (add --local), per run (DDFLOW_HARNESS_SUSPENDED, a JSON list), over MCP with `ddflow_hooks action=harness_suspend|harness_resume harness=<id>` or `ddflow_configure`, or by asking the agent: "resume ZCode support".',
        check=_suspended_problem,
    )
