"""What the deferred whole-suite run keeps of its suite's output (B7867ff2a79).

The whole output goes to a durable log (`outlog.keep`, under `[ci].keep_log`), and each bug the
run files carries the failure text of its own tests, so a load flake can be told from a real red
after the scratch tree is gone. The bug lives in the committed event log, so the excerpt is
redacted and bounded by `[ci].tail_chars`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...config import Config
from ...config_sections.ci import CI_MAX_TAILS_RANGE, CI_TAIL_CHARS_RANGE
from ..flakes import caps_of, failed_tests, failure_tails
from ..redact_report import redactor
from . import outlog as OL

#: The run-log "gate" name of the deferred run's logs (`.ddflow/runs/_ci/<KIND>-<time>-<pid>.log`).
RUN_KIND = "ci-deferred-output"


def keep(repo: Path, cfg: Config, outcome: str, output: str) -> str:
    """The log of this run's whole output when `[ci].keep_log` asks for it, else ""."""
    if not OL.wanted(cfg, outcome == "passed", output):
        return ""
    return OL.keep(repo, cfg, output, kind=RUN_KIND)


def _sections(output: str, ids: Sequence[str], cfg: Config) -> list[str]:
    """The failure sections of ``ids``. A section is titled by the test's name inside its file
    (`test_x`, `TestK.test_x`) or by the whole id; where two files share a name, a section located
    in one of the wanted files wins over one located in none (which keeps them all)."""
    titles = {i.partition("::")[2].replace("::", ".") or i for i in ids} | set(ids)
    # pytest's own location line, `path:line:` at the start of a line: a file merely named
    # elsewhere (`vendor/tests/`, `test_a.py.orig`, `test_a.py~`) is not it
    paths = [
        re.compile(rf"^(?:\./)?{re.escape(i.partition('::')[0])}:\d+", re.MULTILINE) for i in ids
    ]
    every = replace(caps_of(cfg), tails=CI_MAX_TAILS_RANGE[1])
    found: dict[str, list[tuple[bool, str]]] = {}
    for s in failure_tails(output, every):
        if (name := s["test"]) in titles:
            here = any(p.search(s["tail"]) for p in paths)
            found.setdefault(name, []).append((here, f"--- {name} ---\n{s['tail']}"))
    return [
        text
        for rows in found.values()
        for here, text in rows
        if here or not any(other for other, _ in rows)
    ]


def excerpt(output: str, ids: Sequence[str], cfg: Config) -> str:
    """What the output says about ``ids``: their one-line reasons, then their failure sections;
    with no section (a runner whose format has none), the end of the output. At most
    `[ci].tail_chars` characters, the reasons kept first."""
    lo, hi = CI_TAIL_CHARS_RANGE
    limit = min(hi, max(lo, int(cfg.ci.tail_chars)))
    wanted = set(ids)
    reasons = "\n".join(
        dict.fromkeys(
            f"{row['id']}: {row['why']}"
            for row in failed_tests(output)
            if row["id"] in wanted and row.get("why")
        )
    )
    body = "\n".join(_sections(output, ids, cfg))
    if not body:
        body = "--- end of the output ---\n" + OL.tail_of(output, cfg)
    red = redactor("log", cfg)
    head = red.text(reasons).text[:limit]
    room = limit - len(head) - 1
    tail = red.text(body).text[-room:] if room > 0 else ""
    return "\n".join(filter(None, (head, tail)))


def evidence(
    cfg: Config, *, head: str, log: str, output: str, ids: Sequence[str], load: Any
) -> str:
    """The `found_evidence` of a bug the deferred run files for ``ids``."""
    where = f"full output: {log}" if log else "no output log ([ci].keep_log off or unwritable)"
    return (
        f"deferred whole-suite run (CI-main-deferred-full) on {head[:12]}; {where} "
        f"(machine-local); load average {load}\n{excerpt(output, ids, cfg)}"
    )
