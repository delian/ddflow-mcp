"""The durable output log of a ci run (B70792e9e7e).

A ci run keeps the whole output of its command only in memory: what survived it was the last
`[ci].tail_chars` characters, and the scratch tree it ran in is deleted, so the step of a
multi-step command that failed first left no trace. `keep` writes the COMPLETE output, redacted
and bounded by `[ci].log_max_bytes`, through the gate run-log writer (one writer, one pruning
rule: the newest `KEEP_RUN_LOGS` per item and kind) and returns its path relative to the repo.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters.textcut import clip
from ...config import Config
from ...config_sections.ci import CI_LOG_BYTES_RANGE, CI_TAIL_CHARS_RANGE
from ...infra import fsio
from ..gates.runner import run_log_writer
from ..redact_report import redactor

#: The run-log "gate" names the ci logs go under (`.ddflow/runs/<subject>/<KIND>-<time>-<pid>.log`).
RUN_KIND = "ci-output"
MERGE_KIND = "ci-merge-output"
#: The directory of a run that belongs to no item (a bare sha, the after-merge check).
NO_ITEM = "_ci"


def wanted(cfg: Config, ok: bool, output: str) -> bool:
    """Whether `[ci].keep_log` keeps the output of a run that ended ``ok`` (passed) or not."""
    if not output:
        return False
    mode = cfg.ci.keep_log
    return mode == "always" or (mode == "failed" and not ok)


def prepare(text: str, cfg: Config) -> str:
    """``text`` redacted like the other logs, then bounded to `[ci].log_max_bytes`: past it the
    first and the last half are kept, with a line between them saying what was left out."""
    clean = redactor("log", cfg).text(text).text
    lo, hi = CI_LOG_BYTES_RANGE
    limit = min(hi, max(lo, int(cfg.ci.log_max_bytes)))
    size = len(clean.encode("utf-8"))
    if size <= limit:
        return clean
    # The line between the halves counts against the bound: with the widest number it can hold.
    gap = _gap(size, limit)
    half = (limit - len(gap.encode("utf-8"))) // 2
    head = clip(clean, half, unit="bytes", rstrip=False)
    tail = clip(clean, half, unit="bytes", side="tail")
    left_out = size - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
    return f"{head}{_gap(left_out, limit)}{tail}"


def _gap(left_out: int, limit: int) -> str:
    return f"\n[... {left_out} bytes omitted: [ci].log_max_bytes = {limit} ...]\n"


def tail_of(output: str, cfg: Config) -> str:
    """The end of ``output`` that is printed and recorded: `[ci].tail_chars` characters."""
    lo, hi = CI_TAIL_CHARS_RANGE
    return output[-min(hi, max(lo, int(cfg.ci.tail_chars))) :]


def keep(
    repo: Path,
    cfg: Config,
    output: str,
    *,
    subject: str = "",
    kind: str = RUN_KIND,
    to: Path | None = None,
) -> str:
    """Write ``output`` (prepared) and return where, relative to ``repo``: "" when it could not
    be written (a log that cannot be kept never changes the run's verdict). ``to`` names the
    file (the merge queue's own, per entry); else the gate run-log writer picks it."""
    text = prepare(output, cfg)
    try:
        if to is not None:
            to.parent.mkdir(parents=True, exist_ok=True)
            fsio.atomic_write(to, text, fsync=False)
            return _relative(repo, to)
        return run_log_writer(Path(repo), subject or NO_ITEM, kind)(text)
    except (OSError, ValueError):
        return ""


def _relative(repo: Path, path: Path) -> str:
    try:
        return path.relative_to(repo).as_posix()
    except ValueError:
        return str(path)


def newest(repo: Path, subject: str = "", *, limit: int = 5) -> list[dict]:
    """The newest kept logs of ``subject`` (an item id; default the no-item directory), newest
    first: ``{"path", "bytes"}``, path relative to ``repo``."""
    where = Path(repo) / ".ddflow" / "runs" / (subject or NO_ITEM)
    if not where.is_dir():
        return []
    found = sorted(
        (q for q in where.glob("ci-*output-*.log")),
        key=lambda q: q.name.split("-output-", 1)[1],
        reverse=True,
    )
    return [{"path": _relative(Path(repo), q), "bytes": q.stat().st_size} for q in found[:limit]]
