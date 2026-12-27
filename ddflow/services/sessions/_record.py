"""Recording a session: the prompt, the note and the session lifecycle.

Holds redaction on the way into the committed log (`redact`), session ids, the
double-fire window that keeps a hook's capture and an agent's own record of one prompt
from landing twice, resolving which session a write belongs to, adopting orphans, and
`prompt` / `capture_prompt` / `note` / `start` / `end`. Redaction is applied on the way
in, not on the way out: the log is committed, so a secret written once is leaked for good.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable

from ...adapters import fs as FS
from ...adapters.proc import parent_pid
from ...config import Config
from ...core import clock
from ...core import ids as IDS
from ...core.digest import content_digest
from ...core.redact.private import strip_private
from ...core.redact_errors import PatternError, fail_closed_text
from ...core.slug import safe_filename
from ...infra.log import EventLog
from .. import agentdetect as AD
from .. import harnessreg as HR
from ..jobs import proc_start
from ..logview import view_events
from ..redact_report import redactor


def redact(text: str, cfg: Config) -> tuple[str, int]:
    """Redact for the committed log (the `log` profile). Returns (clean_text, n_redactions).

    **An invalid pattern raises rather than being skipped.** This is a security control
    writing to a COMMITTED log, and its failure mode is silence: see `core.redact`.
    """
    try:
        red = redactor("log", cfg).text(strip_private(text)[0])
    except PatternError:
        raise
    except Exception:  # fail closed: the placeholder is written, never the raw text
        return fail_closed_text()
    return red.text, red.total


def new_session_id(cfg: Config | None = None, events: Iterable = ()) -> str:
    """A new session's id, from `[ids].session` (`s<UTC time>-<pid>` by default) through
    the id service, checked against the sessions ``events`` already started."""
    used = {e.subject: "session" for e in events if e.kind == "session.started"}
    return IDS.make(cfg if cfg is not None else Config(), "session", used=used).id


def _cfg_of(log: EventLog) -> Config:
    """The project's config, for an id minted where only the log is at hand; the shipped
    defaults when it cannot be read (a session id must never fail to mint)."""
    try:
        return Config.load(log.root)
    except Exception:
        return Config()


def _cwd() -> str:
    """The caller's working directory, or blank when that directory no longer exists."""
    try:
        return str(FS.DEFAULT.cwd())
    except OSError:
        return ""


def start(
    log: EventLog,
    cfg: Config,
    *,
    model: str = "",
    agent_tool: str = "",
    session_id: str = "",
    mailbox: dict | None = None,
) -> str:
    sid = session_id or new_session_id(cfg, log.read_all())
    data = {"model": model, "tool": agent_tool, "cwd": _cwd()}
    if mailbox:
        data["mailbox"] = mailbox
    log.append("session.started", sid, data)
    return sid


#: How long an automatically captured prompt and an agent's own record of the same words
#: count as one prompt. The hook fires before the agent's turn, so the agent's call is the
#: second writer; the window only has to span one turn.
DEDUPE_WINDOW_S = 120
#: A hook firing twice for one prompt lands within moments; a longer window would eat an
#: operator who really types "continue" twice.
DOUBLE_FIRE_S = 3
#: The most of a hook's own startup the double-fire window forgives. A process older than
#: this is no freshly fired hook (an in-process API caller), and its start says nothing
#: about when the harness fired.
HOOK_START_MAX_S = 30


def _age_s(ts: str, now: float | None = None) -> float:
    """Seconds from `ts` to `now` (default: the current time); infinite when `ts` is not a
    timestamp. Any ISO 8601 shape, so `...:00Z` without microseconds is as young as
    `...:00.000000Z` (Bbf85f6576f)."""
    # Not `progress.epoch`: its 0.0 failure value is also the epoch instant, and it reads
    # a time with no zone as host-local. Here a zone-less time is UTC, as the log writes it.
    return clock.age_s(ts, now, naive="utc")


def process_started_at() -> float:
    """When this process started, as wall-clock time; the current time where the
    platform cannot say.

    A hook is fired when its process starts. Everything after that -- the interpreter,
    the imports, the config, the log read -- is this process's own delay, which a loaded
    machine stretches past any short window (B72b9ab33fc). Linux keeps the start in
    /proc on the boot clock; its distance from the boot clock now is the process's age.
    """
    try:
        ticks = int(proc_start(os.getpid()))  # "" where there is no /proc
        age = time.clock_gettime(time.CLOCK_BOOTTIME) - ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, AttributeError):
        return time.time()
    return time.time() - max(0.0, age)


def _recorded_recently(
    log: EventLog,
    clean: str,
    *,
    window: float = DEDUPE_WINDOW_S,
    subject: str = "",
    auto_only: bool = False,
    now: float | None = None,
) -> bool:
    """True when `clean` was already recorded as a prompt inside the window around `now`
    (default: the current time).

    `subject` restricts the match to one session (a hook that fired twice for one
    conversation). `auto_only` restricts it to hook-captured prompts, for an AGENT's own
    record of words the hook already took. The window is an absolute distance in EITHER
    direction: a slow earlier hook can write its record after a later hook fired, so the
    later hook's ``now`` is the earlier hook's "future", and an age-only check would count
    that record as recent and drop a genuinely-second prompt (B7b632b294c). Known limit: an
    agent in a harness WITHOUT a hook that types words identical to another session's
    capture within the window is treated as the copy; the capture holds the same words, so
    no text is lost.
    """
    for ev in view_events(log):
        if ev.kind != "session.prompt" or ev.data.get("text") != clean:
            continue
        if abs(_age_s(ev.ts, now)) > window:
            continue
        if subject and ev.subject != subject:
            continue
        if auto_only and not ev.data.get("auto"):
            continue
        return True
    return False


def is_started(events: Iterable, session_id: str) -> bool:
    """Whether a session by this id was ever started (open or ended)."""
    return any(e.kind == "session.started" and e.subject == session_id for e in events)


def _is_ended(events: Iterable, sid: str) -> bool:
    """Whether `sid` is closed now: a `resumed` start reopens an ended session."""
    ended = False
    for ev in events:
        if ev.subject != sid:
            continue
        if ev.kind == "session.ended":
            ended = True
        elif ev.kind == "session.started" and ev.data.get("resumed"):
            ended = False
    return ended


def open_sessions(events: list, agent: str) -> list[str]:
    """Ids of this agent's sessions that have not ended, the most recently active first.

    Activity is the last event of any kind on the session, ordered by the Lamport clock
    (the wall clock breaks a tie), so a session someone is still writing to outranks one opened later and
    then abandoned. An ended session is never listed.
    """
    started: dict[str, bool] = {}
    ended: set[str] = set()
    last: dict[str, tuple[int, str]] = {}
    for ev in events:
        if not ev.kind.startswith("session.") or not ev.subject:
            continue
        if ev.kind == "session.started" and ev.agent == agent:
            started[ev.subject] = True
            if ev.data.get("resumed"):
                ended.discard(ev.subject)
        elif ev.kind == "session.started" and ev.data.get("resumed"):
            ended.discard(ev.subject)
        elif ev.kind == "session.ended":
            ended.add(ev.subject)
        last[ev.subject] = max(last.get(ev.subject, (0, "")), (ev.lamport, ev.ts))
    live = [sid for sid in started if sid not in ended]
    return sorted(live, key=lambda sid: last.get(sid, (0, "")), reverse=True)


def _harness_here(log: EventLog) -> HR.Harness | None:
    """The harness this command runs in: the nearest process above it that one names as its own.
    A harness further up only started that one, and the session id it left in the environment is
    not this conversation's. None when no process says (no /proc, or a person's shell)."""
    depth = _cfg_of(log).agents.detect_process_depth
    named = {p.lower(): h for h in HR.load() if h.detect for p in h.detect.process_names}
    above = AD.ancestry_names(parent_pid(), depth)
    return next((named[n.lower()] for n in above if n.lower() in named), None)


def _ids(names: Iterable[str]) -> list[str]:
    """The conversations these environment variables name, as session ids."""
    ids = (harness_session_id(os.environ.get(var, "")) for var in names)
    return [i for i in dict.fromkeys(ids) if i]


def _not_of_others(events: list, live: list[str], here: HR.Harness) -> list[str]:
    """``live`` less the conversations known to be of another harness than ``here``: by the harness
    recorded at their start, or by that harness's own variable. A harness further up leaves it in
    the environment of the lanes it starts, where it is no proof of whose a write is, but it is one
    of whose that conversation is not."""
    others = [h for h in HR.load() if h.id != here.id]
    names = {v for h in others if h.env for v in h.env.session_id}
    if names.intersection(HR.LEGACY_SESSION_ENV):  # the older names of the same variable
        names.update(HR.LEGACY_SESSION_ENV[1:])
    theirs = {*_ids(names.difference(here.env.session_id if here.env else ()))}
    ids = {h.id for h in others}
    for e in events:
        if e.kind == "session.started" and e.data.get("tool") in ids:
            theirs.add(e.subject)
    return [s for s in live if not s.startswith(_HARNESS) or s not in theirs]


def _of_the_caller(
    log: EventLog, events: list, live: list[str], *, model: str, tool: str, opens: bool
) -> tuple[str, str]:
    """The session of ``live``, this agent's open ones, that a write without an id belongs to, or
    ``("", "")``. A command run in another lane's worktree has that lane's identity, so ``live``
    can hold the lane's conversation and not the caller's (B770d2579cb): then the caller's own is
    taken, and one known to be of another harness never is. A session the agent started itself (no
    `h-` id) is its own wherever it runs: a subagent has its parent's process and environment."""
    here = _harness_here(log)
    if here is not None:
        live = _not_of_others(events, live, here)
    if found := next((i for i in _ids(HR.session_env_vars()) if i in live), ""):
        return found, "harness"
    own = _ids(here.env.session_id) if here is not None and here.env else []
    if own and here and (not live or live[0].startswith(_HARNESS)):
        if opens:
            _open(log, events, own[0], model=model, tool=tool or here.id)
        return own[0], "harness"
    return (live[0], "latest") if live else ("", "")


def _open(log: EventLog, events: list, sid: str, *, model: str, tool: str) -> None:
    """Start session ``sid`` unless it is open; an ended one is resumed."""
    data = {"model": model, "tool": tool, "cwd": _cwd()}
    if not is_started(events, sid):
        log.append("session.started", sid, data)
    elif _is_ended(events, sid):
        log.append("session.started", sid, {**data, "resumed": True})


#: What the id of a harness's own conversation starts with (`harness_session_id`).
_HARNESS = "h-"


def resolve(
    log: EventLog, session_id: str = "", *, model: str = "", tool: str = "", opens: bool = True
) -> tuple[str, str]:
    """The session a prompt or note belongs to, and how it was found.

    explicit (the caller's id) / harness (the session the prompt hook keys on, named by
    the environment) / latest (this agent's most recently active open session, never the
    conversation of another harness than the caller's) / implicit (nothing open: a new session,
    marked implicit in its start event). Never empty. ``opens`` False leaves a harness session
    that is not open to the caller, who opens it once it has something to write.
    """
    if session_id.strip():
        return session_id.strip(), "explicit"
    events = view_events(log)  # inside `log_view`: only what was appended (`adopt` holds the lock)
    live = open_sessions(events, log.agent_id)
    literal = os.environ.get("DDFLOW_SESSION_ID", "").strip()
    if literal and literal in live:
        return literal, "harness"
    found = _of_the_caller(log, events, live, model=model, tool=tool, opens=opens)
    if found[0]:
        return found
    sid = new_session_id(_cfg_of(log), events)
    log.append(
        "session.started",
        sid,
        {
            "model": model,
            "tool": tool or HR.detect(os.environ),
            "cwd": _cwd(),
            "implicit": True,
        },
    )
    return sid, "implicit"


def orphans(events: list) -> list:
    """Prompts and notes recorded with no session id."""
    return [
        e for e in events if e.kind in ("session.prompt", "session.note") and not e.subject.strip()
    ]


def unadopted_orphans(events: list) -> list:
    """The orphans no copy carrying `adopted_from` has adopted yet, in log order."""
    done = {e.data.get("adopted_from") for e in events if e.data.get("adopted_from")}
    return [o for o in orphans(events) if o.id not in done]


def plan_adoptions(events: list, cfg: Config | None = None) -> list[tuple[str, str, dict]]:
    """The events that adopt every unadopted orphan, as `(kind, subject, data)`, in the
    order they must be appended -- pure, so `services.repairs` can show them before writing.

    Nearest is the session whose start is the latest one not after the orphan, else the
    earliest; with no session at all, one implicit session is opened first. Starts and
    orphans are ordered as instants (`clock.epoch`), never as text: '...:00Z' would
    otherwise sort after '...:00.500000Z' because 'Z' follows '.' (Bff458ced2c).
    """
    starts = sorted(
        (clock.epoch(e.ts), e.subject) for e in events if e.kind == "session.started" and e.subject
    )
    out: list[tuple[str, str, dict]] = []
    for o in unadopted_orphans(events):
        o_ts = clock.epoch(o.ts)
        if starts:
            before = [sid for ts, sid in starts if ts <= o_ts]
            sid = before[-1] if before else starts[0][1]
        else:
            sid = new_session_id(cfg, events)
            out.append(("session.started", sid, {"model": "", "tool": "", "implicit": True}))
            starts = [(o_ts, sid)]
        out.append((o.kind, sid, {**o.data, "adopted_from": o.id, "orphan_at": o.ts}))
    return out


def adopt_orphans(log: EventLog) -> int:
    """Attach each orphan to the nearest session by time; returns how many were attached.

    The log is append-only, so the orphan stays and a copy carrying `adopted_from` is
    written under the session. A copy already written is not written again
    (`plan_adoptions` says where each goes).
    """
    planned = plan_adoptions(log.read_all(), _cfg_of(log))
    for kind, subject, data in planned:
        log.append(kind, subject, data)
    return sum(1 for _k, _s, d in planned if "adopted_from" in d)


def prompt(
    log: EventLog,
    cfg: Config,
    session_id: str,
    text: str,
    *,
    item: str = "",
    relayed_by: str = "",
) -> int:
    """Record one operator prompt verbatim (after redaction). Returns redaction count.

    Not written again when the prompt hook already captured the same words a moment ago.

    ``relayed_by`` names the coordinator that relayed the person's words to a subagent:
    an operator answer that reaches an agent through a coordinator must be told apart in
    the log from the operator's own words (bug B-session-prompt-no-relay-attribution).
    """
    if not cfg.session.log_prompts:
        return 0
    clean, n = redact(text, cfg)
    if _recorded_recently(log, clean, auto_only=True):
        return n
    log.append(
        "session.prompt",
        session_id,
        {"text": clean, "item": item, "relayed_by": relayed_by, "redactions": n},
    )
    return n


def harness_session_id(raw: str) -> str:
    """The ddflow session id for a harness's own session id (one session per conversation)."""
    raw = str(raw)
    if not raw:
        return ""
    safe = safe_filename(raw, repl="", max=48)
    if safe == raw:
        return f"h-{raw}"
    # Sanitising or truncating changed the raw (or emptied it). Digest the FULL raw: the
    # 64-hex suffix makes the id longer than any clean id (`safe == raw` caps at 48), so a
    # sanitised id can never collide with the clean id that spells its digest back, and an
    # id like '///' that sanitises to nothing still gets a non-empty id. (`surrogatepass`
    # keeps a lone-surrogate harness id, e.g. from a surrogateescape-decoded env var, from
    # raising here.)
    return (
        f"h-{safe}-{content_digest(raw, errors='surrogatepass')}"
        if safe
        else f"h-{content_digest(raw, errors='surrogatepass')}"
    )


def capture_prompt(
    log: EventLog,
    cfg: Config,
    harness_id: str,
    text: str,
    *,
    model: str = "",
    tool: str = "",
    fired_at: float | None = None,
) -> str:
    """Record a prompt a harness hook delivered. Returns what happened, never raises on
    an absent id or empty text.

    `fired_at` is when the harness fired the hook (default: now): a second firing is a
    copy when it was FIRED within `DOUBLE_FIRE_S` of the first's record, however long
    (up to `HOOK_START_MAX_S`) it then took to get here.

    The text is redacted BEFORE any event is built, so a secret never reaches the log; a
    session is opened once per harness session id and reused after that.
    """
    if not cfg.session.log_prompts:
        return "off"
    if not (text or "").strip():
        return "empty"
    clean, n = redact(text, cfg)
    if not clean.strip():  # nothing but a <private> span: no record, no session
        return "empty"
    sid = harness_session_id(harness_id) or resolve(log, model=model, tool=tool, opens=False)[0]
    events = log.read_all()
    now = time.time()
    fired = now if fired_at is None else min(now, max(fired_at, now - HOOK_START_MAX_S))
    if _recorded_recently(log, clean, window=DOUBLE_FIRE_S, subject=sid, now=fired):
        return "duplicate"
    # Only a prompt that is accepted opens or reopens its session: a duplicate firing must not.
    _open(log, events, sid, model=model, tool=tool)
    log.append("session.prompt", sid, {"text": clean, "item": "", "redactions": n, "auto": True})
    return "recorded"


def note(
    log: EventLog, cfg: Config, session_id: str, text: str, *, item: str = "", source: str = ""
) -> None:
    clean, _ = redact(text, cfg)
    data = {"text": clean, "item": item}
    if source:  # a note a reader folds as a record (the continuation decline), not only prose
        data["source"] = source
    log.append("session.note", session_id, data)


def end(log: EventLog, session_id: str, *, summary: str = "") -> None:
    clean, _ = redact(summary, _cfg_of(log))
    log.append("session.ended", session_id, {"summary": clean})
