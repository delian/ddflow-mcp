"""The offline conformance of ONE driver descriptor (`ddflow harness test`).

The per-descriptor checks that need no recorded fixture, no probe and no install: the
facts overlay lists only well-formed facts, and a command-hooked descriptor's emit
variant resolves (its field map is total, so the variant is the one fallible resolution
worth checking here). The fixture-backed checks (E1 hook payloads, E4 argv, E5 stream and
the Lane contract) run in the test suite (`tests/test_driver_conformance.py`), the other
half of DRV-conformance. Together they are the one offline conformance suite; this module
is the half the CLI runs for a single descriptor.
"""

from __future__ import annotations

from ddflow.services import facts, harnessfacts, hookio
from ddflow.services import harnessreg as HR
from ddflow.services.parity import orchestration


def run(h) -> dict:
    """Run the descriptor-only checks for ``h`` and return ``{agent, status, checks}``.

    ``status`` is ``"ok"`` when every check passed and ``"failed"`` otherwise. Each check
    is ``{status, detail}``; a check nothing applies to is left out rather than recorded a
    silent pass about something that never ran.
    """
    checks: dict[str, dict] = {}
    hid = h.id

    fact_rows = harnessfacts.rows(h, absent=True)
    fact_problems: list[str] = []
    for row in fact_rows:
        if row["status"] not in facts.STATUSES:
            fact_problems.append(f"{row['fact']}: unknown status {row['status']}")
    for key, node in h.facts.items():
        fact_problems.extend(facts.problems(f"{hid}.{key}", node))
    if fact_problems:
        checks["facts"] = {"status": "failed", "detail": "; ".join(fact_problems)}
    else:
        checks["facts"] = {
            "status": "ok",
            "detail": f"{len(fact_rows)} fact row(s), all well-formed",
        }

    if h.hooks is not None and h.hooks.style in HR.COMMAND_HOOK_STYLES:
        # The plan is built from the descriptor in hand, not re-fetched by id: a local
        # descriptor (`ddflow harness add`) is not in the shipped registry, and an override
        # is the one under test, so `plan_for(hid)` would read the wrong (or no) descriptor.
        plan = hookio.Plan(
            hid,
            hookio.fieldmap(h.hooks.fields),
            h.hooks.emitter,
            h.hooks.inject,
            dict(h.hooks.events),
            h.hooks.deny,
        )
        # The field map resolves for any `[hooks.fields]` table (missing facts default,
        # unknown names drop), so the emit variant is the descriptor resolution that can
        # fail; the named-normalizer/emitter tables it replaced are gone by design
        # (tests/test_hook_core.py pins their removal).
        if plan.emitter not in hookio.EMIT_VARIANTS:
            checks["hooks"] = {
                "status": "failed",
                "detail": f"unresolved emit variant {plan.emitter!r}",
            }
        elif plan.deny and plan.deny != "none" and plan.deny not in hookio.DENY_REPLIES:
            checks["hooks"] = {
                "status": "failed",
                "detail": f"unresolved deny dialect {plan.deny!r}",
            }
        else:
            checks["hooks"] = {
                "status": "ok",
                "detail": plan.emitter,
            }

    cap = getattr(h, "capabilities", None)
    if cap is None or cap.none:
        checks["capabilities"] = {"status": "ok", "detail": "not declared (unknown)"}
    else:
        # The values and their sources are validated at parse; the grade reuses the report's
        # verified() so the check and the report never disagree about what is a sourced fact.
        declared = sorted(orchestration.verified(cap))
        checks["capabilities"] = {
            "status": "ok",
            "detail": ", ".join(declared) or "declared, none verified",
        }

    checks["headless"] = _headless(h)

    states = {c["status"] for c in checks.values()}
    # failed beats unverified beats ok: a declared section nobody read is never a pass
    status = "failed" if "failed" in states else "unverified" if "unverified" in states else "ok"
    return {"agent": hid, "status": status, "checks": checks}


def _headless(h) -> dict:
    """Grade ``[headless]``: the facts it gives are counted by their status, so a descriptor whose
    headless values nobody read says so (``unverified``) instead of passing over an unknown.
    Malformed means a declared section with no launch command."""
    head = getattr(h, "headless", None)
    if head is None or head.none:
        return {"status": "ok", "detail": "not declared (unknown)"}
    if not head.argv:
        return {"status": "failed", "detail": "headless declared but gives no argv"}
    rows = [r for r in harnessfacts.rows(h) if r["fact"].startswith("headless.")]
    read = [r["fact"] for r in rows if r["status"] in facts.READABLE]
    left = [r["fact"] for r in rows if r["status"] not in facts.READABLE]
    detail = f"{len(read)} read (verified or documented), {len(left)} unverified"
    detail += ": " + ", ".join(left) if left else ""
    return {"status": "ok" if read else "unverified", "detail": detail}
