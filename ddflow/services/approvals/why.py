"""Who or what approved a request, with the evidence (RA-why).

`classify` reads one folded ask row and names its approver class: ``operator`` (a person's
answer), ``window`` (a standing rule inside the standing window), ``policy`` (another standing
rule), ``retry`` (the retry-threshold rule), ``none`` (nothing approved it: waiting, denied,
withdrawn, expired, revoked) or ``unexplained`` (an approval whose markers contradict each
other). An approved answer that cannot be explained, or whose proof does not re-verify, carries
an ``anomaly`` text. Policy and window answers are ``automatic``: no person gave them, and a
report must not call them operator-approved. Read-only; the claimed level is shown beside the
verified one and only the verified one counts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ...config import Config
from ...core import clock
from ...core.handlers.asks import ANSWERED, asks_of
from ..ask import engine as E
from . import policy as PO

#: Rules recorded by `record_auto` (ddflow's own acceptance), not in the window table.
AUTO_RULES = {"baseline_red_auto"}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _none(row: dict[str, Any]) -> tuple[str, str]:
    state, outcome = row["state"], row["outcome"]
    if state == ANSWERED and outcome != E.APPROVED:
        return "none", f"{outcome or 'answered'} by {row['answered_by']}: nothing approved it"
    if state == "withdrawn" and outcome == E.APPROVED:
        return "none", f"revoked by {row.get('revoked_by', '')}: no longer approved"
    return "none", f"{state}: no one approved it"


def classify(row: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """The class, automatic flag, rule, verified level and anomaly of one ask row."""
    out: dict[str, Any] = {
        "class": "none", "automatic": False, "rule": "", "approver": "", "channel": "",
        "level": 0, "claimed_level": 0, "anomaly": "", "summary": "",
    }  # fmt: skip
    if row["state"] != ANSWERED or row["outcome"] != E.APPROVED:
        out["class"], out["summary"] = _none(row)
        return out
    by, via = row["answered_by"], row["via"]
    out.update(approver=by, channel=via, claimed_level=row["level"])
    out["level"] = E.verified_level(row, cfg)
    named = by.startswith("policy:")
    if row["policy"] and named and via == "policy" and row["source"] == "policy":
        rule = by[len("policy:") :]
        out.update(automatic=True, rule=rule)
        if rule == PO.RETRY_RULE_ID:
            out["class"] = "retry"
        elif rule in PO.RULES:
            out["class"] = "window"
        else:
            out["class"] = "policy"
        if rule not in PO.RULES and rule not in AUTO_RULES and rule != PO.RETRY_RULE_ID:
            out["anomaly"] = f"standing rule {rule!r} is not a registered rule"
        out["summary"] = f"automatic: standing rule {rule} approved it, no person did"
        return out
    if row["policy"] or named or via == "policy":
        out["class"] = "unexplained"
        out["anomaly"] = (
            "the answer's policy markers contradict each other (policy flag, `policy:` name, "
            "policy channel): not a standing rule's answer and not believed as a person's"
        )
        out["summary"] = f"unexplained: answered by {by!r} via {via!r}"
        return out
    out["class"] = "operator"
    verdict = E.judge(row, row["digest"])
    if not verdict.ok:
        out["anomaly"] = f"the answer does not verify: {verdict.reason}"
    out["summary"] = f"operator {by} via {via}, level L{out['level']}"
    return out


def _window_at(state, cfg: Config, row: dict[str, Any]) -> tuple[float, float]:
    """The standing window that was open when ``row`` was answered: anchored at the latest
    in-scope standing fire BEFORE it, or at the row's own answer when it opened the window.
    Never the live window, which a later fire may have moved."""
    at = clock.epoch(row["answered_at"], default=0.0)
    prior = [
        clock.epoch(r["answered_at"], default=0.0)
        for r in asks_of(state).values()
        if r["id"] != row["id"]
        and r["policy"]
        and r["answered_at"]
        and r["verb"] in cfg.approvals.standing_verbs
        and r["answered_by"] != f"policy:{PO.RETRY_RULE_ID}"
        and clock.epoch(r["answered_at"], default=0.0) <= at
    ]
    start = max(prior, default=at)
    return start, start + cfg.approvals.standing_window_s


def explain(state, cfg: Config, ask_id: str) -> dict[str, Any] | None:
    """The full account of one request, or None when there is no such ask."""
    row = asks_of(state).get(ask_id)
    if row is None:
        return None
    out = classify(row, cfg)
    ev: dict[str, Any] = {"digest": row["digest"], "answered_at": row["answered_at"]}
    if out["class"] == "operator":
        ev["attest_id"] = row["proof"]
        ev["source"] = row["source"]
    if out["class"] == "window":
        start, expires = _window_at(state, cfg, row)
        ev["rule_match"] = PO.RULES[out["rule"]].doc if out["rule"] in PO.RULES else ""
        ev["window_start"] = _iso(start)
        ev["window_expires"] = _iso(expires)
        if clock.epoch(row["answered_at"], default=0.0) >= expires:
            out["anomaly"] = (
                "the answer falls outside the standing window that was open when it was given"
            )
    elif out["class"] in ("retry", "policy"):
        ev["rule_match"] = (
            f"{row['notify']} unanswered refusal(s)" if out["class"] == "retry" else out["rule"]
        )
        ev["notified"] = bool(row["notify"])
    out["evidence"] = ev
    out["id"] = ask_id
    return out


def tag(row: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """Just the class and the automatic flag, for a list or log row."""
    c = classify(row, cfg)
    return {"class": c["class"], "automatic": c["automatic"], "anomaly": bool(c["anomaly"])}
