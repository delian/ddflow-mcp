"""Load the personal-data detectors and scan what a change adds (PD-commit-scan).

``ddflow/templates/scan/pii_rules.toml`` is the shipped layer; ``<repo>/.ddflow/pii_rules.toml``
adds detectors and allow entries and may only tighten (`core.pii_detect.parse`). Where the text
comes from is an injected callable (`Source`), not a port of its own: the api feeds it from the
existing git port (the staged change, a commit range) or a file read, and the tests from a
fake. Detection is `core.pii_detect`; this module only joins the two and bounds what is reported.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from ..core import pii_detect as P

PACKAGED = Path(__file__).resolve().parent.parent / "templates" / "scan" / "pii_rules.toml"
#: Where a project keeps detectors and allow entries of its own, beside its config.
PROJECT_FILE = ".ddflow/pii_rules.toml"
#: How many findings a report lists before it says how many more there are.
REPORT_MAX = 50

#: A callable giving the text to scan: (path, line number, text) units, or raising
#: OSError/RuntimeError when it cannot be read (the scan is then unavailable, never clean).
Source = Callable[[], Iterable[tuple[str, int, str]]]


def load(repo: Path | str | None = None) -> P.Rules:
    """The rules for ``repo`` (the shipped layer alone when ``repo`` is None or has no file)."""
    texts = [PACKAGED.read_text(encoding="utf-8")]
    if repo is not None:
        own = Path(repo) / PROJECT_FILE
        # Nothing at the path (not even a link) means "no project layer"; anything there must
        # read, or the scan is unavailable -- a broken link or EACCES is never "absent".
        try:
            own.lstat()  # the path itself, a link included
        except FileNotFoundError:
            return P.parse(*texts)
        texts.append(own.read_text(encoding="utf-8"))
    return P.parse(*texts)


@dataclass(frozen=True)
class Report:
    findings: list[P.Finding]
    blocking: list[P.Finding]
    error: str = ""  #: why the scan could not run ("" = it ran)

    @property
    def status(self) -> str:
        if self.error:
            return "unavailable"
        return "blocked" if self.blocking else ("warned" if self.findings else "clean")


def run(source: Source, rules: P.Rules, groups: Iterable[str] = ()) -> Report:
    """Scan ``source`` with ``rules``: a source that cannot be read is an unavailable scan."""
    try:
        units = list(source())
    except (OSError, RuntimeError, UnicodeError) as exc:
        return Report([], [], f"could not read what to scan: {exc}")
    try:
        found = P.scan(units, rules, groups)
    except P.PiiRulesError as exc:  # a detector that misbehaves on real text
        return Report([], [], f"a detector is broken: {exc}")
    return Report(found, P.blocking(found))


def lines(report: Report, limit: int = REPORT_MAX) -> list[str]:
    """The report as text lines, at most ``limit`` findings: path, line, detector, action and
    the MASK only -- never the matched value."""
    if report.error:
        return [f"pii scan: UNAVAILABLE -- {report.error}"]
    out = [
        f"{f.path}:{f.line}  {f.detector}  {f.action}{' (allowed: ' + f.allowed + ')' if f.allowed else ''}"
        f"  {f.masked}"
        for f in report.findings[:limit]
    ]
    if len(report.findings) > limit:
        out.append(f"... and {len(report.findings) - limit} more")
    out.append(
        f"pii scan: {report.status} ({len(report.blocking)} blocking, "
        f"{len(report.findings) - len(report.blocking)} warning or allowed)"
    )
    return out
