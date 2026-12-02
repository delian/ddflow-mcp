"""Approval payloads, proof verification, and harness-channel attestation.

Flow: `ddflow approvals ask ID` prints the exact AskUserQuestion payload (the question is the text
ddflow rendered, with the ask id and digest, and two labelled options); the agent puts it to the
person; `ddflow approvals attest ID` finds the harness-written answer row in the session transcript
and records the ask answered at level 2 with the tool_use id as proof. The agent only couriers:
a row counts only when it is an accepted result for an AskUserQuestion whose tool_use asked
EXACTLY this question, with row ids that line up, after the request was filed.

What this does not prove (said in the probe and by `doctor`): that a person, not a script holding
the session, answered, and that the transcript file was not edited -- it is the agent's own uid's
file. Accepted for tier T2 only -- except a TYPED answer to a T3 act when the operator opted in
(`[approvals].accept_chat_for_t3`, D-RA-T3-chat), rated "L2-typed" and warned on at every use.
"""

from __future__ import annotations

import json
from math import isfinite
from pathlib import Path
from typing import Any

from ddflow.adapters import approval_site as _site
from ddflow.services.approvals import harness as _facade  # old callers patch H.find at runtime

from ....config import Config
from ....config_sections._layers import LAYERS, layer_path, read_toml
from ....core import clock
from ....core.model import fold
from ... import configwrite as CW
from ... import harnessreg
from ...actors import resolve_actor
from ...ask import engine as E
from .. import policy as PO
from . import _session, _transcript
from ._transcript import Attested, scan, scan_typed

WAITING = "nothing to attest yet: "
VIA = "harness"
LEVEL = 2
TYPED_PROOF = "typed:"
#: The grade a tier-3 act approved by a typed chat answer carries in the audit trail.
GRADE_T3_CHAT = "L2-typed"
KNOB_T3 = "approvals.accept_chat_for_t3"


def _forbidden(cfg: Config, *, site: _site.ApprovalSite | None = None) -> bool:
    """Resolve ambient approval restrictions through the policy adapter, never inline OS state."""
    layers = [layer_path(cfg.root, layer) for layer in LAYERS] if cfg.root is not None else []
    return (site or _site.DEFAULT).forbidden(cfg, layers, read_toml)


def chat_t3(cfg: Config) -> bool:
    """May a typed chat answer approve a tier-3 act under THIS config? Only when the operator set
    the opt-in in the machine-local layer: a value from the committed file or the environment is
    ignored (a cloned repository must not enable it), and `forbid_chat_for_t3` in any layer wins."""
    return bool(
        cfg.approvals.accept_chat_for_t3
        and cfg.sources.get(KNOB_T3) == "local"
        and not _forbidden(cfg)
    )


def typed_t3(row: dict[str, Any], cfg: Config, level: int) -> bool:
    """Is this answered row a T3 act approved by a verified typed chat answer under the opt-in?"""
    return (
        row["min_level"] > LEVEL
        and level == LEVEL
        and row.get("via") == VIA
        and str(row.get("proof", "")).startswith(TYPED_PROOF)
        and chat_t3(cfg)
    )


def labels(ask_id: str) -> tuple[str, str]:
    return (f"Approve {ask_id}", f"Deny {ask_id}")


#: The "approve + standing window" choice: how long it opens the window (hours, the window's
#: cap) and which generic standing rules it switches on. It is COUNT-independent of the
#: retry-threshold knob: this is the operator's IN-QUESTION opt-in, the retry rule is the
#: ask-refused-count fallback.
WINDOW_CHOICE_HOURS = 24
WINDOW_CHOICE_POLICY = (
    "complete_unavailable",
    "claim_unavailable",
    "skip_after_unavailable",
    "accept_baseline_red",
)


def window_label(ask_id: str) -> str:
    """The third AskUserQuestion option a GENERIC request offers: approve AND open the window."""
    return f"Approve {ask_id} + standing window ({WINDOW_CHOICE_HOURS}h)"


def _canon_of(row: dict[str, Any]) -> dict[str, Any]:
    """The canonical command record a command ask is of, from its JSON ``canon`` field."""
    canon = row.get("canon") or ""
    if not canon:
        return {}
    try:
        data = json.loads(canon)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _generic(cfg: Config, row: dict[str, Any], it: Any = None) -> bool:
    """May a request of this verb be answered with the standing-window choice? The generic
    T2 class the window pre-authorises (`[approvals].standing_verbs`), nothing else. A
    measured baseline-red partial only a person accepts (`policy.person_only_target`) is
    not coverable by the window, so the option is hidden there (Bdeb98fa2d1)."""
    if row["verb"] not in cfg.approvals.standing_verbs or row["min_level"] > LEVEL:
        return False
    if row["verb"] == PO.PINS_VERB:  # the window choice switches on the generic rules: not here
        return False
    if it is not None:
        if PO.person_only_target(it, row["verb"], str(_canon_of(row).get("target", ""))):
            return False
    return True


def _outcome(answer: str, ask_id: str) -> str | None:
    """The outcome an accepted answer expresses: approved (plain or +window), denied, or None."""
    yes, no = labels(ask_id)
    if answer in (yes, window_label(ask_id)):
        return E.APPROVED
    return E.DENIED if answer == no else None


def _surfaced_question(row: dict[str, Any]) -> str:
    """The exact question text the payload puts in the tool input. An approval's stored text
    already carries its id; a question's does not, so it is embedded here -- the transcript
    scanners filter on the ask id, and a question whose surface omits it is never found."""
    if row["type"] == E.QUESTION:
        return f"{row['text']} [{row['id']}]"
    return row["text"]


def payload(row: dict[str, Any], cfg: Config, *, state: Any = None) -> dict[str, Any]:
    """The AskUserQuestion input the agent must send, unaltered. An approval offers
    approve/deny (a generic request also the standing-window choice); a question offers its
    preset options (one is the answer) when it has them, else a free-text answer for exactly
    its text (no `options` key: the person types the answer)."""
    if row["type"] == E.QUESTION:
        q: dict[str, Any] = {
            "question": _surfaced_question(row),
            "header": "Question",
            "multiSelect": False,
        }
        opts = row.get("options") or []
        if opts:
            q["options"] = [
                {"label": str(o), "description": "answer the question with this option"}
                for o in opts
            ]
        return {"questions": [q]}
    yes, no = labels(row["id"])
    options = [
        {"label": yes, "description": "approve exactly this command, once"},
        {"label": no, "description": "deny it"},
    ]
    it = state.items.get(str(_canon_of(row).get("item", ""))) if state is not None else None
    if _generic(cfg, row, it):
        options.append(
            {
                "label": window_label(row["id"]),
                "description": (
                    f"approve this command AND pre-authorise the generic T2 class for "
                    f"{WINDOW_CHOICE_HOURS}h: sets approvals.standing_window_s and switches on "
                    f"the generic approvals.policy rules"
                ),
            }
        )
    return {
        "questions": [
            {
                "question": row["text"],
                "header": "Approval",
                "multiSelect": False,
                "options": options,
            }
        ]
    }


def find_all(cfg: Config, row: dict[str, Any]) -> list[Attested]:
    """Every accepted answer to this request's question, from transcripts touched since the
    request was filed (oldest first, both channels: an answer read after it was asked cannot
    sit before one read before it)."""
    since = clock.epoch(row["requested_at"], default=0.0)
    hits: list[Attested] = []
    surfaced = _surfaced_question(row)
    for path in _transcript._files(cfg, since):
        page: list[Attested] = []
        question_tools = tuple(sorted(_transcript._native_tools(cfg, path)))
        for hit in scan(path, surfaced, row["id"], question_tools):
            if _proves(hit, hit.tool_use_id, cfg):
                page.append(hit)  # attest only what verification can reproduce under this config
        page += [
            hit
            for hit in scan_typed(path, row, cfg.approvals.min_digest_chars)
            if _proves(hit, hit.tool_use_id, cfg)
        ]
        hits += sorted(page, key=lambda h: h.order)  # physical row order across parser channels
    for store in _session._session_stores(cfg):
        hits += [
            hit
            for hit in _session.scan_session_store(store, surfaced, row["id"], since)
            if _proves(hit, hit.tool_use_id, cfg)
        ]
    if hits and all(_epoch_if_known(h.at) is not None for h in hits):
        hits.sort(key=lambda h: clock.epoch(h.at, default=0.0))  # fmt: skip
    # An unknown-time answer must not jump behind an earlier dated answer. With any
    # missing timestamp, preserve absolute extraction/file order; complete dates sort normally.
    return hits


def _epoch_if_known(at: str) -> float | None:
    """Only a genuinely parseable timestamp has an order; missing/bad times are both unknown."""
    value = clock.epoch(at, default=float("nan"))
    return value if isfinite(value) else None


def find(cfg: Config, row: dict[str, Any], *, typed_only: bool = False) -> Attested | None:
    """The newest comparable answer, or no evidence when ordering is ambiguous.

    Fully dated candidates use time order. A missing/bad time can decide order only
    among rows of one transcript file; it cannot outrank a dated answer in another store.
    """
    hits = find_all(cfg, row)
    if typed_only:
        hits = [h for h in hits if h.channel == "typed"]
    if not hits:
        return None
    epochs = [_epoch_if_known(hit.at) for hit in hits]
    latest_index = max(
        (i for i, epoch in enumerate(epochs) if epoch is not None),
        key=lambda i: (epochs[i], i),
        default=None,
    )
    if latest_index is None:
        return hits[-1] if len({hit.file for hit in hits}) == 1 else None
    latest = hits[latest_index]
    for i, physical in enumerate(hits):
        if epochs[i] is None:
            if physical.file != latest.file:
                return None  # no time or absolute cross-store order exists: fail closed
            if i > latest_index:
                latest = physical  # actual later row in the latest dated answer's file
    return latest


def _declares_native_operation(tool: str, cfg: Config | None) -> bool:
    """Is this proof prefix an operation reserved for declared native parser evidence?"""
    return any(
        h.transcripts is not None and not h.transcripts.none and h.transcripts.question_tool == tool
        for h in harnessreg.load_in(cfg.root if cfg is not None else None)
    )


def _native_proof_owners(
    hit_path: Path, tool: str, exact: bool, namespace: str, cfg: Config | None
) -> set[str]:
    """Harnesses whose declared operation and transcript roots own this native proof."""
    owners: set[str] = set()
    descriptors = harnessreg.load_in(cfg.root if cfg is not None else None)
    for harness in descriptors:
        transcripts = harness.transcripts
        if transcripts is None or transcripts.none or transcripts.question_tool != tool:
            continue
        if not exact and namespace != harness.id:
            continue
        roots = _transcript._transcript_roots(transcripts, cfg)
        for root in roots:
            try:
                if hit_path.is_relative_to(_transcript._resolved(root)):
                    owners.add(harness.id)
                    break
            except (OSError, RuntimeError, ValueError):
                continue
    return owners


def _proves(hit: Attested, proof: Any, cfg: Config | None = None) -> bool:
    """Whether ``hit`` is the answer the recorded ``proof`` names. A reply-tool proof recorded
    before the tool named it holds its harness's id there, with the same ``<call>:<index>``.
    Only a harness that writes transcripts counts, so never ``typed:``, which grants more."""
    tool, _, place = hit.tool_use_id.partition(":")
    namespace, _, recorded = str(proof).partition(":")
    exact = hit.tool_use_id == str(proof)
    if exact and hit.channel == "typed":
        return True  # a descriptor operation named 'typed' cannot revoke a genuine typed row
    if exact and hit.channel != "native":
        return not _declares_native_operation(tool, cfg)
    if hit.channel != "native" or recorded != place:
        return False
    source = hit.file.strip()
    if not source:
        return False
    source_name = Path(source).name.lower()
    if not exact and not (source_name.startswith("rollout-") and source_name.endswith(".jsonl")):
        return False  # only the LEGACY <harness>:<call>:<index> proof assumed rollout naming

    # Native-operation proofs and their legacy <harness>:<call>:<index> form both resolve
    # through the descriptor that declares this operation and owns the source transcript root.
    # A different or ambiguous owner never borrows the proof namespace.
    try:
        hit_path = _transcript._resolved(source)
    except (OSError, RuntimeError, ValueError):
        return False
    return len(_native_proof_owners(hit_path, tool, exact, namespace, cfg)) == 1


def verify(row: dict[str, Any], cfg: Config) -> bool:
    """Re-check a recorded harness answer from the transcript (the level verifier): the proof
    tool_use id must still be there, answered the way the row records (approve, +window,
    deny, a question's chosen option, or a question's free text). A later duplicate answer to
    the same question does not undo it. Above LEVEL, only the structured typed-chat channel
    can qualify, however another parser's proof id is spelled."""
    hits = find_all(cfg, row)
    if row.get("min_level", 0) > LEVEL:
        hits = [hit for hit in hits if hit.channel == "typed"]
    if row.get("type") == E.QUESTION:
        if row.get("options"):
            # a multiple-choice question records the selected option as the outcome
            return any(
                _proves(h, row.get("proof"), cfg) and h.answer == row.get("outcome") for h in hits
            )
        return any(
            _proves(h, row.get("proof"), cfg) and h.answer == row.get("answer") for h in hits
        )
    return any(
        _proves(h, row.get("proof"), cfg) and _outcome(h.answer, row["id"]) == row.get("outcome")
        for h in hits
    )


def t3_refusal(row: dict[str, Any]) -> str:
    return (
        f"'{row['verb']}' needs level L{row['min_level']}: never approved over chat unless the "
        "operator opted in on the host ([approvals].accept_chat_for_t3 in .ddflow/local/config.toml; "
        "typed answers only, rated L2-typed)"
    )


def attest(
    log, cfg: Config, ask_id: str, *, repo: Path | None = None, now: float | None = None
) -> tuple[bool, str]:
    """Record the harness-attested answer to ``ask_id``. (ok, message); the ask engine still
    enforces expiry, digest and single answer. The standing-window choice also opens the window
    (sets `approvals.standing_window_s` and switches on the generic `approvals.policy` rules) as
    the person's own config, when ``repo`` names the repository."""
    if not cfg.approvals.accept_harness:
        return False, "the harness channel is off ([approvals].accept_harness)"
    ask_state = fold(log.read_all(), strict=False)
    row = E.get(ask_state, ask_id)
    if row is None:
        return False, f"no ask {ask_id}"
    t3 = row.get("min_level", 0) > LEVEL
    if t3 and not chat_t3(cfg):
        return False, t3_refusal(row)
    if E.status(row, now) != E.PENDING:
        return False, f"{ask_id} is {E.status(row, now)}"
    # Resolve through the old package facade so an existing caller that replaces H.find
    # still controls attestation after the modular split.
    hit = _facade.find(cfg, row, typed_only=t3)
    if hit is None:
        return False, WAITING + (
            f"no answer to {ask_id} in the transcripts under {', '.join(cfg.approvals.transcript_dirs)}"
            f": put `ddflow approvals ask {ask_id}` to the person with AskUserQuestion first"
        )
    if row["type"] == E.QUESTION:
        if row.get("options"):
            outcome = hit.answer  # a multiple-choice question: the selected option IS the outcome
            text = ""
        else:
            outcome = E.ANSWERED_WORD  # a free-text question: the text is the answer, not a label
            text = hit.answer
    else:
        outcome = _outcome(hit.answer, ask_id)
        if outcome is None:
            return False, f"the answer {hit.answer!r} is none of the labels for {ask_id}"
        text = ""
    actor = resolve_actor(
        cfg,
        f"harness:{Path(hit.file).stem}",
        credential_role=cfg.agent.operator_role,
        authenticated=True,
    )
    # The standing-window choice re-opens the window (B6e5e17ccda): its answer anchors
    # `policy.window_start`, so the operator re-arming a lapsed window re-opens it. When no
    # repo names where to write the config the window is not enabled, so it must not anchor.
    item = ask_state.items.get(str(_canon_of(row).get("item", "")))
    window_eligible = (
        row["type"] != E.QUESTION
        and hit.answer == window_label(ask_id)
        and _generic(cfg, row, item)
    )
    opened_window = window_eligible and repo is not None
    try:
        E.answer(
            log, cfg, ask_id, outcome, actor=actor, digest=row["digest"], text=text,
            via=VIA, level=LEVEL, proof=hit.tool_use_id, now=now, window=opened_window,
        )  # fmt: skip
    except E.AskRefused as exc:
        return False, str(exc)
    tail = ""
    if window_eligible:
        if repo is None:
            tail = " (the standing window was not written: no repository path)"
        else:
            res = CW.apply_edit(
                repo,
                CW.SetPairs(
                    (
                        ("approvals.standing_window_s", WINDOW_CHOICE_HOURS * 3600),
                        ("approvals.policy", list(WINDOW_CHOICE_POLICY)),
                    )
                ),
                layer="file",
                person=True,
            )
            if res.error:
                tail = f" (approved, but the standing window could not be enabled: {res.error})"
            else:
                tail = f"; enabled the standing window for {WINDOW_CHOICE_HOURS}h (generic policy rules on)"
    return True, f"{ask_id} {outcome} by the person who answered in {hit.file} ({hit.at}){tail}"


def attest_pending(
    log, cfg: Config, *, repo: Path | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    """Auto-attest every pending request whose canonical question already has an accepted
    answer in a transcript (B3068414423). The agent couriers the canonical `ask` payload to
    the person, the person answers in chat, and ONE call here attests each answered request
    from the harness-written transcript -- a chat answer alone flips it to answered, with no
    terminal and no `approve --all`. Each result is ``{"id", "ok", "message"}`` for one
    request that `attest` considered (nothing is invented: unanswered requests come back
    ``ok: False`` with `attest`'s waiting message)."""
    state = fold(log.read_all(), strict=False)
    done: list[dict[str, Any]] = []
    with _transcript._listing_cache():
        for row in E.pending(state, now):
            ok, message = attest(log, cfg, row["id"], repo=repo, now=now)
            done.append({"id": row["id"], "ok": ok, "message": message})
    return done


E.LEVEL_VERIFIERS[VIA] = verify
