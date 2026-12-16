"""`ddflow plan request "<text>"`: the request pack, one read (PRQ-pack-core).

The checks an agent ran as fifteen to twenty-five commands before filing a plan -- what
exists, what is planned, what governs, where new work would sit -- each loading and
folding the whole log, answered from ONE load and ONE fold. The sections are
`services/intake`; this is the api around them: load, validate the call's overrides of
the `[intake]` knobs, build. A read: no event is appended, no item or lease is made.
"""

from __future__ import annotations

import time
from pathlib import Path

from ..config import csv_list
from ..config_sections.intake import PACK_SECTIONS
from ..core import outcome as O
from ..services.intake import pack as PK
from ._base import _load

KIND = "plan.request"
DEPTHS = (PK.QUICK, PK.STANDARD)


def plan_request(  # noqa: PLR0913 -- one keyword per knob a call may override
    repo: Path,
    text: str,
    *,
    depth: str = "",
    phase: str = "",
    tag: str = "",
    sections: str = "",
    max_chars: int | None = None,
    rows: int | None = None,
    floor: float | None = None,
    agent: str = "",
) -> O.Outcome:
    """The pack for the request ``text``. ``depth``, ``sections``, ``max_chars``, ``rows``
    and ``floor`` override `[intake].depth`, `.sections`, `.max_chars`, `.section_rows` and
    `.relevance_floor` for this call; ``phase`` and ``tag`` narrow the overlap."""
    text = (text or "").strip()
    if not text:
        return O.failed(KIND, "nothing to check: give the text of the request")
    if depth and depth not in DEPTHS:
        return O.refused(
            KIND,
            f"unknown depth {depth!r}: the pack builds {' or '.join(DEPTHS)}; a deep pass "
            f"(external research, architecture) is the agent's part, after the pack",
        )
    only = csv_list(sections)
    unknown = [s for s in only if s not in PACK_SECTIONS]
    if unknown:
        return O.refused(
            KIND, f"unknown section {', '.join(unknown)}: the pack has {', '.join(PACK_SECTIONS)}"
        )
    for name, value, least in (("--max-chars", max_chars, 200), ("--rows", rows, 1)):
        if value is not None and int(value) < least:
            return O.refused(KIND, f"{name} must be at least {least}")
    if floor is not None and not 0.0 <= float(floor) <= 1.0:
        return O.refused(KIND, "--floor must be a number from 0 to 1")
    _log, cfg, st = _load(repo, agent)
    if cfg.intake.request_pack != "on":
        return O.refused(
            KIND,
            "the request pack is off in this project: `ddflow config --set "
            "intake.request_pack on` turns it on",
        )
    if phase and phase not in st.items:
        return O.refused(KIND, f"no such phase {phase!r}")
    data = PK.build(
        cfg,
        st,
        text,
        now=time.time(),
        depth=depth,
        only=only or None,
        phase=phase,
        tag=tag,
        max_chars=max_chars,
        rows=rows,
        floor=floor,
    )
    return O.ok(KIND, **data)
