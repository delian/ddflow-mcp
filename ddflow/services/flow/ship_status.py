"""PR flow: an item's checks, bot verdicts and reviews, read live (CS-forge-checks-read).

`pr_checks` asks the forge once each for the request, its checks, reviews and threads,
and says in a few lines what a person needs: "Claude Code Review: 2 Important open",
"checks: 4 passed, 1 failing (lint)", "mergeable: conflicting", who approved. Read live,
never stored: the checks are the forge's, and SH-pr-ship / SH-pr-steward-loop / SH-merge-
policy consume this same report.

Trust: check output, review bodies and logs are text a PR author or a CI job can write.
Each is capped (the adapters keep a tail), secret-redacted with the project's redaction
and fenced as DATA (`ddflow.core.provenance.fence`, trust "imported" from the forge URL)
before it leaves this module -- never an instruction. A bot review with no verdict is said
as "no verdict", never as zero findings; a forge that cannot be asked is `unavailable`.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...config import Config
from ...core import bot_reviews as BR
from ...core import pr_approvers as PA
from ...core.model import State
from ...core.provenance import IMPORTED, Origin, fence
from ...infra import forge as FG
from ..export.safe import redact_text

#: Rows of each kind a report carries: one forge page. More are cut, and said.
ROWS_MAX = 100
#: A check's name is shown in summary lines: redacted and clipped (any workflow names one).
NAME_MAX = 100
_DONE_OK = {"success", "neutral", "skipped"}


@dataclass
class ChecksReport:
    number: int = 0
    url: str = ""
    head_sha: str = ""
    mergeable: str = ""
    unresolved: int = -1
    checks: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    bots: list[dict[str, Any]] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)
    log: str = ""
    cut: list[str] = field(default_factory=list)
    refused: str = ""
    unavailable: str = ""


def bounded(rows: list[Any]) -> list[Any]:
    return rows[:ROWS_MAX]


def _plain(cfg: Config, text: str) -> str:
    """An untrusted one-line label (a check's name): redacted, control characters and
    newlines dropped, clipped -- it is shown bare in summary lines."""
    clean = redact_text(text, cfg).text
    return "".join(ch if ch.isprintable() else " " for ch in clean).strip()[:NAME_MAX]


def _safe(cfg: Config, kind: str, ident: str, text: str, url: str, inline: bool = False) -> str:
    """Redacted, then fenced as forge DATA (multi-line kept unless ``inline``: a log is read
    line by line)."""
    if not text:
        return ""
    clean = redact_text(text, cfg).text
    return fence(kind, ident, clean, Origin(IMPORTED, source=url), inline=inline)


def pr_checks(
    repo: Path, cfg: Config, st: State, item: str, *, log: str = "", max_chars: int = 0
) -> ChecksReport:
    """An item's checks, bot verdicts, reviews and open threads; with ``log``, the tail of
    that check's log (one of the listed ``log_ref``s), at most ``max_chars``."""
    rep = ChecksReport()
    it = st.items.get(item)
    if it is None or it.pr is None or not it.pr.number:
        rep.refused = f"{item} has no pull request: nothing to read checks from"
        return rep
    rep.number, rep.url = it.pr.number, it.pr.url
    try:
        got = _read(FG.detect(repo, cfg), it.pr.number, log, max_chars)
    except FG.ForgeUnavailable as exc:
        rep.unavailable = str(exc)
        return rep
    except (FG.ForgeError, ValueError) as exc:
        rep.refused = str(exc)
        return rep
    _fill(rep, cfg, log, *got)
    return rep


def _read(forge: FG.Forge, number: int, log: str, max_chars: int) -> tuple[Any, ...]:
    """One read of each: the request, its checks, reviews, threads (and the log tail)."""
    need = ("view", "checks", "reviews", "threads") + (("check_log",) if log else ())
    missing = [m for m in need if not callable(getattr(forge, m, None))]
    if missing:
        raise FG.ForgeUnavailable(f"the {forge.name} adapter cannot read {', '.join(missing)}")
    info = forge.view(number)
    checks, reviews, threads = forge.checks(number), forge.reviews(number), forge.threads(number)
    if log and log not in {c.log_ref for c in checks}:
        refs = ", ".join(c.log_ref for c in checks[:10] if c.log_ref) or "none"
        raise ValueError(f"no check with log ref {log!r} on #{number} (refs: {refs})")
    text = forge.check_log(log, max_chars or FG.FEEDBACK_MAX) if log else ""
    return info, checks, reviews, threads, text


def _fill(
    rep: ChecksReport,
    cfg: Config,
    log: str,
    info: FG.PRInfo,
    checks: list[Any],
    reviews: list[Any],
    threads: list[Any],
    text: str,
) -> None:
    rep.url = info.url or rep.url
    rep.head_sha, rep.mergeable = info.head_sha, info.mergeable
    rep.unresolved = sum(1 for t in threads if not t.resolved)
    rep.cut = [
        f"{kind}: showing {ROWS_MAX} of {len(rows)}"
        for kind, rows in (("checks", checks), ("reviews", reviews))
        if len(rows) > ROWS_MAX
    ]
    rows = [c.as_dict() for c in bounded(checks)]
    for row in rows:  # names first: a verdict's label is the check's (untrusted) name
        row["name"] = _plain(cfg, row["name"])
    rep.bots = [v.as_dict() for v in BR.verdicts(rows, cfg.flow.pr_review_apps)]
    for row in rows:
        row["title"] = _safe(cfg, "forge-check-title", row["name"], row["title"], rep.url, True)
        row["text"] = _safe(cfg, "forge-check", row["name"], row["text"], rep.url)
    rep.checks = rows
    rep.reviews = [
        {**r.as_dict(), "body": _safe(cfg, "forge-review", r.login, r.body, rep.url)}
        for r in bounded(reviews)
    ]
    rep.log = _safe(cfg, "forge-log", log, text, rep.url) if log else ""
    clean = [replace(c, name=row["name"]) for c, row in zip(bounded(checks), rows, strict=True)]
    rep.summary = _summary(rep, info, clean, bounded(reviews))


def _summary(
    rep: ChecksReport, info: FG.PRInfo, checks: list[Any], reviews: list[Any]
) -> list[str]:
    lines = [b["line"] for b in rep.bots]
    passed = [c for c in checks if c.status == "completed" and c.conclusion in _DONE_OK]
    # A completed check with any conclusion not known to be fine counts as failing:
    # a new forge word must never vanish from every bucket.
    failing = [c for c in checks if c.status == "completed" and c.conclusion not in _DONE_OK]
    pending = [c for c in checks if c.status != "completed"]
    if checks:
        line = f"checks: {len(passed)} passed, {len(failing)} failing"
        if failing:
            line += f" ({', '.join(c.name for c in failing[:5])})"
        lines.append(line + f", {len(pending)} pending")
    else:
        lines.append("checks: none reported on this head")
    lines.append(f"mergeable: {rep.mergeable or 'not reported'}")
    lines.append(f"unresolved threads: {rep.unresolved}")
    lines += _review_lines(info, reviews)
    return lines


def _review_lines(info: FG.PRInfo, reviews: list[Any]) -> list[str]:
    """Who approved or asked for changes; a bot's approval is named as not counted
    (SH-bot-approval-guard's rule, `ddflow.core.pr_approvers.is_bot`)."""
    latest: dict[str, Any] = {}
    for r in reviews:
        if r.state in ("approved", "changes_requested", "dismissed"):
            latest[r.login] = r  # the forge lists them oldest first: the last one stands
    names: dict[str, list[str]] = {}
    for r in latest.values():
        key = r.state
        if r.state == "approved" and PA.is_bot(r.login, r.kind):
            key = "bot_approved"
        elif r.state == "approved" and r.kind not in ("user",):
            key = "unknown_approved"  # the forge could not say whether it is a person
        names.setdefault(key, []).append(r.login)
    out = []
    if names.get("approved"):
        out.append(f"approved by {', '.join(names['approved'])}")
    if names.get("changes_requested"):
        out.append(f"changes requested by {', '.join(names['changes_requested'])}")
    if names.get("unknown_approved"):
        out.append(
            f"approval of unknown account kind, not counted: {', '.join(names['unknown_approved'])}"
        )
    if names.get("bot_approved"):
        out.append(f"bot approval not counted: {', '.join(names['bot_approved'])}")
    if not out:
        out.append("reviews: none deciding yet")
    return out
