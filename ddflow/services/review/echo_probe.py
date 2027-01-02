"""Does a reviewer read the whole text it is sent? (REV-probe-lost-text)

A server once dropped pieces out of prompts for a month, and its clean reviews said nothing of it
(Bbed84d670b). The probe sends a made-up text as long as one review piece, with marked lines at its
start, in the middle and at its end, and compares the copies that come back. No project text is in
it. What was learned there shapes it: the loss showed in requests that began like an earlier one,
and only in some of them, so the first requests of a probe share their beginning and the last one
has its own; a tag stands at the END of its line, so a line that lost its first word is still found.

A lost or changed line makes the reviewer unavailable until a probe comes back whole. A model that
copies nothing leaves the question open: that is said, and is no pass. The wording is no prompt
template of the project: `judge` depends on it.

Nothing probes by itself: `ddflow reviewers test` asks. ``read_probe_tries`` in a reviewer's entry is
how many requests, each as long as one review piece, one probe sends, one after another.

Ports and adapters: no new port. The requests go through the reviewer's own transport (`runner_race`),
the time and the chance through `adapters.clock` and `adapters.entropy`, the kept result through
`infra.fsio`. A service of the review package; `runner` asks it, the command line prints what it says.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.entropy import DEFAULT as ENTROPY
from ...core import clock
from ...core.digest import content_digest
from ...core.slug import safe_filename
from ...infra.fsio import atomic_write
from .engine import _chunk_budget
from .model import Reviewer

READ, LOST, UNKNOWN = "read", "lost", "unknown"
PLACES = ("start", "middle", "end")
#: Marked lines at each of the three places.
_PER_PLACE = 2
#: Characters of one line that a report quotes.
_QUOTED = 120

_SYSTEM = "You copy lines of a text exactly. You answer with the copied lines and nothing else."
_ASK = (
    "Some lines of the text below end in a tag like <<start-0a1b2c>>. Copy each of these lines in "
    "full, tag included, one to a line, in their order, without changing a character. The text "
    "means nothing; there is nothing to review.\n\n"
)
_SYLLABLES = "ba ke di fo gu la me ni po ru sa te vi zo mu ra".split()


@dataclasses.dataclass(frozen=True)
class Probe:
    """What one probe showed: ``answered`` is False when a request brought no reply at all."""

    state: str
    detail: str
    requests: int
    answered: bool = True

    @property
    def lost(self) -> bool:
        return self.state == LOST

    @property
    def unclear(self) -> bool:
        return self.state == UNKNOWN

    def line(self) -> str:
        said = {
            READ: "every marked line came back",
            LOST: f"text was lost: {self.detail}",
            UNKNOWN: f"could not tell: {self.detail}",
        }[self.state]
        return f"reading probe, {self.requests} request(s): {said}"


def _words(seed: str, n: int) -> list[str]:
    """``n`` made-up words, the same ones for the same ``seed``."""
    digits = "".join(content_digest(f"{seed}:{i}", "sha256") for i in range(n // 16 + 1))
    return [
        "".join(_SYLLABLES[int(d, 16)] for d in digits[i * 4 : i * 4 + 3]) + digits[i * 4 + 3]
        for i in range(n)
    ]


def _block(seed: str) -> list[str]:
    """A few lines that look like code: indentation and blank lines are where text was lost."""
    a, b, c, d, e = _words(seed, 5)
    return [
        f"def {a}_{b}({c}, {d}={len(a)}):",
        f'    """{e} {a} of {b}."""',
        f"    {e} = [{c} * {len(d)} for {c} in {d}.{b}]",
        "",
        f"    return {e} or {d}[{a!r}]",
        "",
        "",
    ]


def _marked(seed: str, place: str) -> list[tuple[str, str]]:
    """(tag, line) of the marked lines of one place."""
    out = []
    for i in range(_PER_PLACE):
        a, b, c, d, _e = _words(f"{seed}:{place}:{i}", 5)
        tag = f"<<{place}-{content_digest(f'{seed}:{place}:{i}:tag', 'sha256')[:6]}>>"
        code = (
            f"def {a}({b}, {c}={d!r}):" if i % 2 == 0 else f"    {a}.{b} == {c}[{d!r}] or not {b}"
        )
        out.append((tag, f"{code}  # {tag}"))
    return out


def text(seed: str, chars: int) -> tuple[str, list[tuple[str, str]]]:
    """(a made-up text of about ``chars`` characters, its marked lines as (tag, line))."""
    marks = {place: _marked(seed, place) for place in PLACES}
    room = chars - sum(len(line) + 1 for rows in marks.values() for _t, line in rows)
    halves: list[list[str]] = []
    for half in range(2):
        body: list[str] = []
        while not body or sum(len(x) + 1 for x in body) < room // 2:
            body += _block(f"{seed}:{half}:{len(body)}")
        halves.append(body)
    lines = {place: [line for _t, line in rows] for place, rows in marks.items()}
    whole = [*lines["start"], *halves[0], *lines["middle"], *halves[1], *lines["end"]]
    return "\n".join(whole), [row for place in PLACES for row in marks[place]]


def _tidy(line: str) -> str:
    return " ".join(line.split())


def _copied(line: str, reply_line: str) -> bool:
    """Whether ``reply_line`` is a copy of ``line`` at all, good or bad, and not only a mention of its
    tag: it has at least half of its words."""
    words, there = line.split(), set(reply_line.split())
    return 2 * sum(w in there for w in words) >= len(words)


def _best(mark: tuple[str, str], tags: list[str], lines: list[str]) -> tuple[str, bool]:
    """(the copy of a marked line that came back, "" for none; whether it is whole). Lines that ran
    together are no whole copy: a good one holds no other tag."""
    tag, line = mark[0], _tidy(mark[1])
    copies = [x for x in lines if tag in x and _copied(line, x)]
    for x in copies:
        if line in x and not any(other in x for other in tags if other != tag):
            return x, True
    return (copies[0] if copies else ""), False


def judge(marks: list[tuple[str, str]], reply: str) -> tuple[str, str]:
    """(state, what differs) of one reply. Text around a copied line is no difference."""
    lines, tags = [_tidy(x) for x in reply.splitlines()], [tag for tag, _line in marks]
    got = [(mark, *_best(mark, tags, lines)) for mark in marks]
    named = [next((x for x in lines if tag in x), "") for tag in tags]
    if not any(copy for _mark, copy, _whole in got) and 2 * sum(map(bool, named)) < len(tags):
        return UNKNOWN, "the reply holds none of the marked lines"
    wrong = []
    for ((tag, line), best, whole), mention in zip(got, named, strict=True):
        copy = best or mention
        place, sent = tag[2:].partition("-")[0], _tidy(line)[:_QUOTED]
        if not copy:
            wrong.append(f"a line at the {place} did not come back: {sent!r}")
        elif not whole:
            wrong.append(
                f"a line at the {place} was sent as {sent!r} and came back as {copy[:_QUOTED]!r}"
            )
    return (LOST, "; ".join(wrong)) if wrong else (READ, "")


def run(rev: Reviewer, **race_kw: Any) -> Probe:
    """Ask ``rev`` `read_probe_tries` times, one request at a time; the first loss ends it. All but
    the last request begin alike and end differently, so that no cached reply can answer them."""
    one = dataclasses.replace(rev, hedge=1, max_concurrency=1)
    tries = max(1, rev.read_probe_tries)
    chars, shared = _chunk_budget(rev), ENTROPY.token_hex()
    for n in range(1, tries + 1):
        seed = ENTROPY.token_hex() if n == tries and n > 1 else shared
        body, marks = text(seed, chars)
        user = f"{_ASK}{body}\n\n(request {n}, {ENTROPY.token_hex()})\n"
        race = sys.modules[__package__]._race
        [(reply, error)] = race(one, _SYSTEM, [user], CLOCK.wall(), **race_kw)
        if error or not reply:
            return Probe(UNKNOWN, error or "the reply was empty", n, answered=False)
        state, detail = judge(marks, reply)
        if state != READ:
            return Probe(state, detail, n)
    return Probe(READ, "", tries)


def _identity(rev: Reviewer) -> str:
    """Whom a result speaks of: another model or server under the same name is another reader."""
    return content_digest("\0".join((rev.kind, rev.base_url, rev.model, rev.command)), length=16)


def _path(repo: Path, rev: Reviewer) -> Path:
    # one file for each reader: two lanes that probe two of them never write the same file, and a
    # good result of one takes nothing back of the other
    name = f"{safe_filename(rev.name)}-{_identity(rev)}.json"
    return repo / ".ddflow" / "local" / "reviewer-reading" / name


def last(repo: Path | None, rev: Reviewer) -> dict[str, Any]:
    """The kept result of this very reviewer, {} when there is none; `UNKNOWN` when it cannot be
    read."""
    path = _path(repo, rev) if repo is not None else None
    if path is None or not path.exists():
        return {}
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        return {**row, "at": float(row["at"]), "state": str(row["state"])}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"state": UNKNOWN, "unreadable": f"{path} cannot be read ({exc})"}


def _keep(repo: Path | None, rev: Reviewer, got: Probe) -> str:
    if repo is None:
        return " (not kept: no checkout)"
    row = {"reviewer": _identity(rev), "at": CLOCK.wall(), "state": got.state}
    path = _path(repo, rev)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps({**row, "detail": got.detail, "requests": got.requests}))
    except OSError as exc:
        return f" (the result could not be kept: {exc})"
    return ""


def reading_problem(
    rev: Reviewer,
    repo: Path | None,
    say: Callable[[str], None],
    *,
    asked: Callable[[Probe], None] | None = None,
    **race_kw: Any,
) -> str:
    """Why ``rev`` may not review now, "" when nothing speaks against it. Probes only when ``asked``
    wants the result. A loss stands until a probe comes back whole, whatever its age."""
    row = last(repo, rev)
    if asked:
        got = run(rev, **race_kw)
        asked(got)
        note = ""
        # no answer, or no copy, takes nothing back that an earlier probe showed
        if got.answered and not (got.state == UNKNOWN and row.get("state") == LOST):
            note = _keep(repo, rev, got)
        say(f"  [{rev.name}] {got.line()}{note}")
        if got.state != UNKNOWN:
            row = {"state": got.state, "at": CLOCK.wall(), "detail": got.detail}
    elif why := row.get("unreadable"):
        return (
            f"reading state unknown: {why}. It may have been a loss: `ddflow reviewers test "
            f"{rev.name}` asks again"
        )
    if row.get("state") != LOST:
        return ""
    when = clock.iso_at(row["at"], timespec="minutes")
    return (
        f"it lost text of the reading probe of {when}: {row.get('detail') or 'no detail was kept'}. "
        "What it reviews may not be what it was sent, so it does not count. `ddflow reviewers test "
        f"{rev.name}` asks again; a probe that comes back whole lifts this"
    )
