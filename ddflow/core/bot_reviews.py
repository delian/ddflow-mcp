"""Bot reviewers' verdicts, read from their check runs. PURE.

A bot reviewer (Claude Code Review today) posts its findings as a check run whose output
ends in a machine-readable line. Each bot is ONE registry entry -- a name, a ``matches``
test on a check row and a ``parse`` -- so a new bot (CodeRabbit, Copilot, Codex review) is
an entry added with `register`, never an edit to the code that reads the rows.

Defensive by construction (CS-forge-checks-read): the text is written by a bot a PR can
influence, so a parser trusts nothing it cannot check. Claude Code Review's verdict is the
last non-empty line of the output, ``<!-- bughunter-severity: {...} -->`` (the only such
line: two are ambiguous), whose JSON gives
counts of ``normal`` (shown as Important), ``nit`` and ``pre_existing``; a title starting
"Code review not repeated" means earlier Important findings are still open (count
unknown); anything else -- no line, a malformed one, a negative count -- is NO VERDICT,
never zero findings. A check NAMED Claude Code Review but posted by another app (any
workflow can name a check so) is "unverified", never believed. Rows are plain dicts (`CheckRow.as_dict`), so this module needs no
adapter.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

FINDINGS, CLEAN, NO_VERDICT, PENDING = "findings", "clean", "no_verdict", "pending"

Row = Mapping[str, Any]


@dataclass(frozen=True)
class BotVerdict:
    bot: str
    state: str  # findings | clean | no_verdict | pending | a bot's own word
    important: int | None = None  # None: not known (no verdict, or a count the bot withheld)
    nits: int = 0
    pre_existing: int = 0
    note: str = ""

    def line(self) -> str:
        """The one line a person reads, e.g. 'Claude Code Review: 2 Important open'."""
        if self.state == FINDINGS:
            n = "" if self.important is None else f"{self.important} "
            return f"{self.bot}: {n}Important open" + (f" ({self.note})" if self.note else "")
        if self.state == CLEAN:
            return f"{self.bot}: no Important findings" + (
                f", {self.nits} nit(s)" if self.nits else ""
            )
        if self.state == PENDING:
            return f"{self.bot}: still running"
        if self.state == NO_VERDICT:
            return f"{self.bot}: no verdict" + (f" ({self.note})" if self.note else "")
        return f"{self.bot}: {self.state}" + (f" ({self.note})" if self.note else "")

    def as_dict(self) -> dict[str, Any]:
        return {
            "bot": self.bot,
            "state": self.state,
            "important": self.important,
            "nits": self.nits,
            "pre_existing": self.pre_existing,
            "note": self.note,
            "line": self.line(),
        }


Matches = Callable[[Row], bool]
#: A parser gets the row and the app slugs the project believes (`[flow].pr_review_apps`).
Parse = Callable[[Row, frozenset[str]], BotVerdict]
_REGISTRY: dict[str, tuple[Matches, Parse]] = {}


def register(name: str, matches: Matches, parse: Parse) -> None:
    """Add (or replace) the parser named ``name``."""
    _REGISTRY[name] = (matches, parse)


def unregister(name: str) -> None:
    _REGISTRY.pop(name, None)


def verdicts(rows: Iterable[Row], trusted: Iterable[str] = ("claude",)) -> list[BotVerdict]:
    """One verdict per row a registered parser claims (the first that matches);
    ``trusted`` are the app slugs whose bot checks are believed."""
    apps = frozenset(a.strip() for a in trusted if a.strip())
    out = []
    for row in rows:
        for matches, parse in _REGISTRY.values():
            if matches(row):
                out.append(parse(row, apps))
                break
    return out


# -- Claude Code Review ----------------------------------------------------------------------

CLAUDE_REVIEW = "Claude Code Review"
#: Anyone with a workflow token can post a check run NAMED "Claude Code Review"; only one
#: from an app the project believes (`[flow].pr_review_apps`, default ["claude"]) carries a
#: verdict. Any other is UNVERIFIED.
UNVERIFIED = "unverified"
_SEVERITY = re.compile(r"^<!--\s*bughunter-severity:\s*(\{.*\})\s*-->$")
_MARKER = "bughunter-severity"
_NOT_REPEATED = "code review not repeated"


def _count(value: Any) -> int | None:
    ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if ok else None


def _claude_matches(row: Row) -> bool:
    return CLAUDE_REVIEW.lower() in str(row.get("name") or "").lower()


def _claude_parse(row: Row, trusted: frozenset[str]) -> BotVerdict:
    app = str(row.get("app_login") or "")
    if app not in trusted:
        why = f"posted by {app or 'no app'}, not the Claude app: not believed"
        return BotVerdict(CLAUDE_REVIEW, UNVERIFIED, note=why)
    if row.get("status") and row.get("status") != "completed":
        return BotVerdict(CLAUDE_REVIEW, PENDING)
    if str(row.get("title") or "").strip().lower().startswith(_NOT_REPEATED):
        return BotVerdict(CLAUDE_REVIEW, FINDINGS, None, note="from an earlier review")
    return _severity(str(row.get("text") or ""))


def _severity(text: str) -> BotVerdict:
    """The verdict when the text holds EXACTLY ONE marker line and it is the last non-empty
    line; otherwise NO VERDICT. The output quotes PR content, so two markers (the bot's and
    a quoted or forged one) are ambiguous, and a marker anywhere but last may be quoted:
    either errs to "no verdict", never to a verdict someone else wrote."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    marked = [ln for ln in lines if _MARKER in ln]
    if len(marked) > 1:
        return BotVerdict(CLAUDE_REVIEW, NO_VERDICT, note="more than one severity line")
    found = _SEVERITY.match(lines[-1]) if lines else None
    if not found:
        return BotVerdict(CLAUDE_REVIEW, NO_VERDICT, note="no severity line")
    try:
        counts = json.loads(found.group(1))
    except (ValueError, RecursionError):  # JSONDecodeError is a ValueError; deep nesting recurses
        counts = None
    got = (
        [_count(counts.get(k, 0)) for k in ("normal", "nit", "pre_existing")]
        if isinstance(counts, dict)
        else [None]
    )
    if any(v is None for v in got):
        return BotVerdict(CLAUDE_REVIEW, NO_VERDICT, note="unreadable severity line")
    important, nits, pre = (int(v or 0) for v in got)
    return BotVerdict(CLAUDE_REVIEW, FINDINGS if important else CLEAN, important, nits, pre)


register("claude-code-review", _claude_matches, _claude_parse)
