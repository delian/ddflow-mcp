"""The review scheduler: race chunks, retry, settle, and merge re-reviews.

Split out of ``ddflow/services/review.py``: ``_bounded``/``_race``/``_retry_truncated``
concurrency, ``_preflight``/``_absorb_chunk``, and the ``review``/``_settle``/
``merge_rerun`` top level. It sits above ``.engine`` (chunking + backends) and
``.transport`` (cancellation).
"""

from __future__ import annotations

import dataclasses
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ...adapters import env as ENV
from ...adapters.reviewer_clients import EMPTY
from ...config import Config, ConfigConflict
from ...core import blobref as B
from ...core.digest import content_digest
from ...core.redact import mask_secrets
from .. import prompts as PR
from ..redact_report import session_patterns
from . import checklist as CK
from . import login as LG
from . import parse_claim as PC
from . import piece_claim as PI
from .engine import (
    DID_NOT_CONVERGE,
    TRUNCATED,
    _chunk_budget,
    chunk_files,
    cut_note,
    diff_fence,
    ensure_running,
    parse,
    strip_hunk_context,
    unread,
)
from .model import (
    ERROR,
    PARTIAL,
    REVIEWED,
    UNAVAILABLE,
    Finding,
    Reviewer,
    ReviewResult,
    finding_digest,
)
from .retry import carried, classify_exhaustion
from .runner_race import (  # noqa: F401  (the names this module's callers and tests still read here)
    AUTO_CONCURRENCY_CEILING,
    _bounded,
    _cancel_twins,
    _concurrency,
    _race,
    _retryable,
)
from .runner_retry import (  # noqa: F401  (the names this module's callers and tests still read here)
    _answered,
    _answered_too_few,
    _halves,
    _halving,
    _not_retried,
    _retry_empty,
    _retry_truncated,
)


def _preflight(
    rev: Reviewer, diff: str, res: ReviewResult, repo: Path | None, lifetime: ExitStack
) -> ReviewResult | None:
    """Everything that makes a review impossible before a single request is sent.

    Returns the finished (UNAVAILABLE) result, or None to proceed. Separated out
    because there are a lot of distinct ways not to review and each needs its own
    remedy in the message -- collapsing them into one "review failed" sends an operator
    hunting through the wrong half of the system.
    """
    if not rev.enabled:
        res.status, res.reason = UNAVAILABLE, "reviewer is disabled in config"
        return res
    if rev.kind == "command":
        if not rev.command:
            res.status, res.reason = UNAVAILABLE, "kind='command' but no command is set"
            return res
    elif not rev.base_url or not rev.model:
        res.status, res.reason = UNAVAILABLE, (f"reviewer {rev.name!r} has no base_url or model")
        return res
    if not diff.strip():
        # An empty diff is the commonest way a review passes vacuously: the command ran,
        # the model replied "looks fine", and nothing was actually examined.
        res.status, res.reason = UNAVAILABLE, "the diff is empty — nothing was reviewed"
        return res

    if rev.login_probe and (why := LG.gap(rev, ENV.DEFAULT.snapshot(), repo)):
        res.status, res.reason = UNAVAILABLE, why
        return res

    if rev.launch:
        ready, note = ensure_running(rev, repo=repo, lifetime=lifetime)
        if not ready:
            res.status, res.reason = UNAVAILABLE, note
            return res
        if note:
            res.reason = note

    return None


#: The reasons `_absorb_chunk` gives a reply that is not a review.
EMPTY_COMPLETION = EMPTY
OFF_CONTRACT = "came back OFF CONTRACT:"


def _absorb_chunk(
    res: ReviewResult,
    index: int,
    content: str,
    err: str,
    all_raw: list[str],
    files: list[str] | None = None,
    partial: list[str] | None = None,
) -> list[Finding] | None:
    """Fold one chunk's reply into the result. Returns its findings, or None if it did
    not produce a usable review -- recorded in `res.unreviewed` with its files.

    The three not-a-review cases are kept distinct because their remedies differ:
    a transport error (endpoint, key, binary), an EMPTY completion, and an
    OFF-CONTRACT reply — thousands of tokens of deliberation with no STATUS block in
    them, or one that declares more findings than can be read. Only the last is easy to mistake for a review, which is why length is never
    treated as a verdict.
    """

    def lost(why: str) -> None:
        res.unreviewed.append({"chunk": index, "files": list(files or []), "reason": why})

    if err:
        res.chunks_off_contract += err.startswith(EMPTY)
        lost(err)
        # The parts of a chunk that did come back: their findings are real, the chunk is
        # still unreviewed (and says so), so nothing is claimed that was not looked at.
        for part in partial or ():
            found, _ok = parse(part)
            for f in found:
                f.chunk = index
                f.digest = finding_digest(f.severity, f.location, f.title, f.detail)
            res.findings.extend(found)
            all_raw.append(part)
        if partial:
            res.unreviewed[-1]["partial"] = len(partial)
        return None
    if not content:
        res.chunks_off_contract += 1
        lost(EMPTY_COMPLETION)
        return None
    all_raw.append(content)
    findings, on_contract = parse(content)
    # Also of a reply that is no complete review: what it does say is not dropped.
    for f in findings:
        f.chunk = index
        f.digest = finding_digest(f.severity, f.location, f.title, f.detail)
    res.findings.extend(findings)
    if not on_contract:
        res.chunks_off_contract += 1
        lost(
            f"{OFF_CONTRACT} {len(content)} chars with {unread(content)}. Not counted as reviewed."
        )
        return None
    res.chunks_reviewed += 1
    res.reviewed.append(index)
    return findings


def _waves(rev: Reviewer, sent: int) -> int:
    """Rounds of FIRST copies a review of `sent` chunks needs at `rev`'s concurrency: `_race`
    queues every chunk's first copy before any hedge copy. A first copy that fails is
    answered by a hedge copy in a later round, which this does not count -- such a review
    then reads as slower per request than it was, never faster."""
    return max(1, -(-sent // _concurrency(rev, sent))) if sent else 1


class _Progress:
    """The lines a running review prints, and the tick it hands its caller.

    One line per chunk as it settles, and one naming what is still awaited every tick:
    a review that said nothing for half an hour was killed as hung (bug B9d8bd466c3).
    """

    def __init__(
        self,
        files,
        started,
        timeout_s,
        on_progress=None,
        on_tick=None,
        *,
        reviewer: str = "",
        total_s: float = 0,
    ) -> None:
        self.files, self.started, self.timeout_s = files, started, timeout_s
        #: the reviewer's `total_budget_s`: what bounds a ROUND, which may hold several waves
        #: of requests each cut at ``timeout_s`` (a retry round read as a request that outlived
        #: its cut, B-review-retry-exceeds-request-cut-and-truncates-2026-12-09)
        self.total_s = total_s
        self.who = f"[{reviewer}] " if reviewer else ""
        self.round_started = started
        self.on_progress, self.on_tick = on_progress, on_tick

    def _say(self, line: str) -> None:
        if self.on_progress:
            self.on_progress(line)

    def _where(self, i: int) -> str:
        names = ", ".join(self.files[i]) or "no file header"
        return f"{self.who}chunk {i + 1}/{len(self.files)} ({names})"

    @staticmethod
    def _lost_state(err: str) -> str:
        """Why a chunk was not reviewed, in one word an agent can read at a glance: truncated
        (the reviewer spent its tokens reasoning), quota (its account wall), timeout, or the
        plain "NOT reviewed"."""
        if err.startswith(TRUNCATED):
            return "truncated"
        if classify_exhaustion(err):  # the account wall is the cause even behind a prefix
            return "quota"
        if err.startswith(DID_NOT_CONVERGE) or "timed out" in err:
            return "timeout"
        return "NOT reviewed"

    def settled(self, i: int, got: tuple[str, str], how: str = "") -> None:
        content, err = got
        found, on_contract = parse(content) if content and not err else ([], False)
        elapsed = f"{time.time() - self.started:.0f}s"
        if on_contract:
            self._say(f"  {self._where(i)}: reviewed{how}, {len(found)} finding(s), {elapsed}")
            return
        why = (err or ("off contract" if content else "empty completion")).splitlines()[0]
        state = self._lost_state(err or "")
        self._say(f"  {self._where(i)}: {state}{how}, {elapsed} -- {why[:200]}")

    def tick(self, waiting: list[int], how: str = "") -> None:
        if self.on_tick:
            self.on_tick()
        self._say(
            f"  {self.who}... waiting on {len(waiting)} of {len(self.files)} chunk(s){how} "
            f"({', '.join(str(i + 1) for i in waiting)}), "
            f"{time.time() - self.started:.0f}s elapsed, {time.time() - self.round_started:.0f}s "
            f"in this round; each request is cut at {self.timeout_s}s"
            + (f", the whole review at {self.total_s:.0f}s" if self.total_s else "")
        )


def _name_unreviewed(res: ReviewResult) -> None:
    """Put EVERY chunk nobody reviewed, with its files, into the reason.

    The author needs to know what lacks coverage, not only the first thing that went
    wrong: "6/9 reviewed -- chunk 5: TRUNCATED" left two missing chunks unnamed and
    every file unnamed (bug Bd2332f8f2a).
    """
    if not res.unreviewed:
        return
    n = res.chunks_total
    lines = [
        f"  chunk {u['chunk']}/{n} ({', '.join(u['files']) or 'no file header'}): {u['reason']}"
        for u in res.unreviewed
    ]
    head = f"{len(res.unreviewed)} of {n} chunk(s) not reviewed:"
    res.reason = "\n".join([*([res.reason] if res.reason else []), head, *lines])


def _prepare_review(
    rev: Reviewer,
    diff: str,
    res: ReviewResult,
    repo: Path | None,
    cfg: Config | None,
    lifetime: ExitStack,
    say: Callable[[str], None] | None,
    read_probe: Callable[[Any], None] | None,
    **race_kw: Any,
) -> ReviewResult | tuple[str, ...]:
    """Resolve and validate the error policy before preflight can start a reviewer."""
    try:
        if cfg is None and repo is not None:
            cfg = Config.load(repo)
        patterns = tuple(session_patterns(cfg))
        mask_secrets("", patterns)
    except (OSError, ValueError, ConfigConflict):
        res.reason = (
            "could not load the project's redaction policy. Check its ddflow configuration."
        )
        return res
    problem = _preflight(rev, diff, res, repo, lifetime)
    if problem is None and repo is not None:
        speak, race_kw["secret_patterns"] = say or (lambda _line: None), patterns
        ask = sys.modules[__package__].reading_problem  # loaded with the first review, not before
        if why := ask(rev, repo, speak, asked=read_probe, **race_kw):
            res.status, res.reason = UNAVAILABLE, why
            return res
    return problem if problem is not None else patterns


def review(  # noqa: PLR0913 -- one reviewer run: what, how, and four callbacks
    rev: Reviewer,
    diff: str,
    intent: str,
    *,
    context: str = "",
    repo: Path | None = None,
    tree: Path | None = None,
    cfg: Config | None = None,
    prompt_overrides: dict[str, str] | None = None,
    only: list[int] | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_tick: Callable[[], None] | None = None,
    tick_s: float = 60,
    on_chunk: Callable[[int, str], None] | None = None,
    on_plan: Callable[[str, int, int, list[int]], None] | None = None,
    manifest: str = "",
    chunk_max_tokens: int = 0,
    split_rounds: int = 2,
    retry_min_answered: float = 0.0,
    source: Callable[[str], bytes | None] | None = None,
    read_probe: Callable[[Any], None] | None = None,
) -> ReviewResult:
    """Run one reviewer over one diff. Never raises; encodes everything in the status.

    ``on_progress`` gets a line as each chunk settles and, every ``tick_s`` while chunks
    are in flight, one naming what is still awaited; ``on_tick`` is called at the same
    cadence, on the caller's thread (the api renews the caller's lease there).
    ``on_chunk(n, reply)`` gets each chunk's whole reply the moment it arrives, so a
    caller can keep the finding bodies even if the run is cut short (bug B206).
    ``tree`` is the working tree under review: a command reviewer must leave it as it
    found it, and only it is watched (B708761957b).
    ``cfg`` supplies the existing project redaction policy for reviewer errors. Without it,
    load the policy from ``repo``, or use the shipped defaults if no repo was supplied.
    ``manifest`` (``review_manifest.build``) lists the whole change; every chunk's prompt
    carries it, so a reviewer can check what a sibling chunk adds.
    ``only`` names the chunks (1-based, as a full run numbers them) to send; the rest
    are neither sent nor counted as lost -- `merge_rerun` folds such a run into the
    record of the full one.
    ``chunk_max_tokens`` (> 0) caps the tokens one chunk's request may spend below the
    reviewer's own ``max_tokens``; ``split_rounds`` is how many times a chunk lost to size
    (out of tokens or time) is halved and retried (``_retry_truncated``).
    ``retry_min_answered`` (> 0) is the share of the sent chunks the first pass must have
    answered for that retry to run at all (`_answered_too_few`).
    ``source(path)`` is a file's text as it was reviewed, None when it cannot be read: with it a claim
    that such a file does not parse is tested (`parse_claim`).
    ``read_probe`` gets the result of a reading probe made first, whatever its entry says
    (`echo_probe`); a reviewer that loses text is UNAVAILABLE.
    """
    if chunk_max_tokens > 0 and chunk_max_tokens < rev.max_tokens:
        rev = dataclasses.replace(rev, max_tokens=chunk_max_tokens)
    res = ReviewResult(reviewer=rev.name, model=rev.model, family=rev.resolved_family())
    started = time.time()

    with ExitStack() as lifetime:
        secret_patterns = _prepare_review(
            rev, diff, res, repo, cfg, lifetime, on_progress, read_probe, tree=tree
        )
        if isinstance(secret_patterns, ReviewResult):
            return secret_patterns

        stripped = strip_hunk_context(diff)
        chunk_budget = _chunk_budget(rev)
        _split_diff = sys.modules[__package__].split_diff

        chunks = _split_diff(stripped, chunk_budget)
        res.chunks_total = len(chunks)
        res.diff_sha, res.max_chunk_chars = diff_digest(stripped), chunk_budget
        wanted = sorted(set(only or ())) or list(range(1, len(chunks) + 1))
        outside = [n for n in wanted if not 1 <= n <= len(chunks)]
        if outside:
            res.status = ERROR
            res.reason = f"no chunk {outside} -- this diff has chunks 1..{len(chunks)}"
            return res
        # Checkpoint the cut identity BEFORE `chunk_files` (which opens files): a kill must not lose
        # the resume plan, and neither `wanted` nor the plan line depends on the chunk-file objects.
        if on_plan:
            on_plan(res.diff_sha, res.chunks_total, res.max_chunk_chars, wanted)
        files = [chunk_files(c) for c in chunks]
        res.requested = sorted(set(only or ()))

        overrides = dict(prompt_overrides or {})
        if rev.system_prompt_path:
            # A per-reviewer override still wins: two reviewers may want different
            # instructions, which a single project-wide template cannot express.
            overrides["review_system"] = rev.system_prompt_path
        try:
            system = CK.system_prompt(repo, overrides, extra_rules=rev.extra_rules)
            user_tmpl = PR.resolve("review_user", repo, overrides)
        except PR.TemplateError as exc:
            res.status, res.reason = ERROR, str(exc)
            return res

        def render(chunk: str, i: int, piece: tuple[int, int] = (0, 0)) -> str:
            # ONE renderer for the first pass and the truncation retry, so they cannot drift.
            # ``piece``: which of how many, of a part that is sent again in pieces.
            return PR.render(
                user_tmpl,
                intent=intent,
                context=context,
                diff=chunk,
                fence=diff_fence(chunk),
                chunk_index=i,
                chunk_total=len(chunks),
                manifest=manifest,
                manifest_fence=diff_fence(manifest),
                chunk_files=", ".join(chunk_files(chunk)),
                cut="" if piece[1] else cut_note(chunks, i, chunk),
                piece=PI.piece_note(chunk, *piece) if piece[1] else "",
            )

        try:
            users = [render(chunks[n - 1], n) for n in wanted]
        except PR.TemplateError as exc:
            res.status, res.reason = ERROR, f"review_user template: {exc}"
            return res

        progress = _Progress(
            files,
            started,
            rev.timeout_s,
            on_progress,
            on_tick,
            reviewer=rev.name,
            total_s=rev.total_budget_s,
        )

        def _keep(n: int, got: tuple[str, str]) -> None:
            if on_chunk and got[0]:
                on_chunk(n, got[0])

        # `_race` and the retry index the SENT chunks (positions in `wanted`); progress and
        # absorption speak chunk numbers.
        res.waves = _waves(rev, len(users))
        _race_ = sys.modules[__package__]._race
        res.origin = {
            "questions": [],
            "replies": [],
            "answers": [],
        }  # filled by each race, the retries' too

        first = _race_(
            rev,
            system,
            users,
            started,
            on_settled=lambda k, got: (_keep(wanted[k], got), progress.settled(wanted[k] - 1, got)),
            on_tick=lambda waiting: progress.tick([wanted[k] - 1 for k in waiting]),
            tick_s=tick_s,
            tree=tree,
            secret_patterns=secret_patterns,
            origin=res.origin,
        )
        asked = _retry_empty(
            rev,
            system,
            users,
            first,
            started,
            waiting=lambda lost: progress.tick([wanted[k] - 1 for k in lost], " on retry"),
            tree=tree,
            tick_s=tick_s,
            secret_patterns=secret_patterns,
            origin=res.origin,
        )
        _say_retried(first, asked, wanted, _keep, progress)
        first = asked
        # The retry races PARTS of the lost chunks, so its indices are not chunk numbers:
        # its ticks name the chunks being retried instead (critic).
        retried = [wanted[k] - 1 for k, (_c, err) in enumerate(first) if _retryable(err)]
        progress.round_started = time.time()
        partial: dict[int, list[str]] = {}
        pieces: dict[int, int] = {}  # by position in `wanted`: in how many a part was sent again
        dropped = _answered_too_few(first, retry_min_answered)
        if dropped and len(retried) > rev.halve_up_to:
            results = _not_retried(first, dropped, progress._say, rev.name)
        else:
            asked, bounds = _halving(rev, bool(dropped), split_rounds)
            results = _retry_truncated(
                asked,
                system,
                [chunks[n - 1] for n in wanted],
                first,
                lambda chunk, k, piece: render(chunk, wanted[k - 1], piece),
                started,
                on_tick=lambda _parts: progress.tick(retried, " on retry"),
                tree=tree,
                tick_s=tick_s,
                **bounds,
                partial=partial,
                pieces=pieces,
                secret_patterns=secret_patterns,
                origin=res.origin,
            )
            _say_retried(first, results, wanted, _keep, progress)

    all_raw: list[str] = []
    # Absorbed in CHUNK order whatever order they finished in, so the findings, the raw
    # transcript and the reported failures do not depend on which copy was quick.
    for n, (content, err) in zip(wanted, results, strict=True):
        _absorb_chunk(res, n, content, err, all_raw, files[n - 1], partial.get(wanted.index(n)))
    res.raw = "\n\n---\n\n".join(all_raw)
    res.elapsed_s = time.time() - started
    if source is not None:
        PC.set_aside(res, chunks, files, source)
    PI.note(res, chunks, {wanted[k]: count for k, count in pieces.items()})
    _settle(res)
    _stamp_raised_by(res, res.findings)
    return res


def _say_retried(first, results, wanted, keep, progress) -> None:
    """Keep and say each chunk the truncation retry changed, as it now stands."""
    for k, (before, after) in enumerate(zip(first, results, strict=True)):
        if before != after:
            keep(wanted[k], after)
            progress.settled(wanted[k] - 1, after, " on retry")


def _settle(res: ReviewResult) -> None:
    """Status and reason from coverage: every chunk, some, or none."""
    _name_unreviewed(res)
    res.degraded = classify_exhaustion(res.reason) if res.reason else ""
    # a misread chunk did bring an answer, and so did one that is off contract with findings
    whys = [u["reason"] for u in res.unreviewed]
    said = res.findings and any(why.startswith(OFF_CONTRACT) for why in whys)
    if res.chunks_reviewed == 0 and not said and PC.MISREAD not in whys:
        res.status = UNAVAILABLE
        res.reason = res.reason or "no chunk produced a usable review"
    elif res.chunks_reviewed < res.chunks_total:
        res.status = PARTIAL
        if not res.unreviewed:  # a --chunk run with nothing to merge into
            res.reason = f"only chunk(s) {res.requested} were sent; the rest were not reviewed here"
    else:
        res.status = REVIEWED
        res.reason = ""


def diff_digest(diff: str) -> str:
    """What a chunk number refers to: the diff as reviewers are sent it, and the rule by which it
    is cut. Change the number with `_split_hunk`: a recorded chunk is then not taken for another."""

    return content_digest(f"cut 2\n{strip_hunk_context(diff)}", errors="replace")


def _in_rerun_cut(prior: dict[str, Any], f: dict[str, Any]) -> bool:
    """Is finding ``f`` of the record ``prior`` numbered in the cut a re-run chunk refers to?
    In a record of a DELTA round only the delta's own findings (`delta_raised`) are; the ones
    it carried from an earlier round are numbered in that round's cut, and a chunk number of
    this one must not drop them (B00e6b5a540). Any other record numbers all in one cut."""
    if "delta_raised" not in prior:
        return True
    digest = f.get("digest")
    # one the delta raised again is the EARLIER copy that stayed, numbered in the earlier cut
    return digest in set(prior["delta_raised"]) and digest not in set(
        prior.get("delta_reraised", ())
    )


def _kept_over_rerun(prior: dict[str, Any], f: dict[str, Any], again: set[int], who: str) -> bool:
    """Should finding ``f`` of the record ``prior`` survive a re-run of chunks ``again`` with
    reviewer ``who``? A chunk that is not re-run stays; a finding numbered in an earlier cut
    (a delta carried it) stays too (`_in_rerun_cut`), whatever its reviewer, because a re-run
    of THIS cut's chunk does not cover it -- such a finding is settled by triage or a full
    re-review, not by a --chunk re-run; and a RE-RUN chunk's finding is replaced only when the
    SAME reviewer raised it. A peer reviewer's finding of that chunk is the other reviewer's
    verdict, kept -- dropping it would be a false pass route (bug B-chunk-rerun-drops-peer-
    findings). A finding that names NO reviewer (an old record) is kept too: it cannot be
    attributed, and dropping an unattributed finding is the same false pass."""
    if int(f.get("chunk", 0)) not in again:
        return True
    if not _in_rerun_cut(prior, f):
        return True
    raiser = f.get("reviewer", "")
    if not raiser:
        return True
    return raiser != who


def _stamp_raised_by(res: ReviewResult, findings: list[Finding]) -> None:
    """Name the reviewer on the findings IT raised. The absorbed ``Finding`` carries none, so
    this is where its ``reviewer``/``family`` are set. A finding ``merge_rerun`` carried from
    an earlier record already names its reviewer (or none, an old record: kept unattributed),
    and must NOT be relabelled here."""
    family = (res.family or "").strip().lower()
    for f in findings:
        if not f.reviewer:
            f.reviewer = res.reviewer
            f.family = family


def merge_rerun(prior: dict[str, Any], res: ReviewResult) -> str:
    """Fold a `--chunk` re-review into the evidence of the review it re-runs part of.

    Returns why it cannot ("" when merged). Only into a record of the SAME cut -- the
    same diff, chunk size and reviewer -- because a chunk number means nothing across
    two cuts (bug Bd2332f8f2a: a deterministically truncated chunk forced a 25-40 min
    full re-run, or an out-of-band model call ddflow could not verify). The re-run
    chunks' outcomes replace theirs; every other chunk keeps what it had.
    """
    for key, mine in (
        ("reviewer", res.reviewer),
        ("diff_sha", res.diff_sha),
        ("max_chunk_chars", res.max_chunk_chars),
    ):
        if prior.get(key) != mine:
            return (
                f"the recorded review differs in {key} ({prior.get(key)!r} vs {mine!r}), "
                f"so its chunk numbers are not this diff's: run the full review"
            )
    if "reviewed" not in prior:
        return "the recorded review predates per-chunk evidence: run the full review"
    if isinstance(prior.get("chunk_findings"), B.Unavailable):
        return f"the recorded review's findings are {prior['chunk_findings']}: run the full review"
    again = set(res.requested)
    kept = {int(n) for n in prior["reviewed"]} - again
    res.reviewed = sorted(kept | set(res.reviewed))
    res.chunks_reviewed = len(res.reviewed)
    res.retried = [*carried(prior, again), *res.retried]
    own = res.findings
    _stamp_raised_by(res, own)
    res.findings = sorted(
        [
            Finding(
                severity=f.get("severity", ""),
                title=f.get("title", ""),
                detail=f.get("detail", ""),
                location=f.get("location", ""),
                chunk=int(f.get("chunk", 0)),
                digest=f.get("digest", ""),
                reviewer=f.get("reviewer", ""),
                family=f.get("family", ""),
                malformed=f.get("malformed", ""),
            )
            for f in prior.get("chunk_findings", [])
            if _kept_over_rerun(prior, f, again, res.reviewer)
        ]
        + own,
        key=lambda f: f.chunk,
    )
    res.unreviewed = sorted(
        [u for u in prior.get("unreviewed", []) if int(u.get("chunk", 0)) not in again | kept]
        + res.unreviewed,
        key=lambda u: u["chunk"],
    )
    # Off-contract chunks are among the unreviewed, by the reason `_absorb_chunk` gives
    # them; counted again so the merged coverage does not drop the earlier ones.
    res.chunks_off_contract = sum(
        1 for u in res.unreviewed if u["reason"].startswith((EMPTY, OFF_CONTRACT))
    )
    res.reason = ""
    _settle(res)
    return ""
