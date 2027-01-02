"""Who wrote a reviewer entry, and whether a person has vouched for it (D-reviewer-trust).

Bug B3f9b8a4ac0: an agent appended a `[[reviewer]]` of kind `command` whose command
printed `STATUS: NO FINDINGS`, declared it family google, and `ddflow review` recorded a
cross-family critic pass. The operator's decision (option C):

* every tool write refuses a new or changed executable reviewer unless the caller is
  a person. Command reviewers and server launch commands can both run programs;
* a server launch requires approval of the reviewer entry including its launch settings;
* every tool write that creates or changes a reviewer's identity appends
  `reviewer.configured` (who, and a digest of the entry);
* `gates.record` stamps that digest into the evidence `ddflow review` writes;
* reviewer independence does not count a review from a digest a tool wrote until a
  person runs `ddflow reviewers approve <name>`, which records an approval of that digest
  through the shared primitive (`services.approval`: `approval.granted`, subject
  ``reviewer:<name>``; a log from before it holds `reviewer.approved`, which still counts).

An entry no tool ever wrote has no `reviewer.configured` event, so it is the operator's
and counts exactly as before: nothing configured by hand stops counting when this lands.
Like human gates, this makes tampering VISIBLE; it does not stop a shell edit of
`.ddflow/local/*.toml`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from ..config import Config
from ..core.digest import content_digest
from ..core.events import canonical
from ..core.model import fold
from ..infra import tomlcfg as TC
from ..infra.log import EventLog

# The person-only checks are the approval primitive's (B-uni-approval) and the agent marker
# rule is services.identity's; re-exported so `reviewer_trust.agent_marker` and friends
# keep working.
from . import approval as AP
from . import identity as ID
from .approval import os_user as _user
from .approvals import consume as CN
from .approvals.canon import Canon
from .identity import HARNESS_MARKERS, agent_marker  # noqa: F401

#: The fields that decide WHO is reviewing and what it is called. A change to any of
#: them is a different reviewer; a change to a tuning knob (max_tokens, hedge, gates)
#: is not, so an operator's entry does not need re-approval when an agent tunes it.
IDENTITY = ("name", "kind", "base_url", "model", "family", "command")


class ReviewerRefused(ValueError):
    """A tool tried to configure or approve a reviewer without authorization."""

    exit_code = 3  # REFUSED, not bad arguments (`core.outcome.exit_for`, B5f3a650c40)


class ReviewerIdentity(NamedTuple):
    digest: str
    legacy_digest: str
    kind: str
    executable: bool


def _launch_command(rev: Any) -> str:
    return (getattr(rev, "launch", None) or {}).get("command", "")


def _executable(rev: Any) -> bool:
    return rev.kind == "command" or bool(_launch_command(rev))


def _digests(rev: Any) -> tuple[str, str]:
    body: dict[str, Any] = {k: str(getattr(rev, k, "") or "") for k in IDENTITY}
    legacy = content_digest(canonical(body), length=16)
    if not (launch := getattr(rev, "launch", None)):
        return legacy, ""
    body["launch"] = launch
    return content_digest(canonical(body), length=16), legacy


def digest(rev: Any) -> str:
    """A stable fingerprint of a reviewer's identity and launch settings."""
    return _digests(rev)[0]


def who_recorded(evidence: Mapping[str, Any], reviewers: Iterable[Any]) -> Any | None:
    """The one of ``reviewers`` that made the recorded review, or None. By its name, or by the
    fingerprint kept beside it: the log hides the name of a reviewer at a private address."""
    name, mark = evidence.get("reviewer"), evidence.get("reviewer_digest")
    known = list(reviewers)
    named = (r for r in known if r.name == name)
    return next(named, None) or next((r for r in known if mark and digest(r) == mark), None)


def snapshot(repo: Path, *, committed: Path | None = None) -> dict[str, ReviewerIdentity] | None:
    """The current reviewer identities by name, or None if they cannot be loaded.

    ``committed``: the checkout whose committed layer is read instead of ``repo``'s (a linked
    worktree being written), under ``repo``'s machine-local layer."""

    from .review import load_reviewers  # deferred: review -> gates -> reviewer_trust

    try:
        return {
            r.name: ReviewerIdentity(*_digests(r), r.kind, _executable(r))
            for r in load_reviewers(Path(repo), committed=committed)
        }
    except Exception:
        return None


def digest_of(repo: Path, name: str) -> str:
    """The current digest of reviewer ``name``, or ``""``."""
    identity = (snapshot(repo) or {}).get(name)
    return identity.digest if identity else ""


def requires_launch_approval(repo: Path | None, rev: Any, *, starting: bool) -> bool:
    """Require exact approval to start a server or use an entry with legacy write provenance.

    The old digest identifies previously recorded tool writes. It cannot approve the
    launch settings it omitted, and an entry with that provenance must not start
    contributing independent reviews merely because the digest format changed.
    """
    if repo is None:
        return starting
    try:
        log = EventLog(repo, log_cfg=Config.load(repo).log)
        state = fold(log.read_all(), strict=False)
        current, legacy = _digests(rev)
        if state.reviewer_approvals.get(current, {}).get("name") == rev.name:
            return False
        return starting or legacy in state.reviewer_writes
    except (OSError, ValueError):
        # Unreadable approval evidence cannot authorize a launch-capable entry.
        return True


def _files(repo: Path) -> tuple[Path, ...]:
    return TC.config_paths(Path(repo), "reviewers.toml")


def _log(repo: Path, agent: str):

    return ID.open_log(repo, Config.load(repo), agent)[0]


def refusal(
    repo: Path, path: Path, text: str, *, person: bool = False, committed: Path | None = None
) -> str:
    """Why `write` would refuse to put ``text`` in ``path``, or "". Writes nothing.

    `write`'s own judgement (``dry_run``), so the two cannot differ: what a dry run asks, so
    that a write reviewer trust will refuse is refused before an approval is requested or
    spent for it (B542ea15064)."""
    try:
        write(repo, path, text, person=person, committed=committed, dry_run=True)
    except ReviewerRefused as exc:
        return str(exc)
    return ""


def write(
    repo: Path,
    path: Path,
    text: str,
    *,
    person: bool = False,
    agent: str = "",
    committed: Path | None = None,
    dry_run: bool = False,
) -> None:
    """Write one config file as a tool, requiring a person for executable reviewers.

    Judged on the EFFECTIVE reviewers before and after, not on the text written: a
    block can change an entry defined in another layer, and the overlay merges by name.
    A refused write is undone -- ``path`` is put back as it was (only ``path``: the
    caller holds its lock and no other file was touched). The write itself is atomic,
    so it either lands whole or not at all; nothing can persist half-way and skip the
    check (critic).

    Fails CLOSED when the reviewers cannot be read before or after: a guard that saw
    "no reviewers" whenever the files did not load would wave through exactly the write
    it exists to stop (roborev).

    ``committed`` is the checkout ``path`` is committed in when that is a linked worktree of
    ``repo``: the reviewers are then judged as THAT tree's committed files give them (under
    ``repo``'s machine-local layer), so a command reviewer written into a worktree's config is
    seen exactly as one written into the primary's (B542ea15064). The record still goes to
    ``repo``'s shared log.

    ``dry_run`` judges without writing or recording: the reviewers after are read with
    ``path`` pending as ``text`` (`tomlcfg.pending_text`), and a refusal is raised as ever.
    """
    repo, path = Path(repo), Path(path)
    before = snapshot(repo, committed=committed)
    if before is None:
        raise ReviewerRefused(_unreadable("before"))
    saved = path.read_bytes() if path.exists() and not dry_run else None
    if dry_run:
        with TC.pending_text(path, text):
            after = snapshot(repo, committed=committed)
    else:
        TC.atomic_write(path, text)
        after = snapshot(repo, committed=committed)
    changed = {} if after is None else {n: v for n, v in after.items() if before.get(n) != v}
    commands = sorted(n for n, identity in changed.items() if identity.executable)

    def undo() -> None:
        if dry_run:
            return
        if saved is None:
            path.unlink(missing_ok=True)
        else:
            TC.atomic_write(path, saved.decode("utf-8"))

    if after is None or (commands and not person):
        undo()
        if after is None:
            raise ReviewerRefused(_unreadable("after"))
        raise ReviewerRefused(
            f"refusing to write command-capable reviewer(s) {', '.join(commands)}: "
            f"only a person configures a reviewer command or launch command "
            f"(decision D-reviewer-trust-r2). Use "
            f".ddflow/local/reviewers.toml or `ddflow reviewers add` from your own "
            f"terminal. Nothing was written."
        )
    if not changed or dry_run:
        return
    # The record is part of the write: a tool-written reviewer with no
    # `reviewer.configured` would count as the operator's. If it cannot be recorded --
    # the event lock busy past its timeout, a config that fails to load -- the write is
    # undone (rubber duck, critic). An event already appended for a digest no longer in
    # effect is harmless: it can only withhold trust, never grant it.
    try:
        log = _log(repo, agent)
        for name, identity in sorted(changed.items()):
            log.append(
                "reviewer.configured",
                name,
                {
                    "digest": identity.digest,
                    "kind": identity.kind,
                    "person": bool(person),
                    "user": _user(),
                },
            )
    except Exception as exc:
        undo()
        raise ReviewerRefused(
            f"could not record who wrote reviewer(s) {', '.join(sorted(changed))} "
            f"({exc}), so the write was undone: an unrecorded tool-written reviewer would "
            f"count as the operator's (decision D-reviewer-trust). Try again."
        ) from exc


def _unreadable(when: str) -> str:
    return (
        f"refusing to write config: the [[reviewer]] entries do not load {when} this "
        f"write, so whether it adds or changes a reviewer cannot be checked "
        f"(decision D-reviewer-trust). Fix the reviewer files by hand "
        f"(`ddflow reviewers list` names the problem). Nothing was written."
    )


def pending(repo: Path, st: Any) -> list[dict[str, Any]]:
    """Reviewers whose CURRENT entry a tool wrote and no person has approved."""
    out = []
    for name, identity in sorted((snapshot(repo) or {}).items()):
        dig = identity.digest
        w = st.reviewer_writes.get(dig) or st.reviewer_writes.get(identity.legacy_digest)
        if w and dig not in st.reviewer_approvals:
            out.append({"name": name, "digest": dig, "kind": identity.kind, **w})
    return out


def _agent_route(
    repo: Path, rev, name: str, dig: str, why: str, approval: str, note: str, agent: str
) -> dict:
    """For an agent: the stamp of the operator's approval of exactly this reviewer entry, or a
    `ReviewerRefused` that names the route. An entry that runs a program is T3
    (it executes code and prints any verdict): approvable over chat only by a TYPED answer when
    the operator opted in on the host (D-RA-T3-chat), never otherwise."""
    log = _log(Path(repo), agent)  # the agent that runs this, not the clone-derived id
    verb = "reviewers.approve_command" if _executable(rev) else "reviewers.approve"
    canon = Canon(verb=verb, agent=log.agent_id, item=name, state=dig)
    decision = CN.operator_gate(
        log, Config.load(Path(repo)), canon, approval_id=approval, reason=note
    )
    if not decision.ok:
        raise ReviewerRefused(AP.refusal(why) + " " + decision.message)
    return decision.stamp


def approve(
    repo: Path, name: str, *, requested_agent: str = "", note: str = "", approval: str = ""
) -> str:
    """A PERSON vouches for reviewer ``name`` as it is configured now. Returns the line.

    Refused under any agent identity, as `ddflow approve` is a person's act: an agent
    that could approve the reviewer it wrote would make the whole record decorative.
    """

    why = agent_marker(requested_agent)  # before anything is read: not an agent's to see
    from .review import load_reviewers  # deferred: review -> gates -> reviewer_trust

    revs = {r.name: r for r in load_reviewers(Path(repo))}
    rev = revs.get(name)
    if rev is None:
        if why:  # an agent is not told which reviewers exist
            raise ReviewerRefused(AP.refusal(why))
        known = ", ".join(sorted(revs)) or "none configured"
        raise ReviewerRefused(f"no reviewer named {name!r} ({known})")
    dig = digest(rev)
    proxy = (
        _agent_route(repo, rev, name, dig, why, approval, note, requested_agent) if why else None
    )
    try:
        granted = AP.grant(
            _log(Path(repo), ""),
            "reviewer:" + name,
            dig,
            note=note,
            requested_agent=requested_agent,
            extra={k: str(getattr(rev, k, "") or "") for k in IDENTITY},
            proxy=proxy,
        )
    except AP.ApprovalRefused as exc:
        raise ReviewerRefused(str(exc)) from exc
    who = granted.actor.user
    where = rev.command if rev.kind == "command" else rev.base_url
    if rev.kind != "command" and (starts := _launch_command(rev)):
        where += f", launch command {starts!r}"
    return (
        f"reviewer {name!r} approved by {who}: kind {rev.kind}, {where}, model "
        f"{rev.model or '-'}, family {rev.resolved_family() or 'unknown'} (digest {dig})"
        + (f" -- {note}" if note else "")
    )
