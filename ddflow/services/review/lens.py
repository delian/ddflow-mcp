"""Two gates are two reviews: what each one asks, and whose answer it got (Bf9a9fe4848).

`rubber_duck` and `critic` sent one reviewer the same prompt, and an endpoint that caches its replies
answered the second gate with the first gate's reply. So the prompt names its gate and says what that
gate looks for (`asked`), the record keeps which prompt was sent and which replies came back
(`sources`), and an answer another gate of the item already has is no review of this one
(`own_answer`). A COMBINED review is one review for several gates on purpose; its record says so
(`combined_gates`) and it is never held against the gates it stands for.

Ports and adapters: no IO here. The reply ids come from the reviewer port's own answer, noted where it
is parsed (`transport.note_reply`).
"""

from __future__ import annotations

from typing import Any

from ...core.digest import content_digest
from .. import logblobs as LB
from .model import PARTIAL, REVIEWED, UNAVAILABLE, ReviewResult

LENSES = {
    "rubber_duck": "walk through the change step by step and check that it does what the intent "
    "claims: name every step, input or state for which it does something else",
    "critic": "try to refute the change and look for what is missing: a wrong design, a test that "
    "would pass without the change, a case nobody handled, a promise the code does not keep",
}


def asked(intent: str, gate: str, definition=None, evidence: dict[str, Any] | None = None) -> str:
    """``intent`` with the question of ``gate``: its lens, or the title of its ``definition`` when it
    has none. The intent of a combined review names every lens already."""
    if (evidence or {}).get("combined_gates"):
        return intent
    lens = LENSES.get(gate) or getattr(definition, "title", "")
    return (
        f"{intent.rstrip()}\n\nThis review is for the {gate} gate alone"
        + (f" -- {lens}" if lens else "")
        + "."
    )


def prompt_sha(system: str, users: list[str]) -> str:
    """Which question was asked: the digest of everything one reviewer was sent."""
    return content_digest("\0".join([system, *users]), errors="replace")


def sources(results: list[ReviewResult]) -> list[dict[str, Any]]:
    """What the record keeps of each reviewer's exchange: the prompt's digest and the reply ids."""
    return [{"reviewer": r.reviewer, "model": r.model, **r.origin} for r in results if r.origin]


def _earlier(it, gate: str, *, own: bool) -> list[tuple[str, dict[str, Any]]]:
    """(gate, source) of every recorded exchange of the item: of ``gate`` itself, or of the others.
    A combined review that stood for ``gate`` is its own."""
    found = []
    for run in it.gate_history if it is not None else ():
        evidence = run.evidence or {}
        if (run.gate == gate or gate in (evidence.get("combined_gates") or ())) != own:
            continue
        kept = LB.full(evidence).get("review_sources")
        found.extend((run.gate, s) for s in (kept if isinstance(kept, list) else ()))
    return found


def own_answer(res: ReviewResult, it, gate: str, say) -> ReviewResult:
    """``res``, or UNAVAILABLE when another gate of the item already has this answer: the same reply
    (a cache served it), or the same prompt to the same model. Nothing reviewed the change for
    ``gate`` then, and the next reviewer in the order is asked."""
    if res.status not in (REVIEWED, PARTIAL):
        return res
    replies = set(res.origin.get("replies") or ())
    for other, source in _earlier(it, gate, own=False):
        same = replies & set(source.get("replies") or ())
        if same:
            why = f"{len(same)} of {len(replies)} replies are the ones the {other} gate already got"
        elif res.origin and res.origin.get("prompt_sha") == source.get("prompt_sha"):
            if res.model != source.get("model"):
                continue
            why = f"it was sent the same prompt as for the {other} gate"
        else:
            continue
        res.status, res.findings, res.reviewed, res.chunks_reviewed = UNAVAILABLE, [], [], 0
        res.reason = f"no second review for {gate}: {why}. Each gate needs its own question: "
        res.reason += "does the project's review_user prompt still carry {{ intent }}?"
        return res
    if any(replies & set(s.get("replies") or ()) for _g, s in _earlier(it, gate, own=True)):
        say(
            f"→ {res.reviewer} gave {gate} the same reply as in an earlier round: nothing new was read"
        )
    return res
