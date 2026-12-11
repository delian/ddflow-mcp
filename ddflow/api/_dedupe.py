"""The add-time duplicate check, shared by every add (decision D-no-duplicates).

Each add path -- task, phase, bug, lesson, decision, research, memory, rule; never a session
prompt or note -- calls ``check_add`` BEFORE it writes, and applies what comes back:

* a **refusal** (exit 3, "possible duplicate") carrying the candidates, when the text
  looks like an existing record and nobody has said what it is;
* an **extension** -- the text goes onto the existing record as a ``record.extended``
  and no new id is made -- when the answer is ``merge_into X`` / ``duplicate_of X`` and X
  is still open and unclaimed (or the text is an exact copy of such a record); ``extends X``
  extends only a kind outside ``LINK_ONLY_KINDS`` such as a bug, lesson or memory, and files
  a new record linked to X for a kind in ``LINK_ONLY_KINDS`` (task, phase, research,
  decision);
* otherwise **fields** for the add event: a link to X when X is claimed, in progress or
  closed (a NEW record, so nothing is lost), and the ``dedupe`` answer, which is recorded
  for every answer including ``new``.

``check_add`` is a function, not only a step inside the add paths: the importer calls it
(or passes ``on_match = "off"`` through the config it hands over) to decide how a batch
of records meets what is already filed.

The answer is ONE small record (``Answer``) rather than another loose keyword on every
add function: ``task_add`` already carries twelve (BACKLOG B179).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import outcome as O
from ..core import textsim
from ..infra.store import Store, similar_records
from ..services import bugsim
from ..services import searchcore as SC
from ..services import similar as sim
from ._dedupe_extend import extend  # noqa: F401  (re-exported: DD.extend)
from ._dedupe_reason import reason as _reason

#: What an add can be answered with. ``new``: not a duplicate, record it. The others point
#: at an existing record (``Answer.target``).
RELATIONS = ("new", "extends", "duplicate_of", "related")
#: Also accepted as an answer, never offered: append to the target instead of filing a
#: record (the old behaviour of ``extends``, now explicit -- B-extends-merges-into-open-target).
MERGE_INTO = "merge_into"
#: Kinds ``extends`` files a new record linked to instead of writing onto it: items whose
#: OWNER decides what is on them (task, phase, research), and decisions, which are never
#: edited in place (D-no-deletion; B-decision-extends-mutates-old-record). ``merge_into``
#: still appends to the rest; for a decision it is refused (see ``_point``).
LINK_ONLY_KINDS = ("task", "phase", "research", "decision")
#: Words listed to explain one match: enough to see why, few enough to read at a glance.
SHARED_WORDS = 5


def split_answer(spec: str) -> tuple[str, str]:
    """(relation, target) of an answer spec; ("", "") when empty. ``duplicate`` and ``dup``
    are ``duplicate_of``."""
    words = (spec or "").replace(":", " ").replace("=", " ").split()
    if not words:
        return "", ""
    rel = {"duplicate": "duplicate_of", "dup": "duplicate_of"}.get(words[0], words[0])
    return rel, " ".join(words[1:])


@dataclass(frozen=True)
class Answer:
    """What the adder says about a possible duplicate: ``new``, or ``extends`` /
    ``duplicate_of`` / ``related`` / ``merge_into`` plus the record it points at."""

    relation: str = ""
    target: str = ""
    #: A dry run: ``check_add`` writes nothing and returns the candidates (``--check``,
    #: ``check_only``). The add function returns it as it returns a refusal.
    check_only: bool = False

    @classmethod
    def parse(cls, spec: str) -> Answer:
        """``new``, ``extends X``, ``duplicate_of X`` (also ``duplicate X``), ``related X``,
        ``merge_into X``;
        a colon or equals sign may stand for the space. Empty is no answer. Anything else
        keeps its relation so ``problem`` can say what is wrong with it."""
        return cls(*split_answer(spec))

    def __bool__(self) -> bool:
        return bool(self.relation)

    @property
    def problem(self) -> str:
        if self.check_only and self.relation:
            return "a dry run (check) cannot also carry an answer: drop one of them"
        if not self.relation:
            return ""
        if self.relation not in (*RELATIONS, MERGE_INTO):
            return f"unknown answer {self.relation!r}: one of {', '.join((*RELATIONS, MERGE_INTO))}"
        if self.relation == "new" and self.target:
            return "'new' names no record"
        if self.relation != "new" and not self.target:
            return f"{self.relation!r} needs the id of the record it points at"
        return ""


@dataclass
class Checked:
    """The verdict on one add. At most one of ``refusal`` / ``extension`` is set."""

    refusal: O.Outcome | None = None
    #: The existing record the text was added to instead of making a new one:
    #: {target, kind, relation, text, score, auto}. Applied by ``extend``.
    extension: dict[str, Any] | None = None
    #: Merged into the add event's data: ``extends`` / ``duplicate_of`` / ``related`` and
    #: the ``dedupe`` answer.
    fields: dict[str, Any] = field(default_factory=dict)
    #: Candidates (id, kind, title, state, score, shared) the adder was shown.
    shown: list[dict[str, Any]] = field(default_factory=list)
    #: Set when the check could not run (an index that would not open); the add goes ahead.
    unavailable: str = ""
    #: Who is told, for a link onto a record somebody is working: {id, state, holder} --
    #: ``holder`` is the agent holding its lease, '' when nobody does (it is closed).
    notify: dict[str, str] = field(default_factory=dict)
    #: ``related`` also links the other way, after the add: [(subject, target)].
    back_links: list[tuple[str, str]] = field(default_factory=list)

    def data(self) -> dict[str, Any]:
        """What an add's result carries about the check, whatever the outcome."""
        out: dict[str, Any] = {}
        if self.shown:
            out["candidates"] = self.shown
        answer = self.fields.get("dedupe")
        if answer:
            out["dedupe"] = answer
        for relation in ("extends", "duplicate_of", "related"):
            if relation in self.fields:
                out[relation] = self.fields[relation]
        if self.notify:
            out["holder"] = self.notify
        if self.unavailable:
            out["dedupe_unavailable"] = self.unavailable
        return out


def kind_of(st, rid: str) -> str:
    """The kind of the record ``rid``, or '' when the log holds no such record."""
    it = st.items.get(rid)
    if it is not None and not it.removed:
        return it.kind
    for kind, table in (
        ("bug", st.bugs),
        ("lesson", st.lessons),
        ("decision", st.decisions),
        ("research", st.research),
    ):
        if rid in table:
            return kind
    mm = st.memories.get(rid)
    return "memory" if mm is not None and mm.live else ""


def _held(it, now: float | None, grace_s: int) -> bool:
    """Is ``it`` held by a LIVE lease: no recorded expiry and inside its TTL plus grace.
    A claim whose holder stopped renewing is not "claimed", recorded or not."""
    return bool(it and it.lease and it.lease.live(time.time() if now is None else now, grace_s))


def record_state(
    state, rid: str, kind: str, *, now: float | None = None, grace_s: int = 0
) -> tuple[str, str]:
    """(headline, state) of one indexed record, as a person reads them: an item's title
    and where it is in the queue, a bug's summary and whether it is fixed. ``grace_s`` is
    `[lease].grace_s`: a claim is held while it is live under it."""
    if kind in ("task", "phase"):
        it = state.items.get(rid)
        if it is None:
            return "", "unknown"
        if _held(it, now, grace_s) and it.state not in ("done", "abandoned"):
            return it.title, f"claimed by {it.lease.holder}"
        return it.title, it.state
    if kind == "bug":
        bg = state.bugs.get(rid)
        if bg is None:
            return "", "unknown"
        return bg.title or bg.summary, bg.resolution or "open"
    if kind == "lesson":
        ls = state.lessons.get(rid)
        return (ls.title, "superseded" if ls.superseded_by else "active") if ls else ("", "unknown")
    if kind == "decision":
        dc = state.decisions.get(rid)
        return (dc.title, dc.status or "active") if dc else ("", "unknown")
    if kind == "research":
        rs = state.research.get(rid)
        return (rs.question, rs.verdict.lower() or "recorded") if rs else ("", "unknown")
    if kind == "memory":
        mm = state.memories.get(rid)
        return (mm.text, "live") if mm else ("", "unknown")
    return "", "unknown"


def extendable(st, rid: str, kind: str, *, now: float | None = None, grace_s: int = 0) -> bool:
    """May text be appended to ``rid``? Only while nobody is relying on it as written: an
    OPEN, UNCLAIMED task or phase, an unresolved bug, a lesson not superseded, research, a
    live memory. A decision is NEVER appended to (D-no-deletion). Claimed, running, done,
    fixed, superseded or a decision: file a new record that links to it instead."""
    if kind in ("task", "phase"):
        it = st.items.get(rid)
        return bool(it and it.state == "open" and not _held(it, now, grace_s))
    if kind == "bug":
        bg = st.bugs.get(rid)
        return bool(bg and not bg.resolution)
    if kind == "lesson":
        ls = st.lessons.get(rid)
        return bool(ls and not ls.superseded_by)
    if kind == "decision":
        # Never editable in place (D-no-deletion; B-decision-extends-mutates-old-record):
        # no answer appends text or globs to a decision.
        return False
    return kind in ("research", "memory")


def rows(st, matcher, cands, text: str, *, grace_s: int = 0) -> list[dict[str, Any]]:
    """Candidates as a person reads them: what it is, where it stands, how close it
    scored and which words it shares. One implementation for ``similar`` and the add
    check, so the two show the same thing."""

    n, df = matcher.doc_freq(textsim.tokens(text))
    records = {r["id"]: r for r in similar_records(st)}
    mine = set(textsim.tokens(text))
    out = []
    for c in cands:
        r = records.get(c.id, {"title": "", "body": ""})
        shared = set(textsim.tokens(r["title"], r["body"])) & mine
        ranked = sorted(shared, key=lambda t: (-textsim.idf(df.get(t, 0), n), t))
        headline, where = record_state(st, c.id, c.kind, grace_s=grace_s)
        row = {
            "id": c.id,
            "kind": c.kind,
            "title": " ".join((headline or r["body"]).split())[:200],
            "state": where,
            "score": c.score,
            "shared": ranked[:SHARED_WORDS],
            "flags": [f for f in c.flags if f != "same_item"],
        }
        bg = st.bugs.get(c.id) if c.kind == "bug" else None
        if bg is not None:
            row.update({"severity": bg.severity} if bg.severity else {})
            if bg.item:  # only a bug filed against an item carries one
                row["item"] = bg.item
            if bg.scope != "project":  # shown only when it is the unusual one
                row["scope"] = bg.scope
        out.append(row)
    return out


def options(rows_: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The answers offered with a refusal: ``new``, then each relation to each candidate."""
    out = [{"relation": "new", "target": ""}]
    for r in rows_:
        out += [{"relation": rel, "target": r["id"]} for rel in RELATIONS[1:]]
    return out


@dataclass(frozen=True)
class Record:
    """The record about to be added, as the check reads it. ``event_kind`` is the add's
    event, so a refusal renders like the add; ``rid`` the id it will be filed under;
    ``item`` what it is filed against (a bug's item, a task's parent)."""

    kind: str
    event_kind: str
    rid: str
    title: str = ""
    body: str = ""
    item: str = ""

    @property
    def text(self) -> str:
        return "\n".join(x for x in (self.title, self.body) if x)


def _assess(repo: Path, log, cfg: Config, st, rec: Record) -> tuple[Any, list[dict], str]:
    """(assessment, candidate rows, why the check could not run)."""

    dd = cfg.dedupe
    if dd.on_match == "off" or rec.kind not in dd.kinds:
        return sim.Assessment("off"), [], ""
    try:
        store = Store(repo, cfg)
        store.ensure(log)
        with SC.matcher(store) as matcher:
            record = {
                "id": rec.rid,
                "kind": rec.kind,
                "title": rec.title,
                "body": rec.body,
                "item": rec.item,
            }
            found = sim.assess(matcher, record, cfg)
            if rec.kind == "bug":
                found = _bug_semantic(repo, cfg, st, rec, found)
            shown = (
                rows(st, matcher, found.candidates, rec.text, grace_s=cfg.lease.grace_s)
                if found.candidates
                else []
            )
            return found, shown, ""
    except (LookupError, OSError) as exc:
        return sim.Assessment("off"), [], f"{type(exc).__name__}: {exc}"


def _bug_semantic(
    repo: Path, cfg: Config, st, rec: Record, found: sim.Assessment
) -> sim.Assessment:
    """Add the bugs the SEMANTIC matcher matches when the token matcher did not already ask.

    Two differently-worded reports of one defect share no content word and escape the
    overlap engine; the embedder (`services.embed`, the one semantic port, D-unify 2) sees
    them. This is an ADDITION to `assess`: it never vetoes a token match and never runs
    when the check is off. When the embedder cannot run it adds nothing and the overlap
    answer stands, so a filing is never refused that would not have been without it.
    """
    if found.action in ("off", "ask"):
        return found
    bugs = [r for r in similar_records(st) if r["kind"] == "bug"]
    hits, _note = bugsim.semantic_hits(repo, cfg, rec.text, bugs, floor=cfg.dedupe.show_floor)
    if not hits:
        return found
    existing = {c.id for c in found.candidates}
    added = [sim.Candidate(i, "bug", s, ("semantic",)) for i, s in hits if i not in existing]
    if not added:
        return found
    # The action is the STRONGEST of the token matcher's and the semantic add's -- a token
    # `warn` is a warning, never downgraded to `show`, and a semantic hit asks the same way
    # one does (score at the ask threshold with enough words). `found` is not `ask`/`off`
    # here (those return early), so only `none`/`show`/`warn` reach this point.
    asks = found.action == "warn" or (
        any(c.score >= cfg.dedupe.ask_threshold for c in added)
        and found.words >= cfg.dedupe.min_words
    )
    if not asks:
        return sim.Assessment("show", [*found.candidates, *added], found.words)
    return sim.Assessment(
        "ask" if cfg.dedupe.on_match == "ask" else "warn", [*found.candidates, *added], found.words
    )


def _bad_answer(st, rec: Record, answer: Answer) -> str:
    bad = answer.problem
    if bad or not answer.target:
        return bad
    if answer.target == rec.rid:
        return "a record cannot point at itself"
    if not kind_of(st, answer.target):
        return f"no such record {answer.target!r} to point at"
    return ""


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _answered_by_filing(row: dict[str, Any], rec: Record) -> bool:
    """A candidate filed against, or on the same item as, the new record is already answered."""
    return (
        "filed_against" in row["flags"]
        or "same_item" in row["flags"]
        or bool(rec.item and row.get("item") == rec.item)
    )


def _named_cross_kind(shown: list[dict[str, Any]], rec: Record, cfg: Config) -> Answer:
    """A task that names a bug tracks that bug, so the pair is related, not duplicate."""
    if rec.kind != "task" or not cfg.dedupe.task_names_bug_related:
        return Answer()
    return Answer(
        "related",
        next(
            (
                r["id"]
                for r in shown
                if r["kind"] == "bug"
                and "named" in r["flags"]
                and ("identical" not in r["flags"] or _answered_by_filing(r, rec))
            ),
            "",
        ),
    )


def _exact_cross_refusal(
    found: Any, shown: list[dict[str, Any]], rec: Record, cfg: Config
) -> O.Outcome | None:
    exact = found.identical
    if exact is None or exact.kind == rec.kind:
        return None
    exact_row = next((r for r in shown if r["id"] == exact.id), None)
    if exact_row is not None and (
        "filed_against" in exact_row["flags"]
        or "same_item" in exact_row["flags"]
        or (rec.item and exact_row.get("item") == rec.item)
    ):
        return None
    return O.refused(
        rec.event_kind,
        _reason(shown, min(cfg.dedupe.show_floor, cfg.dedupe.ask_threshold)),
        id=rec.rid,
        candidates=shown,
        options=options(shown),
    )


def _ask_trigger_refusal(shown: list[dict[str, Any]], rec: Record, cfg: Config) -> O.Outcome | None:
    named_bugs = (
        {
            r["id"]
            for r in shown
            if rec.kind == "task" and r["kind"] == "bug" and "named" in r["flags"]
        }
        if cfg.dedupe.task_names_bug_related
        else set()
    )
    triggers = [
        r
        for r in shown
        if r["score"] >= cfg.dedupe.ask_threshold
        and r["id"] not in named_bugs
        and "filed_against" not in r["flags"]
        and "same_item" not in r["flags"]
        and not (rec.item and r.get("item") == rec.item)
        and not sim.related_only(
            sim.Candidate(r["id"], r["kind"], r["score"], tuple(r["flags"])), rec.kind, cfg.dedupe
        )
    ]
    if not triggers:
        return None
    return O.refused(
        rec.event_kind,
        _reason(shown, min(cfg.dedupe.show_floor, cfg.dedupe.ask_threshold)),
        id=rec.rid,
        candidates=shown,
        options=options(shown),
    )


def _identical_text_refusal(
    shown: list[dict[str, Any]], rec: Record, cfg: Config
) -> O.Outcome | None:
    # The text is another kind's own duplicate only when EVERY field it has says what that
    # record's headline says (or the digests are identical); sharing the title alone is not
    # that. Identical text asks whatever min_words and the related-only policy say.
    fields = [_norm(x) for x in (rec.title, rec.body) if x.strip()]
    hit = next(
        (
            r
            for r in shown
            if r["kind"] != rec.kind
            and (
                "identical" in r["flags"]
                or (fields and all(f == _norm(r["title"]) for f in fields))
            )
            and not _answered_by_filing(r, rec)
            and not (rec.item and r.get("item") == rec.item)
        ),
        None,
    )
    if hit is None:
        return None
    return O.refused(
        rec.event_kind,
        _reason(shown, min(cfg.dedupe.show_floor, cfg.dedupe.ask_threshold)),
        id=rec.rid,
        candidates=shown,
        options=options(shown),
    )


def _choose_nonask(
    found: Any, shown: list[dict[str, Any]], rec: Record, cfg: Config
) -> tuple[Answer, bool, O.Outcome | None]:
    """Choose behavior for warn/show/additions without an ask/refusal."""
    # ``warn`` never refuses (on_match = "warn" prints the candidates and adds). A ``show``
    # assessment already applied the ask predicate to the candidates it saw, so the
    # re-score below honours the same knobs: min_words and the related-only policy.
    if cfg.dedupe.on_match == "ask":
        refusal = _exact_cross_refusal(found, shown, rec, cfg)
        if refusal is None and found.action == "show" and found.words >= cfg.dedupe.min_words:
            refusal = _ask_trigger_refusal(shown, rec, cfg)
        if refusal is None:
            refusal = _identical_text_refusal(shown, rec, cfg)
        if refusal is not None:
            return Answer(), False, refusal
    named = _named_cross_kind(shown, rec, cfg)
    if named.target:
        return named, True, None
    return Answer(), False, None


def _choose_ask(
    found: Any, shown: list[dict[str, Any]], rec: Record, cfg: Config
) -> tuple[Answer, bool, O.Outcome | None]:
    exact = found.identical
    if exact is not None and exact.kind == rec.kind:
        return Answer("duplicate_of", exact.id), True, None
    refused = _exact_cross_refusal(found, shown, rec, cfg)
    if refused is not None:
        return Answer(), False, refused
    identical_refusal = _identical_text_refusal(shown, rec, cfg)
    if identical_refusal is not None:
        return Answer(), False, identical_refusal
    if found.words >= cfg.dedupe.min_words:  # a short text asks only through identity above
        refused = _ask_trigger_refusal(shown, rec, cfg)
        if refused is not None:
            return Answer(), False, refused
    named = _named_cross_kind(shown, rec, cfg)
    if named.target:
        return named, True, None
    # Only a BUG exempted by its item (filed on the task's own item) may let a task through
    # here; any other record at the threshold -- same kind, a note when the knob asks for
    # notes -- is still a copy, whatever its item says.
    blocking = any(
        "filed_against" not in r["flags"]
        and not (rec.kind == "task" and r["kind"] == "bug")
        and (
            "identical" in r["flags"]
            or (r["score"] >= cfg.dedupe.ask_threshold and found.words >= cfg.dedupe.min_words)
        )
        for r in shown
    )
    if not blocking:
        return Answer(), False, None
    return (
        Answer(),
        False,
        O.refused(
            rec.event_kind,
            _reason(shown, min(cfg.dedupe.show_floor, cfg.dedupe.ask_threshold)),
            id=rec.rid,
            candidates=shown,
            options=options(shown),
        ),
    )


def _choose_answer(
    answer: Answer,
    found: Any,
    shown: list[dict[str, Any]],
    rec: Record,
    cfg: Config,
) -> tuple[Answer, bool, O.Outcome | None]:
    if answer:
        return answer, False, None
    if found.action == "ask":
        return _choose_ask(found, shown, rec, cfg)
    return _choose_nonask(found, shown, rec, cfg)


def _apply_answer(
    st,
    rec: Record,
    chosen: Answer,
    auto: bool,
    shown: list[dict[str, Any]],
    out: Checked,
    score: float | None,
    found_action: str,
    grace_s: int,
    *,
    names_bug_related: bool = True,
) -> Checked:
    cands = [{"id": r["id"], "score": r["score"]} for r in shown]
    if not chosen:
        if found_action == "warn":
            out.fields["dedupe"] = {"answer": "new", "score": score, "candidates": cands}
            out.fields["dedupe"]["warned"] = True
        return out
    if chosen.relation == "new":
        out.fields["dedupe"] = {"answer": "new", "score": score, "candidates": cands}
        return out
    hit = next((r for r in shown if r["id"] == chosen.target), None)
    note: dict[str, Any] = {
        "answer": chosen.relation,
        "target": chosen.target,
        "score": hit["score"] if hit else None,
        "candidates": cands,
    }
    if auto:
        note["auto"] = True
    out = _point(st, rec, chosen, note, out, grace_s)
    if chosen.relation == "related" and rec.kind == "task" and names_bug_related:
        named = [r["id"] for r in shown if r["kind"] == "bug" and "named" in r["flags"]]
        if named:
            out.fields["related_bugs"] = named
            for target in named:
                pair = (target, rec.rid)
                if pair not in out.back_links:
                    out.back_links.append(pair)
    return out


def check_add(
    repo: Path, log, cfg: Config, st, rec: Record, answer: Answer | None = None
) -> Checked:
    """Decide what an add of ``rec`` does. See the module docstring.

    ``st`` is the state the add was decided against. A ``rec.rid`` that already exists is
    not checked here (adding it again keeps the refusal or merge every add already has).
    Never raises for an index that cannot be read: the add goes ahead, and ``unavailable``
    says the check did not run.
    """
    answer = Answer() if answer is None else answer
    bad = _bad_answer(st, rec, answer)
    if bad:
        return Checked(refusal=O.failed(rec.event_kind, bad, id=rec.rid))
    taken = bool(rec.kind) and kind_of(st, rec.rid) == rec.kind
    if answer.check_only:
        return _dry_run(repo, log, cfg, st, rec, taken)
    if taken:
        return Checked()
    found, shown, unavailable = _assess(repo, log, cfg, st, rec)
    out = Checked(shown=shown, unavailable=unavailable)
    score = shown[0]["score"] if shown else None
    chosen, auto, refusal = _choose_answer(answer, found, shown, rec, cfg)
    if refusal is not None:
        out.refusal = refusal
        return out
    return _apply_answer(
        st,
        rec,
        chosen,
        auto,
        shown,
        out,
        score,
        found.action,
        cfg.lease.grace_s,
        names_bug_related=cfg.dedupe.task_names_bug_related,
    )


def _dry_run(repo: Path, log, cfg: Config, st, rec: Record, taken: bool) -> Checked:
    """What an add of ``rec`` would meet, with nothing written: exit 0 with the candidates
    (and whether the add would be refused), exit 2 when none reads like it. Returned in
    ``Checked.refusal``, which every add already hands back unchanged."""
    grace = cfg.lease.grace_s
    base = {"id": rec.rid, "check_only": True, "on_match": cfg.dedupe.on_match}
    if taken:
        # Adding an id that exists keeps its own rule and is never checked (see
        # `check_add`): the dry run says so instead of reporting a refusal that will not come.
        return Checked(
            refusal=O.nothing(
                rec.event_kind,
                f"{rec.rid} is already recorded: re-adding it keeps its own rule and the "
                f"duplicate check is not run",
                **base,
                would_ask=False,
                would_extend="",
                would_link="",
                candidates=[],
                options=[],
            )
        )
    found, shown, unavailable = _assess(repo, log, cfg, st, rec)
    exact = getattr(found, "identical", None)
    merged = found.action == "ask" and exact is not None and exact.kind == rec.kind
    # The same decision the add makes: an exempt-only ask proceeds, a non-ask refusal asks.
    refusal = _choose_answer(Answer(), found, shown, rec, cfg)[2]
    data: dict[str, Any] = {
        **base,
        "would_ask": refusal is not None and not merged,
        # An exact copy is recorded without asking: onto the record when it is open and
        # unclaimed, else as a new record linked to it (`_point`).
        "would_extend": exact.id
        if merged and extendable(st, exact.id, exact.kind, grace_s=grace)
        else "",
        "would_link": exact.id
        if merged and not extendable(st, exact.id, exact.kind, grace_s=grace)
        else "",
        "candidates": shown,
        "options": options(shown) if shown else [],
    }
    if unavailable:
        data["dedupe_unavailable"] = unavailable
        # NOT "nothing reads like it": the check did not run, and a caller gating on the
        # exit code must not read an outage as a clean bill.
        return Checked(
            refusal=O.failed(
                rec.event_kind, f"the duplicate check could not run: {unavailable}", **data
            )
        )
    if not shown:
        if cfg.dedupe.on_match == "off":
            why = "the check is off ([dedupe].on_match = off)"
        elif rec.kind not in cfg.dedupe.kinds:
            why = f"{rec.kind} is not checked ([dedupe].kinds = {', '.join(cfg.dedupe.kinds)})"
        else:
            why = f"nothing scores {cfg.dedupe.show_floor:g} or more against it"
        return Checked(
            refusal=O.nothing(rec.event_kind, f"no existing record reads like this: {why}", **data)
        )
    return Checked(refusal=O.ok(rec.event_kind, **data), shown=shown)


def _point(
    st, rec: Record, chosen: Answer, note: dict[str, Any], out: Checked, grace_s: int = 0
) -> Checked:
    """Apply an answer that points at an existing record."""
    tkind = kind_of(st, chosen.target)
    if chosen.relation == "related":
        out.fields |= {"related": chosen.target, "dedupe": note}
        out.back_links.append((chosen.target, rec.rid))
    elif chosen.relation == MERGE_INTO and tkind == "decision":
        out.refusal = O.refused(
            rec.event_kind,
            f"cannot merge into {chosen.target}: a decision is never edited in place "
            f"(D-no-deletion). Answer extends:{chosen.target} to file this as a new record "
            f"linked to it.",
            id=rec.rid,
            candidates=out.shown,
        )
    elif chosen.relation == MERGE_INTO and not extendable(
        st, chosen.target, tkind, grace_s=grace_s
    ):
        out.refusal = O.refused(
            rec.event_kind,
            f"cannot merge into {chosen.target}: it is not open and unclaimed (claimed, "
            f"running, done or superseded). Answer extends:{chosen.target} to file this as "
            f"a new record linked to it.",
            id=rec.rid,
            candidates=out.shown,
        )
    elif extendable(st, chosen.target, tkind, grace_s=grace_s) and (
        chosen.relation in (MERGE_INTO, "duplicate_of") or tkind not in LINK_ONLY_KINDS
    ):
        out.extension = {
            "target": chosen.target,
            "kind": tkind,
            "relation": "extends" if chosen.relation == MERGE_INTO else chosen.relation,
            "text": rec.text,
            "score": note["score"],
            "auto": bool(note.get("auto")),
            "dedupe": note,
        }
    else:
        out.fields |= {chosen.relation: chosen.target, "dedupe": note}
        it = st.items.get(chosen.target)
        live = _held(it, None, grace_s)
        out.notify = {
            "id": chosen.target,
            "state": record_state(st, chosen.target, tkind, grace_s=grace_s)[1],
            "holder": it.lease.holder if live and it and it.lease else "",
        }
    return out


def after_add(log, cfg: Config, rid: str, chk: Checked) -> None:
    """The follow-up events of an add: ``related`` links the other way too."""
    for subject, target in chk.back_links:
        log.append(
            "link.recorded",
            subject,
            {"relation": "related", "target": target, "by": cfg.agent.id},
        )
