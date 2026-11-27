"""`ddflow scan`: the personal-data and payment-data scan, on demand (PD-commit-scan).

What to scan is one of: the staged change (the default), a commit range ``A..B``, or named
files. Only ADDED lines of a change are scanned. The detectors and the rules are
`services.pii_scan` / `core.pii_detect`; the git reads go through `infra.worktree.git`.
Exit 0 clean or warnings only, 1 a blocking finding, 2 the scan could not run (unavailable,
never clean). The report and its JSON carry masks only, never a matched value or its digest.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from ..config import Config
from ..core import outcome as O
from ..core import pii_detect as P
from ..infra import worktree as W
from ..services import pii_scan as S

KIND = "scan"


def _diff_source(repo: Path, *args: str) -> S.Source:
    def read():
        r = W.git(repo, "diff", "--no-color", "--no-ext-diff", "-U0", *args, errors="replace")
        if not r.ok:
            raise RuntimeError((r.err or r.out).strip() or "git diff failed")
        return P.added_lines(r.out)

    return read


def _files_source(repo: Path, paths: list[str]) -> S.Source:
    def read():
        for rel in paths:
            text = (repo / rel).read_text(encoding="utf-8", errors="replace")
            yield from ((rel, i, line) for i, line in enumerate(text.splitlines(), 1))

    return read


def scan(
    repo: Path,
    *,
    paths: list[str] | None = None,
    staged: bool = False,
    commits: str = "",
    detectors: str = "",
    agent: str = "",
) -> O.Outcome:
    """Scan the staged change (default), ``commits`` (``A..B``) or ``paths``, with the
    detector groups in ``detectors`` (comma-separated; empty = every enabled one)."""
    del agent  # read-only: nothing is recorded, so no value can reach the event log
    if sum(bool(x) for x in (paths, staged, commits)) > 1:
        return O.refused(KIND, "scan one thing: --staged, --range A..B, or paths")
    try:
        rules = S.load(repo)
    except (
        P.PiiRulesError,
        OSError,
        UnicodeError,
    ) as exc:  # unreadable: never clean, never blocked
        return O.nothing(
            KIND, f"pii scan: UNAVAILABLE -- the rules do not load: {exc}", status="unavailable"
        )
    if commits and (commits.startswith("-") or any(c.isspace() for c in commits)):
        # a git option smuggled in as a range (`--output=FILE`) would be obeyed, not scanned
        return O.refused(KIND, f"not a commit range: {commits!r} (want A..B or a base)")
    groups = [g.strip() for g in detectors.split(",") if g.strip()]
    if bad := sorted(set(groups) - set(P.GROUPS)):
        return O.refused(KIND, f"unknown detector group(s) {', '.join(bad)}: {', '.join(P.GROUPS)}")
    if paths:
        source = _files_source(repo, list(paths))
    elif commits:
        source = _diff_source(repo, commits)
    else:
        source = _diff_source(repo, "--cached")
    report = S.run(source, rules, groups)
    limit = Config.load(repo).output.max_rows  # 0 lifts the cap, as for every list
    data = {
        "status": report.status,
        "findings": [asdict(f) for f in report.findings[: limit or None]],
        "total": len(report.findings),
        "blocking": len(report.blocking),
        "text": "\n".join(S.lines(report, limit)),
    }
    if report.error:
        return O.nothing(KIND, data["text"], **data)
    if report.blocking:
        return O.Outcome(kind=KIND, data=data, exit=O.FAIL, reason=data["text"])
    return O.ok(KIND, **data)
