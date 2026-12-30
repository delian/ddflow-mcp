"""Whose conversation a write without a session id belongs to. Nothing is written here.

A command run in another lane's worktree has that lane's identity, so the open sessions of "this
agent" can hold the lane's conversation and not the caller's (B770d2579cb). What tells them apart is
the harness the command runs in: the nearest process above it that a descriptor names.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ...adapters.proc import parent_pid
from ...config import Config
from ...core.digest import content_digest
from ...core.slug import safe_filename
from .. import agentdetect as AD
from .. import harnessreg as HR

#: What the id of a harness's own conversation starts with (`harness_session_id`).
_HARNESS = "h-"
#: The tool of the session a launcher writes for a lane before the lane's harness runs.
LAUNCHER = "launcher"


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


def harness_here(cfg: Config) -> HR.Harness | None:
    """The harness this command runs in: the nearest process above it that one names as its own.
    A harness further up only started that one, and the session id it left in the environment is
    not this conversation's. None when no process says (no /proc, or a person's shell)."""
    depth = cfg.agents.detect_process_depth
    named = {p.lower(): h for h in HR.load() if h.detect for p in h.detect.process_names}
    above = AD.ancestry_names(parent_pid(), depth)
    return next((named[n.lower()] for n in above if n.lower() in named), None)


def _ids(names: Iterable[str], environ: Mapping[str, str]) -> list[str]:
    """The conversations these environment variables name, as session ids."""
    ids = (harness_session_id(environ.get(var, "")) for var in names)
    return [i for i in dict.fromkeys(ids) if i]


def _variables(h: HR.Harness) -> tuple[str, ...]:
    """The variables that name a conversation of ``h``: its descriptor's, and the older names of
    one of those."""
    declared = h.env.session_id if h.env else ()
    older = HR.LEGACY_SESSION_ENV[1:]  # the first is ddflow's own, of no harness
    return tuple(dict.fromkeys((*declared, *(older if set(declared) & set(older) else ()))))


def _foreign_ids(here: HR.Harness, environ: Mapping[str, str]) -> set[str]:
    """The conversations named by the variables of other harnesses than ``here``. A harness further
    up leaves its own in the environment of the lanes it starts, where it is no proof of whose a
    write is, but it is one of whose that conversation is not."""
    names = {v for h in HR.load() if h.id != here.id for v in _variables(h)}
    return {*_ids(names.difference(_variables(here)), environ)}


def _can_be_of(
    here: HR.Harness, events: list, live: list[str], environ: Mapping[str, str]
) -> list[str]:
    """``live`` less the conversations of another harness than ``here``: by the harness recorded at
    their start, or by that harness's own variable. One of unknown origin counts only when ``here``
    has no variable: there is no other way to its own then, and with one it would name it. A
    variable of the shell only (`[env] shell_only`) is not there in the MCP server, or where
    nothing set it: then it names nothing."""
    said = dict.fromkeys(live, "")
    for e in events:
        if e.kind == "session.started" and e.subject in said:
            name = e.data.get("harness") or e.data.get("tool") or ""
            said[e.subject] = name if HR.get(name) else said[e.subject]
    foreign, mine = _foreign_ids(here, environ), _ids(_variables(here), environ)
    names_itself = mine or (_variables(here) and not (here.env and here.env.shell_only))
    origins = {here.id} if names_itself else {here.id, ""}

    def fits(sid: str) -> bool:
        return sid in mine or (sid not in foreign and said[sid] in origins)

    # a session the agent started itself is out only when its start names another harness
    return [s for s in live if (fits(s) if s.startswith(_HARNESS) else said[s] in ("", here.id))]


def of_the_caller(
    cfg: Config, events: list, live: list[str], environ: Mapping[str, str]
) -> tuple[str, str, bool]:
    """(session, how it was found, whether it is one of ``live``) for a write without an id;
    ``live`` are this agent's open sessions, the latest first. ``("", "", False)`` when none is the
    caller's. A session the agent started itself (no `h-` id) is its own wherever it runs: a
    subagent has its parent's process and environment."""
    here = harness_here(cfg)
    if here is not None:
        live = _can_be_of(here, events, live, environ)
    if found := next((i for i in _ids(HR.session_env_vars(), environ) if i in live), ""):
        return found, "harness", True
    own = _ids(_variables(here), environ) if here is not None else []
    if own:  # a caller that names its conversation is not to be found in what a launcher wrote
        launched = {e.subject for e in events if e.data.get("tool") == LAUNCHER}
        live = [s for s in live if s not in launched]
    if own and (not live or live[0].startswith(_HARNESS)):
        return own[0], "harness", False
    return (live[0], "latest", True) if live else ("", "", False)
