"""Per-test and per-file durations of test runs (SEG-durations-record).

A run's junit report is folded into ``.ddflow/local/durations.json``::

    {"schema": "durations@1", "run": 12,
     "tests": {"tests.test_a.test_one": {"s": [1.5, 1.4], "at": 12}},
     "files": {"tests/test_a.py": {"s": [2.75], "t": [0.0], "at": 12}}}

``s`` holds the newest ``[suites].durations_keep`` runs' seconds (a parametrized test is one id:
its cases add up within a run); ``at`` is the run counter of the last measurement, so a file over
``[suites].durations_max_mb`` drops the longest unmeasured first. ``t`` holds, beside each sample,
the share of the run in which the lanes together were out of their CPU quota (null, or no ``t``: not
known): a throttled run takes several times as long (B769cac51b6), so :func:`usable` judges by the
others, they are the first to go when a row is full, and ``out`` counts the ones that went. A
file's row also has ``landed``: the version of the file the project has (``of``, `version_of`) and
the runs of it since it landed there, which :func:`cost` judges by, with the figure ``held`` until
they are enough. A report that is missing or unreadable
records ``unavailable`` and leaves the store untouched: a missing time is never a zero.

The ``ci`` run wraps itself in :func:`capturing`; each test stage asks :func:`stage_env` for the
environment that makes its pytest write a junit report, and leaving the block folds them all. A
branch's own ddflow, which may not write the project, hands them on (`durations_handoff`).
"""

from __future__ import annotations

import contextlib
import json
import shlex
import statistics
import sys
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ddflow.adapters import git as G
from ddflow.adapters.digest import content_digest
from ddflow.adapters.env import DEFAULT as ENV
from ddflow.infra import fsio, hostprobe
from ddflow.services import durations_handoff as HO
from ddflow.services.perf import testtimes
from ddflow.services.testrunner.testfiles import is_test_file

NAME = "durations.json"
SCHEMA = "durations@1"
_MB = 1024 * 1024
#: Unthrottled runs since a version of a test file landed before they alone say what it costs.
ENOUGH_RUNS = 3
_ERRORS = (OSError, ValueError, SyntaxError)  # ElementTree.ParseError is a SyntaxError


@dataclass(frozen=True)
class Cost:
    """What a test file costs, by which samples."""

    seconds: float | None
    by: Usable
    #: too few usable runs since this version landed: those of all versions decided
    older: bool = False


def cost(row: Any, version: str, cut: float) -> Cost:
    """The cost of the file whose content is ``version`` (Bfin0durmix; operator, Q91edc60318): the
    median of the unthrottled runs since that version landed in the project, once there are
    `ENOUGH_RUNS`. Until then the figure at the last run stands, and a dearer one, of a run or of
    all versions together, counts at once. So nothing but that many runs brings a cost
    down: not an edit, a lucky run, a throttled one, nor what was timed before the file landed or
    went back to an earlier version."""
    everyone = usable(row, cut)
    if not everyone.seconds:
        return Cost(None, everyone)
    old = statistics.median(everyone.seconds)
    landed = row.get("landed") or {}
    mine = usable(landed, cut)
    good = [] if mine.only_throttled else mine.seconds
    here = landed.get("of") == version
    if len(good) < ENOUGH_RUNS:
        return Cost(max(old, landed.get("held", old), *good), everyone, older=True)
    own = statistics.median(good)
    return Cost(own, mine) if here else Cost(max(old, own), everyone, older=True)


def version_of(content: bytes) -> str:
    """The name of a test file's content."""
    return content_digest(content, length=16)


def version_at(tree: Path | str, file: str) -> str:
    """The version of ``file`` in ``tree``; "" when it cannot be read."""
    try:
        return version_of((Path(tree) / file).read_bytes())
    except OSError:
        return ""


def _versions(tree: Path) -> dict[str, str]:
    """Each test file of ``tree`` and its version; {} when git cannot list them."""
    try:
        files = G.files(tree, "tracked", pathspec=("*.py",)) or []
    except (OSError, G.GitError):
        return {}
    named = {f: version_at(tree, f) for f in files if is_test_file(f)}
    return {f: v for f, v in named.items() if v}


def path(repo: Path | str) -> Path:
    return Path(repo) / ".ddflow" / "local" / NAME


def _empty() -> dict[str, Any]:
    return {"schema": SCHEMA, "run": 0, "tests": {}, "files": {}}


def _clean_rows(rows: dict[str, Any]) -> dict[str, Any]:
    """Only the well-formed rows: a list of numbers and a counter. A bad row is dropped, and so
    are the runs since the file landed when they are bad."""
    out: dict[str, Any] = {}
    for key, row in rows.items():
        samples = row.get("s") if isinstance(row, dict) else None
        if isinstance(samples, list) and all(
            isinstance(x, int | float) and not isinstance(x, bool) for x in samples
        ):
            at = row.get("at")
            out[str(key)] = {
                "s": samples,
                "at": at if isinstance(at, int) and not isinstance(at, bool) else 0,
                **_clean_marks(row, len(samples)),
            }
            landed = row.get("landed")
            if isinstance(landed, dict) and isinstance(of := landed.get("of"), str):
                if clean := _clean_rows({of: landed}):
                    held = landed.get("held")
                    number = isinstance(held, int | float) and not isinstance(held, bool)
                    held = {"held": held} if number else {}
                    out[str(key)]["landed"] = {"of": of, **clean[of], **held}
    return out


def _clean_marks(row: dict[str, Any], samples: int) -> dict[str, Any]:
    """The row's throttled shares and its count of dropped samples, when they are well formed. Marks
    that do not fit the samples (an older ddflow added one) could name the wrong run: none is kept."""
    marks, gone = row.get("t"), row.get("out")
    if not isinstance(marks, list) or len(marks) != samples:
        return {}
    if any(
        m is not None and (isinstance(m, bool) or not isinstance(m, int | float)) for m in marks
    ):
        return {}
    counted = isinstance(gone, int) and not isinstance(gone, bool) and gone > 0
    return {"t": marks, **({"out": gone} if counted else {})}


def _throttled(mark: float | None, cut: float) -> bool:
    """Whether a share says how busy the host was rather than what a test costs: it reaches ``cut``
    (`[ci].guard_throttled_from`; 0 = never)."""
    return mark is not None and 0 < cut <= mark


@dataclass(frozen=True)
class Usable:
    """The samples of a row to judge a cost by, and what was set aside for them."""

    seconds: list[float]
    #: throttled samples not among them, the ones already dropped from the store included
    left_out: int = 0
    #: samples set aside because nothing says whether their run was throttled
    unmarked: int = 0
    #: every sample was throttled: they count, for want of a better one
    only_throttled: bool = False


def usable(row: Any, cut: float) -> Usable:
    """The samples of ``row`` known to be unthrottled; without one, those nobody marked (a host with
    no quota, an older ddflow); without either, the throttled ones: a measured test always has a cost.
    What is set aside is counted. ``cut`` is `[ci].guard_throttled_from`."""
    samples = row.get("s") if isinstance(row, dict) else None
    if not samples:
        return Usable([])
    pairs = list(zip(samples, row.get("t") or [None] * len(samples), strict=True))
    gone = row.get("out", 0)
    good = [s for s, m in pairs if m is not None and not _throttled(m, cut)]
    unmarked = [s for s, m in pairs if m is None]
    busy = len(pairs) - len(good) - len(unmarked)
    if good:
        return Usable(good, busy + gone, len(unmarked))
    if unmarked:
        return Usable(unmarked, busy + gone)
    return Usable(samples, gone, only_throttled=True)


def load(repo: Path | str) -> dict[str, Any]:
    """The store, or an empty one when it is absent or corrupt (a bad file or row never blocks a
    run): only well-formed rows survive."""
    try:
        data = json.loads(path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not (isinstance(data, dict) and isinstance(data.get("tests"), dict)):
        return _empty()
    if not isinstance(data.get("files"), dict):
        return _empty()
    run = data.get("run")
    return {
        "schema": SCHEMA,
        "run": run if isinstance(run, int) and not isinstance(run, bool) else 0,
        "tests": _clean_rows(data["tests"]),
        "files": _clean_rows(data["files"]),
    }


def _size(data: dict[str, Any]) -> int:
    return len(json.dumps(data, separators=(",", ":")))


def _trim(data: dict[str, Any], max_bytes: int) -> None:
    """Drop the longest-unmeasured ids and files until the file fits."""
    if _size(data) <= max_bytes:
        return
    rows = [(v.get("at", 0), kind, k) for kind in ("tests", "files") for k, v in data[kind].items()]
    rows.sort()
    for _at, kind, key in rows:
        del data[kind][key]
        if _size(data) <= max_bytes:
            return


def _with_sample(
    row: dict[str, Any], run: int, seconds: float, keep: int, share: float | None, cut: float
) -> dict[str, Any]:
    """``row`` with one more sample. Over ``keep`` the oldest that is not known to be unthrottled
    goes first, so a busy day cannot push out the good ones; with only good ones, the oldest."""
    marks = [*(row.get("t") or [None] * len(row["s"])), None if share is None else round(share, 4)]
    kept = list(zip([*map(float, row["s"]), round(seconds, 4)], marks, strict=True))
    gone = row.get("out", 0)
    while len(kept) > keep:
        doubtful = [i for i, (_, m) in enumerate(kept) if m is None or _throttled(m, cut)]
        gone += _throttled(kept.pop(doubtful[0] if doubtful else 0)[1], cut)
    got: dict[str, Any] = {"s": [s for s, _ in kept], "at": run}
    if any(m is not None for _, m in kept) or gone:
        got |= {"t": [m for _, m in kept], **({"out": gone} if gone else {})}
    return got


def _since_landed(row: dict[str, Any], projects: str, cut: float) -> dict[str, Any]:
    """The runs of ``row`` since the project's file became what it is, ``projects``: none yet when
    it was something else at the last run, though it may have been this before."""
    landed = row.get("landed") or {}
    if landed.get("of") == projects:
        return landed
    return {"of": projects, "s": [], "at": 0, **_held(row, projects, cut)}


def _held(row: dict[str, Any], projects: str, cut: float) -> dict[str, float]:
    """The figure that stands until enough runs bring it down; throttled runs alone are none."""
    stood = cost(row, projects, cut)
    return {} if stood.seconds is None or stood.by.only_throttled else {"held": stood.seconds}


def record_cases(
    repo: Path | str,
    cases: list[testtimes.TestCase],
    *,
    cfg: Any,
    throttled: float | None = None,
    versions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Fold one run's cases in; ``throttled`` is the run's throttled share (None: not known) and
    ``versions`` names the version of each test file it timed, as far as that is known."""
    versions = versions or {}
    timed = [c for c in cases if c.duration_s is not None]
    if not timed:
        return {"status": "unavailable", "reason": "the report carried no test times"}
    if HO.needed(repo):
        by_test: dict[tuple[str, str], float] = defaultdict(float)
        for c in timed:
            by_test[c.file, c.test_id] += c.duration_s
        return HO.leave(by_test, throttled, versions)
    per_test: dict[str, float] = defaultdict(float)
    per_file: dict[str, float] = defaultdict(float)
    for c in timed:
        per_test[c.test_id] += c.duration_s
        per_file[c.file] += c.duration_s
    cut = float(cfg.ci.guard_throttled_from)
    keep, max_bytes = int(cfg.suites.durations_keep), int(float(cfg.suites.durations_max_mb) * _MB)
    target = path(repo)
    target.parent.mkdir(parents=True, exist_ok=True)
    with fsio.file_lock(target.with_suffix(".lock"), 10.0):
        data = load(repo)
        data["run"] = int(data.get("run", 0)) + 1
        new: dict[str, Any] = {"s": []}
        sample = (keep, throttled, cut)
        for key, seconds in per_test.items():
            row = data["tests"].get(key, new)
            data["tests"][key] = _with_sample(row, data["run"], seconds, *sample)
        for key, seconds in per_file.items():
            row = data["files"].get(key, new)
            landed = _since_landed(row, projects := version_at(repo, key), cut)
            if versions.get(key, projects) == projects:  # a run that names none may be of this one
                own = (max(keep, ENOUGH_RUNS), throttled, cut)
                landed = landed | _with_sample(landed, data["run"], seconds, *own)
            data["files"][key] = _with_sample(row, data["run"], seconds, *sample)
            data["files"][key]["landed"] = landed
            landed |= _held(data["files"][key], projects, cut)
        _trim(data, max_bytes)
        fsio.replace_text(target, json.dumps(data, separators=(",", ":")), fsync=False)
    return {"status": "recorded", "tests": len(per_test), "files": len(per_file)}


def record_junit(
    repo: Path | str,
    xml: str | list[str],
    *,
    gate: str,
    cfg: Any,
    throttled: float | None = None,
    versions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Fold junit reports (one text, or one per test stage) in. ``gate`` names the series for the
    caller's evidence. A report that does not parse counts in ``reports_missing``; with none
    readable the status is ``unavailable`` and the store is untouched."""
    if not cfg.suites.record_durations:
        return {"status": "off", "gate": gate}
    texts = [xml] if isinstance(xml, str) else xml
    cases: list[testtimes.TestCase] = []
    missing = 0
    for text in texts:
        try:
            cases += testtimes.parse_junit(text)
        except _ERRORS:
            missing += 1  # e.g. the hooks stage runs no pytest: expected, but said
    if not cases:
        return {"status": "unavailable", "reason": "no readable junit report", "gate": gate}
    try:
        got = record_cases(repo, cases, cfg=cfg, throttled=throttled, versions=versions)
    except (*_ERRORS, fsio.LockTimeout) as exc:
        return {"status": "unavailable", "reason": f"not recorded: {exc}", "gate": gate}
    return {**got, "gate": gate, "reports_missing": missing}


def _throttle_counts() -> dict[str, tuple[int, int]]:
    return hostprobe.HostProbe().throttle_counts()


def offer(folder: Path) -> dict[str, str]:
    """The environment that tells a branch's `ci` run, in a gate, where to leave its times."""
    return {HO.ENV_VAR: str(folder / HO.ENV_VAR)}


def taken(folder: Path, cwd: Path, cfg: Any, elapsed_s: float) -> dict[str, str]:
    """Evidence of what the gate's command left there and :func:`offer` named, once folded in."""
    said = HO.collect(
        folder / HO.ENV_VAR, cwd, cfg, elapsed_s=elapsed_s, record=record_cases, version=version_at
    )
    return {"durations": said} if said else {}


class Capture:
    """One run's junit reports: a directory, one report path per test stage, and, from when the
    first stage asked for one, how often the CPU quota had run out and the versions of the files."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.reports: list[Path] = []
        self.quota_before: dict[str, tuple[int, int]] = {}
        self.versions: dict[str, str] = {}
        self.status: dict[str, Any] = {"status": "unavailable", "reason": "no test stage ran"}

    def next_report(self, tree: Path | None = None) -> Path:
        if not self.reports:
            # now: the scratch tree is gone when the reports are folded in
            self.versions = _versions(tree) if tree is not None else {}
            self.quota_before = _throttle_counts()
        report = self.directory / f"junit-{len(self.reports)}.xml"
        self.reports.append(report)
        return report


_CURRENT: ContextVar[Capture | None] = ContextVar("ddflow_durations_capture", default=None)


def stage_env(tree: Path | None = None) -> dict[str, str]:
    """The environment that makes the pytest of one test stage in ``tree`` write a junit report: its
    own ``PYTEST_ADDOPTS`` plus ``--junitxml``. Empty outside :func:`capturing` or with recording
    off."""
    cap = _CURRENT.get()
    if cap is None:
        return {}
    have = ENV.get("PYTEST_ADDOPTS", "") or ""
    return {
        "PYTEST_ADDOPTS": f"{have} --junitxml={shlex.quote(str(cap.next_report(tree)))}".lstrip()
    }


@contextlib.contextmanager
def capturing(repo: Path | str, cfg: Any, *, gate: str) -> Iterator[Capture | None]:
    """Collect the junit reports of the test stages run inside, fold them in on leaving."""
    if not cfg.suites.record_durations:
        yield None
        return
    with fsio.TemporaryDirectory(prefix="ddflow-junit-") as tmp:
        cap = Capture(Path(tmp))
        token = _CURRENT.set(cap)
        try:
            yield cap
        finally:
            _CURRENT.reset(token)
            cap.status = _fold_reports(repo, cap, gate, cfg)
            if cap.reports and str(cap.status.get("reason", "")).startswith("not recorded"):
                sys.stderr.write(f"{gate}: test times {cap.status['reason']}\n")


def _fold_reports(repo: Path | str, cap: Capture, gate: str, cfg: Any) -> dict[str, Any]:
    texts: list[str] = []
    for report in cap.reports:
        with contextlib.suppress(OSError, ValueError):  # not written, or not text
            texts.append(report.read_text(encoding="utf-8"))
    share = hostprobe.throttled_share(cap.quota_before, _throttle_counts()) if cap.reports else None
    got = record_junit(repo, texts, gate=gate, cfg=cfg, throttled=share, versions=cap.versions)
    if share is not None:
        got["throttled_share"] = round(share, 4)
    got["reports_missing"] = len(cap.reports) - len(texts) + got.get("reports_missing", 0)
    return got
