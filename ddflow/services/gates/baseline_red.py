"""A gate that fails the way the base branch fails is baseline-red, not the branch's fault
(DX-gate-baseline-red, B23bd81462d).

When `ci` or `unit_tests` fails with test ids read from its output, only those ids are run
again in a scratch worktree of the base. If every one of them fails there too, the failure
is not this change's: the gate is recorded `partial` (which `complete` accepts only once a person
has accepted it, `services.gate_accept`) with the reason ``baseline-red: <ids>, bug <id>``. Any id that passes on
the base, any id the output did not name (a capped list, a fail-fast run) or a command that
cannot narrow its tests safely leaves the gate FAILED.

A run that executed nothing measured nothing (B-baseline-branch-only-test-no-tests-ran): an id
it leaves is `unmeasured`, neither passing nor failing there. A test the base LACKS is known
without running it (it cannot fail there, so it is new) and is kept out of the run, because one
unknown path or node id makes pytest abort every id beside it.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...adapters import env as ENV
from ...config import Config
from ...config_sections.baseline import DEFAULT_COUNT_PATTERNS
from ...core import digest as D
from ...infra import worktree as W
from .. import testselect as TS
from ..ci.failure_text import normalise as normalise_paths
from ..flakes import LINE_CHARS
from .baseline import SIG_DETAILED, cache_snapshot, cache_store
from .baseline_sig import echo_within, failure_sig, is_container_repr, uncompared_why
from .testcmd import counts_of

GATES = ("ci", "unit_tests")
SHOWN = 5
#: Ids run on the base at once: under `flakes.MAX_FAILED_TESTS`, which cuts a run's listed failures.
CHUNK = 40
#: Said in the evidence: the comparison is only as clean as a fresh checkout is.
ISOLATION = (
    "fresh detached worktree of the base; the inherited environment is checked first (a "
    "PYTHONPATH or DDFLOW_LAUNCH_ROOT naming the branch declines the measurement), so the "
    "base's own code is what ran, but an editable install of the branch or git-ignored "
    "fixtures can still mislead it"
)
#: pytest's exits that ran no test: a usage error (a path or node id it cannot find, a broken
#: conftest), nothing collected.
ABORTED = (4, 5)
#: Its exits that stopped somewhere: interrupted (a collection error too), internal error. Only
#: the ids it reached have an answer, and `-q` does not say which those are.
CUT_SHORT = (2, 3)
#: What a summary counts as a test that ran; an `error` may be a file that never collected.
EXECUTED = ("passed", "failed", "skipped", "xfailed", "xpassed")
#: Times one chunk is retried without the ids pytest said the base lacks.
ROUNDS = 3
#: There is no probe for such a command, so nothing was lost: the failure stands as it was.
NOT_PYTEST = "the gate's command cannot narrow its tests safely"
_NOT_FOUND = re.compile(r"^ERROR: (?:file or directory )?not found: (.+)$", re.M)
_PARAM = re.compile(r"^(.*?::[^\[]*)\[.*\]$")
#: The memory address held in an object repr, and only that: `` at 0x...>``. A repr address is
#: the one ``0x`` sequence that is BOTH preceded by `` at `` and followed by the repr's closing
#: ``>``; a hex inside an assertion value (``assert got == 0x10``, ``assert '0x10>' == '0xff>'``)
#: is not. Two runs of one test print a different ``0x...`` for the same object, so an
#: address-only difference is the same failure, not a new offender (B9252d46a4b).
_ADDR = re.compile(r"(?<=\bat )0x[0-9a-f]+(?=>)")


def _norm(text: str) -> str:
    """``text`` with a memory address in an object repr blanked to ``0x`` and the ci tree it ran
    in blanked to ``<tree>`` (GM-ci-path-normalise): a hex inside an assertion value is left
    alone, so a genuine value change still reads as a new offender."""
    return _ADDR.sub("0x", normalise_paths(text))


def candidate_ids(gate: str, command: str, ev: dict[str, Any], fail_fast: bool) -> list[str]:
    """The failing ids to try on the base ([] when the failure cannot be attributed)."""
    if gate not in GATES or fail_fast or ev.get("failed_tests_more"):
        return []
    return list(ev.get("failed_tests") or [])


def leaked_by_env(branch: Path, env: Mapping[str, str] | None = None) -> list[str]:
    """The inherited environment that would make a run in the BASE's scratch worktree import the
    BRANCH's code instead (DX-baseline-red-env-isolation): ``DDFLOW_LAUNCH_ROOT`` naming
    ``branch``, or a non-empty ``PYTHONPATH`` entry naming it. Such an entry lets an id fail on
    the base for the branch's reason, so a measurement made under it proves nothing about the
    base. An EMPTY ``PYTHONPATH`` entry names nothing (``''`` puts the SUBPROCESS's own cwd --
    the scratch tree -- first on ``sys.path``), so an agent shell's ``PYTHONPATH=:`` is not a
    leak; a ``DDFLOW_LAUNCH_ROOT`` or non-empty entry that resolves to the branch is."""
    base_env = ENV.DEFAULT.snapshot() if env is None else dict(env)
    want = Path(branch).resolve()
    leaks: list[str] = []
    forced = (base_env.get("DDFLOW_LAUNCH_ROOT") or "").strip()
    if forced and _same_tree(forced, want):
        leaks.append(f"DDFLOW_LAUNCH_ROOT={forced}")
    for entry in filter(None, (base_env.get("PYTHONPATH") or "").split(ENV.PATH_SEP)):
        if _same_tree(entry, want):
            leaks.append(f"PYTHONPATH={entry}")
    return leaks


def _same_tree(value: str, want: Path) -> bool:
    """Does the path ``value`` name ``want``? A value that cannot be read or resolved names
    nothing (a leak not proven is never claimed)."""
    try:
        return Path(value).resolve() == want
    except OSError:
        return False


def on_base(
    repo: Path,
    base: str,
    gdef,
    ids: list[str],
    run: Callable[[Any, Path], tuple],
    ttl_s: int = 0,
    tree: Path | None = None,
    before: dict[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Run ``ids`` alone on ``base``: ``{"red": bool, ...}``. ``run(gdef, cwd)`` executes a
    command gate and returns (outcome, evidence). With ``ttl_s`` > 0 what was measured on this
    base sha is kept (`services.gates.baseline`): ids already measured are not run again.
    ``tree`` is the checkout that failed them (default ``repo``): what it has and the base has
    not is the branch's own.     ``before`` is the branch's own failure text per id
    (`_failure_sigs(ev)`): a test the base also fails, but differently, is a new offender, not
    baseline-red (B-baseline-red-hides-new-offender-in-red-ratchet). ``env`` is the environment
    the base's run would inherit (default `os.environ`): one that names ``tree`` as the tree to
    import is a leak (DX-baseline-red-env-isolation) and declines the measurement."""
    if not ids:  # all() of nothing is True: no named test is no attribution
        return {"red": False, "why": "no failing test id to run on the base"}
    candidate = tree or repo
    if leak := leaked_by_env(candidate, env):
        return {
            "red": False,
            "why": (
                "not measured on the base: the inherited environment names the branch "
                "checkout as the tree to import ("
                + "; ".join(leak)
                + "), so the base run would run the branch's code, not the base's"
            ),
            "leaked": leak,
            "unmeasured": list(ids),
            "still_failing": [],
            "ids": list(ids),
        }
    sha = W.rev(repo, base)
    if not sha:
        why = f"base {base} does not resolve"
        return {"red": False, "why": why, "unmeasured": ids, "still_failing": []}
    # The commit to measure against IS ``base``'s tip -- what the ci merge just used --
    # not the candidate's own merge-base with ``base`` (the fork point is older, so a test
    # ``base`` broke since the fork reads as a new failure there: B-ci-baseline-older-than-
    # candidate; B48c70b6773's earlier merge-base pin had this wrong).
    known, cached_sigs, whole = cache_snapshot(repo, sha, ttl_s, None, gdef.command)
    count_patterns = Config.load(candidate).baseline.count_patterns
    where = {"base": base, "base_sha": sha}
    # A cache entry measured before failure text was kept (old format, no text) has nothing to
    # compare against: re-run it so a later new offender is spotted, its id-only verdict stands
    # meanwhile (B-baseline-red-hides-new-offender-in-red-ratchet). An entry whose text sits at
    # the old cut-to-LINE_CHARS length is ambiguous -- the base's whole reason may differ past it
    # or not -- so it is re-measured too, never guessed either way (B-baseline-red-hides-new
    # -cause, the legacy-cache migration). A WHOLE text of exactly LINE_CHARS length is not the
    # legacy shape though: its WHOLE marker keeps it cached so it is not re-run every gate
    # execution (B60e9e09308).
    todo = [
        i
        for i in ids
        if i not in known
        or (
            known.get(i)
            and (
                i not in cached_sigs
                or (len(cached_sigs[i]) == LINE_CHARS and i not in whole)
                or _stale_cut((before or {}).get(i), cached_sigs[i], whole.get(i))
            )
        )
    ]
    if not todo:
        found = _tally(ids, known, before, cached_sigs, count_patterns)
        return {**found, **where, "cached": True, "ids": ids}
    ran = _run_chunks(repo, sha, gdef, todo, run, ttl_s, candidate)
    if isinstance(ran, str):  # why nothing could be measured
        return _not_run(ran, _tally(ids, known, before, cached_sigs, count_patterns), where)
    outcomes, cmds, seen, base_sigs = ran
    found = _tally(ids, {**known, **seen}, before, {**cached_sigs, **base_sigs}, count_patterns)
    last = outcomes[-1] if outcomes else ""
    return {**found, **where, "isolation": ISOLATION, "command": "; ".join(cmds), "ids": ids,
            "outcome": "failed" if found["red"] or "failed" in outcomes else last}  # fmt: skip


def _stale_cut(branch: str | None, cached: str, marker: str | None = None) -> bool:
    """Is ``cached`` a one-line cut text (measured before the whole lines were kept) while the
    branch's text is built from those lines? The two cannot be compared; measure the base again
    (B17ded97c5f). Not when the entry's ``marker`` says the base was already measured with details
    and gave none (`SIG_DETAILED`): measuring it again would give the same cut text (B199ddfcd37)."""
    return (
        marker != SIG_DETAILED
        and bool(branch)
        and "\n" in branch
        and "\n" not in cached
        and "..." in cached
        and is_container_repr(cached)
    )


def _tally(
    ids: list[str],
    known: dict[str, bool],
    before: dict[str, str] | None = None,
    onbase: dict[str, str] | None = None,
    count_patterns: Sequence[str] = DEFAULT_COUNT_PATTERNS,
) -> dict[str, Any]:
    """What ``known`` says of ``ids``: red only when every one of them failed on the base with
    no id shown to differ (an id whose failure text is absent on either side is counted in
    ``uncompared`` and still toward ``red``: "not different" then is an absence of evidence,
    not a match). A test the base also fails, but DIFFERENTLY, is a new offender, not baseline
    (B-baseline-red-hides-new-offender-in-red-ratchet): it goes to ``different``, so ``still``
    no longer covers it and ``red`` misses it."""
    different = [i for i in ids if known.get(i) and _differs(i, before, onbase, count_patterns)]
    still = [i for i in ids if known.get(i) and i not in different]
    #: Ids whose failure text is missing on EITHER side: `_differs` returns "not different"
    #: then (it never claims a new offender when the branch or the base text is unknown), so
    #: "still failing" for one of these is an ABSENCE of evidence, not proof it failed the same
    #: way. A decision that rests on the comparison being whole-vs-whole (an auto-accept of a
    #: full selection whose reach cannot be told) must treat them as not compared (B0f41a2f1d6).
    uncompared = [i for i in ids if not (before or {}).get(i) or not (onbase or {}).get(i)]
    return {"red": len(still) == len(ids), "still_failing": still, "different": different,
            "unmeasured": [i for i in ids if i not in known], "uncompared": uncompared,
            **({"uncompared_why": why} if (why := uncompared_why(uncompared, known, before, onbase)) else {})}  # fmt: skip


def _differs(
    test_id: str,
    before: dict[str, str] | None,
    onbase: dict[str, str] | None,
    count_patterns: Sequence[str] = DEFAULT_COUNT_PATTERNS,
) -> bool:
    """Does the failure text the BRANCH showed for ``test_id`` differ from what the base showed?
    A test the base also fails, but with a DIFFERENT full reason text, is a new offender, not
    baseline-red. ``failed_reasons`` now keeps each FAILED reason WHOLE (its summary line is not
    cut), so two reasons that differ only past what the display used to cap to are told apart
    (B-baseline-red-hides-new-cause); a base whose text is unknown never claims a new offender.
    A base text that is ambiguous (the legacy cut shape) is re-measured by ``on_base`` before it
    reaches here, so this comparison is always whole-versus-whole."""
    base = (onbase or {}).get(test_id)
    if not base:
        return False
    branch = (before or {}).get(test_id)
    if not branch:
        return False
    return not (
        _same_failure(branch, base)
        or _subset_lines(branch, base, count_patterns)
        or echo_within(_norm(branch), _norm(base))
    )


def _count_matcher(pattern: str) -> re.Pattern[str]:
    """Compile the literal pattern with only its decimal placeholders interpreted."""
    decimal = r"[0-9]{1,18}"
    body = re.escape(pattern).replace(r"\{count\}", rf"(?P<count>{decimal})")
    body = body.replace(r"\{total\}", rf"(?P<total>{decimal})")
    return re.compile(rf"{body}(?!\w|\.[0-9])")


def _count_parts(
    head: str, matcher: re.Pattern[str]
) -> tuple[tuple[str | int | None, ...], int] | None:
    """Keep surrounding text exact and compare only the captured numbers numerically."""
    match = matcher.match(head)
    if match is None:
        return None
    parts: list[str | int | None] = []
    previous_end = 0
    for group in range(1, matcher.groups + 1):
        start, end = match.span(group)
        value = None if group == matcher.groupindex["count"] else int(match[group])
        parts.extend((head[previous_end:start], value))
        previous_end = end
    parts.append(head[previous_end:])
    return tuple(parts), int(match["count"])


def _head_shrinks(branch: str, base: str, removed: int, count_patterns: Sequence[str]) -> bool:
    """Recognize an exact headline or a count that stayed the same or dropped with its details."""
    if branch == base:
        return True
    for pattern in count_patterns:
        matcher = _count_matcher(pattern)
        mine, theirs = _count_parts(branch, matcher), _count_parts(base, matcher)
        if mine and theirs and mine[0] == theirs[0]:
            drop = theirs[1] - mine[1]
            if drop == 0 or drop == removed > 0:
                return True
    return False


def _subset_lines(branch: str, base: str, count_patterns: Sequence[str]) -> bool:
    """Is every detail line of the branch's failure text (as a multiset) a line of the base's (paths and
    addresses blanked)? A test that lists offenders one per line and now lists FEWER of the
    base's is improving, so it still reads as failing as on the base (B49da193978). Runner
    agnostic: it only compares sets of lines, so a format it cannot split changes nothing. The
    first line is read as a headline: a text cut down to it alone is an aborted run, not fewer
    offenders, and a bare offender list with no headline stays conservative (different)."""
    mine = [x.strip() for x in _norm(branch).splitlines() if x.strip()]
    theirs = [x.strip() for x in _norm(base).splitlines() if x.strip()]
    if not mine or not theirs:
        return False
    removed = len(theirs) - len(mine)
    if len(mine) == 1 and len(theirs) == 1:
        # One repr line, ``assert not ['a', 'b']`` (B139a31c008); a bare list has no headline.
        return not mine[0].startswith("[") and _list_subset(mine[0], theirs[0], count_patterns)
    # The headline must match (a count may only shrink with the list) and a detail line must remain.
    # Detail lines compare as MULTISETS: each branch line consumes one base line, so a repeated
    # offender needs as many base lines. A list-repr line among them is NOT read as a subset (a
    # retained list also justifying a shrunk one hides a repeated offender): such a text stays
    # conservative (different).
    details = Counter(mine[1:])
    details.pop(mine[0], None)
    return (
        bool(details)
        and not details - Counter(theirs[1:])
        and _head_shrinks(mine[0], theirs[0], removed, count_patterns)
    )


_ITEM = re.compile(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"")


def _list_parts(line: str) -> tuple[str, str, str] | None:
    """``(before, body, after)`` of a line that is a repr of a list (``assert not ['a', 'b']``):
    the text before the first ``[``, what the brackets hold and what follows the last ``]``."""
    open_, close = line.find("["), line.rfind("]")
    if open_ < 0 or close < open_:
        return None
    return line[:open_], line[open_ + 1 : close].strip(), line[close + 1 :]


def _tokens(body: str) -> list[str] | None:
    """The quoted items of a list body, each as written, or None unless the body is WHOLE: only
    quoted items and separators, none holding an ellipsis (a repr cut by pytest or reprlib)."""
    found = list(_ITEM.finditer(body))
    if not found or any(_ELLIPSIS in m.group(0) for m in found):
        return None
    ends = [0, *(x for m in found for x in m.span())]
    gaps = [body[ends[i] : ends[i + 1]] for i in range(0, len(ends) - 1, 2)] + [body[ends[-1] :]]
    if gaps[0] or gaps[-1] or any(g != ", " for g in gaps[1:-1]):  # one comma between elements
        return None
    return [m.group(0) for m in found]


def _list_removed(branch: str, base: str, count_patterns: Sequence[str]) -> int | None:
    """How many items the branch's repr-of-list line lost against the base's (0 for a cut base),
    or None unless the two read alike apart from the list and the branch's items are a
    non-empty sub-multiset of the base's (an improvement, B139a31c008). Same text around the
    list. A whole base list also needs a number in that text to shrink only by the items
    removed (`_head_shrinks`). A base list that pytest or reprlib CUT (it holds an ellipsis,
    anywhere) cannot be counted, but a branch item among its leading whole elements (`_shown`) is proven; the text before the list must then be equal. A branch list
    that is itself cut proves nothing."""
    a, b = _list_parts(branch), _list_parts(base)
    mine = _tokens(a[1]) if a else None
    if not a or not b or not mine or a[2] != b[2]:
        return None
    theirs = _tokens(b[1])
    if theirs is not None:
        lost = len(theirs) - len(mine)
        ok = not Counter(mine) - Counter(theirs) and _head_shrinks(a[0], b[0], lost, count_patterns)
        return lost if ok else None
    if _ELLIPSIS not in b[1] or a[0] != b[0]:
        return None
    return 0 if not Counter(mine) - Counter(_shown(b[1])) else None


def _shown(body: str) -> list[str]:
    """The quoted items at the start of a CUT list body that are surely whole elements: read
    left to right, each after a ``, `` separator, up to the first item that holds the cut (an
    ellipsis) or the first text that is not a separator. Past the cut pytest's repr has lost
    quotes, so nothing there pairs reliably and none of it is read."""
    out: list[str] = []
    pos = 0
    for m in _ITEM.finditer(body):
        if body[pos : m.start()] != (", " if pos else ""):
            break
        if _ELLIPSIS in m.group(0) or body[m.end() : m.end() + 2] not in (", ", ""):
            break  # the cut, or a literal not followed by a separator (``'a' 'b'`` is one 'ab')
        out.append(m.group(0))
        pos = m.end()
    return out


def _list_subset(branch: str, base: str, count_patterns: Sequence[str]) -> bool:
    """Is the branch's repr-of-list line an improvement on the base's (`_list_removed`)?"""
    return _list_removed(branch, base, count_patterns) is not None


#: pytest cuts a long repr to a fixed length, ``head...tail`` (`_pytest._io.saferepr._ellipsize`).
_ELLIPSIS = "..."
_RUN = re.compile(r"\.{3,}")


def _cut(text: str) -> tuple[int, int] | None:
    """The span ``(first, last)`` of positions where the first ellipsis of ``text`` may start,
    or None without one. A run of more than three dots is a cut next to a literal dot (the
    head ends in ``.`` or the tail starts with one): the cut is one of its last-three windows."""
    m = _RUN.search(text)
    return (m.start(), m.end() - len(_ELLIPSIS)) if m else None


def _same_failure(branch: str, base: str) -> bool:
    """Whether two failure texts are one failure, tree paths and addresses blanked. pytest
    ellipsizes a long repr by LENGTH (``head...tail``, each a fixed number of characters), and
    the ci tree and the base's scratch tree have paths of different lengths, so the same
    failure is cut at a different place once the paths are blanked. The RAW texts tell that
    from a real change: a cut of one repr sits at the same raw position in both, so the heads
    have the same raw length and so do the tails; only then the blanked head of one must be a
    prefix of the other's and the blanked tail a suffix. Anything else differs: a changed
    visible text is not read as a cut (B710b7cc84f). What the cut hides cannot be compared; the
    few characters one head or tail shows beyond the other's (the root-length difference) are
    the same loss, so a change confined to them is not seen."""
    if _norm(branch) == _norm(base):
        return True
    cuts = [_cut(branch), _cut(base)]
    if None in cuts or len(branch) != len(base):
        return False
    lo, hi = max(c[0] for c in cuts), min(c[1] for c in cuts)  # type: ignore[index]
    if lo > hi:  # no one position is a cut in both
        return False
    k = lo
    head_a, tail_a = _norm(branch[:k]), _norm(branch[k + len(_ELLIPSIS) :])
    head_b, tail_b = _norm(base[:k]), _norm(base[k + len(_ELLIPSIS) :])
    heads = head_a.startswith(head_b) or head_b.startswith(head_a)
    tails = tail_a.endswith(tail_b) or tail_b.endswith(tail_a)
    return heads and tails


def _failure_sigs(ev: dict[str, Any]) -> dict[str, str]:
    """The branch's own failure text per id ({} when the evidence kept none): what ``on_base``
    compares against the base's text to spot a new offender in an already-red test. Each FAILED
    reason is kept WHOLE so a new cause past the old display cap is told apart
    (B-baseline-red-hides-new-cause)."""
    return {i: sig for i in ev.get("failed_reasons") or {} if (sig := failure_sig(ev, i))}


def _not_run(why: str, found: dict[str, Any], where: dict[str, str]) -> dict[str, Any]:
    """``found`` of a base that could not be run for the reason ``why``."""
    if why == NOT_PYTEST:
        return {**found, **where, "why": why, "red": False, "compared": False, "unmeasured": []}
    return {**found, **where, "why": why, "red": False}


def _run_chunks(repo: Path, sha: str, gdef, todo: list[str], run, ttl_s: int, branch: Path):
    """``(outcomes, commands, {id: failed on the base}, {id: failure text on the base})`` of
    running ``todo`` on a scratch checkout of ``sha`` in chunks under the evidence cap on
    listed failures (a run's list is never cut); or the reason it could not. An id the dict
    lacks was not measured."""
    outcomes: list[str] = []
    cmds: list[str] = []
    known: dict[str, bool] = {}
    base_sigs: dict[str, str] = {}
    with W.scratch_tree(repo, sha, detach=True, prefix="ddflow-base.", quiet=True) as tree:
        if tree.path is None:
            return "no scratch worktree of the base could be made"
        known = {i: False for i in todo if _branch_only(tree.path, branch, i)}
        cache_store(repo, sha, known, ttl_s, gdef.command)
        rest = [i for i in todo if i not in known]
        for start in range(0, len(rest), CHUNK):
            ran = _probe(gdef, tree.path, rest[start : start + CHUNK], run)
            if isinstance(ran, str):
                return ran
            outcome, tried, seen, sigs = ran
            outcomes.append(outcome)
            cmds += tried
            known.update(seen)
            base_sigs.update(sigs)
            cache_store(repo, sha, seen, ttl_s, gdef.command, sigs)
    return outcomes, cmds, known, base_sigs


def _branch_only(root: Path, branch: Path, test_id: str) -> bool:
    """Is ``test_id`` in a file ``branch`` has and the base at ``root`` has not? Asked of both: an
    id relative to a directory the command enters (`cd app && pytest`) is at neither root."""
    path = test_id.split("::", 1)[0]
    return path.endswith(".py") and (branch / path).exists() and not (root / path).exists()


def _probe(gdef, root: Path, part: list[str], run):
    """``(outcome, commands, {id: failed on the base}, {id: failure text on the base})`` of one
    chunk, or why it could not be run. A run that executed nothing is asked which ids the base
    lacks and repeated without them; an id left out of the dict was not measured."""
    outcome = ""
    cmds: list[str] = []
    seen: dict[str, bool] = {}
    sigs: dict[str, str] = {}
    for _round in range(ROUNDS):
        cmd = TS.run_command(gdef.command, part, root)
        if not cmd:
            return NOT_PYTEST
        cmds.append(cmd)
        probe = replace(gdef, command=cmd)
        outcome, ev = run(probe, root)
        if not _no_verdict(outcome, ev, len(part)):
            return (
                outcome,
                cmds,
                {**seen, **_verdicts(probe, part, outcome, ev)},
                {
                    **sigs,
                    **_base_signatures(ev, part),
                },
            )
        lacking, unsure = _lacking(probe, root, part, ev, run)
        seen.update(dict.fromkeys(lacking, False))
        for test_id in unsure:  # alone, what pytest names can only be this id
            alone = _probe(gdef, root, [test_id], run)
            if not isinstance(alone, str):
                cmds += alone[1]
                seen.update(alone[2])
                sigs.update(alone[3])
        part = [i for i in part if i not in lacking and i not in unsure]
        if not part or not (lacking or unsure):
            break
    return outcome, cmds, seen, sigs


def _base_signatures(ev: dict[str, Any], part: list[str]) -> dict[str, str]:
    """The base run's own failure text per id ({} for ids whose text it kept none of)."""
    return {i: sig for i in part if (sig := failure_sig(ev, i))}


def _no_verdict(outcome: str, ev: dict[str, Any], asked: int) -> bool:
    """Did a run that RAN leave any of the ``asked`` ids unreached? Its exit says so, or it counts
    fewer tests than it was asked for (a kept `-k` deselects some). A failed run with no count
    at all is left to its listed failures."""
    code = ev.get("exit")
    if code in ABORTED:
        return True
    counts = counts_of(" ".join(ev.get("summary") or ()))
    ran = sum(counts.get(word, 0) for word in EXECUTED)
    if code in CUT_SHORT or outcome == "passed":
        return ran < asked
    return 0 < ran + counts.get("error", 0) < asked


def _lacking(probe, root: Path, part: list[str], ev: dict[str, Any], run) -> tuple[list, list]:
    """``(ids the base lacks, ids pytest's answer cannot tell apart)``. Only pytest naming an id
    says it is missing: the same exit is a broken conftest. pytest-xdist exits 5 and names none,
    so a serial run asks; an unknown name stops pytest at collection, so that runs no test."""
    named = _names(ev)
    if not named and ev.get("exit") in ABORTED:
        named = _names(run(replace(probe, command=f"{probe.command} -n 0"), root)[1])
    stems = [_PARAM.sub(r"\1", i) for i in part]
    lacking: list[str] = []
    unsure: list[str] = []
    for test_id, stem in zip(part, stems, strict=True):
        if any(_same(n, test_id) for n in named):
            lacking.append(test_id)
        elif any(_same(n, stem) for n in named):  # it prints `test_p` for `test_p[9]`
            (lacking if stems.count(stem) == 1 else unsure).append(test_id)
    return lacking, unsure


def _names(ev: dict[str, Any]) -> list[str]:
    """What the run's output says it could not find."""
    return _NOT_FOUND.findall(str(ev.get("tail") or ""))


def _same(printed: str, test_id: str) -> bool:
    """Is ``printed`` (pytest prints it absolute) ``test_id``?"""
    return printed == test_id or printed.endswith(f"/{test_id}")


def _verdicts(gdef, part: list[str], outcome: str, ev: dict[str, Any]) -> dict[str, bool]:
    """``{id: failed on the base}`` of one run; {} when it cannot say which ids PASS: it could
    not run, listed nothing, listed a cut list, or stopped at the first failure (`-x`)."""
    failing = set(ev.get("failed_tests") or ())
    whole = (
        outcome == "passed"
        or ev.get("exit") in CUT_SHORT  # `_no_verdict` found that it reached them all
        or (outcome == "failed" and failing and (len(part) == 1 or not TS.fail_fast(gdef.command)))
    )
    if not whole or ev.get("failed_tests_more"):
        return {}
    return {i: i in failing for i in part}


def bug_id(ids: list[str], sha: str) -> str:
    return "B" + D.of_obj([sorted(ids), sha[:12]], length=10)


def reason_text(ids: list[str], bug: str) -> str:
    shown = ", ".join(ids[:SHOWN]) + (f" (+{len(ids) - SHOWN} more)" if len(ids) > SHOWN else "")
    return f"baseline-red: {shown}, bug {bug or 'not filed'}"
