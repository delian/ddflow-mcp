"""Docs / command parity (Bf2ffe4a026): every `ddflow <command>` the shipped docs and help topics
name is a command the CLI knows.

`ddflow schedule` was documented and assumed by about 40 queue tasks while the parser was never
mounted ("'schedule' is not a command"). This reads the README, the guide, the help topics and
the driver templates, takes the command word after `ddflow` (global options skipped) from every
inline code span and fenced line that STARTS with `ddflow `, and holds it against the real
parser. The words still unknown are a ratchet (`tests/guard_baselines/docs_unknown_commands`):
a new one fails, a fixed one must be removed from it."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from ddflow.surfaces import cli

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "guard_baselines" / "docs_unknown_commands"

#: What ships: the docs a user reads and the texts an agent is served.
SOURCES = (
    ("README.md",),
    ("docs/guide", "*.md"),
    ("ddflow/templates/prompts", "**/*.md"),
    ("ddflow/templates/drivers", "**/*.md"),
)
INLINE = re.compile(r"`(ddflow\s[^`\n]*)`")
FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
#: `ddflow [--opt [value]]... <word>`; a word followed by `/` is a path in prose, not a command.
COMMAND = re.compile(
    r"(?<![\w./-])ddflow\s+((?:--?[a-z][\w-]*(?:[ =][^\s`-][^\s`]*)?\s+)*)([a-z][a-z0-9-]*)(?![\w/-])"
)


def _files() -> list[Path]:
    out: list[Path] = []
    for src in SOURCES:
        base = ROOT / src[0]
        out += [base] if len(src) == 1 else sorted(base.glob(src[1]))
    return [f for f in out if f.is_file()]


def _lines(text: str) -> list[str]:
    lines = []
    for block in FENCE.findall(text):
        for raw in block.splitlines():
            line = re.sub(r"^\s*(\$\s*)?", "", raw)
            if line.startswith("ddflow "):
                lines.append(line)
    lines += INLINE.findall(FENCE.sub("", text))
    return lines


def _named() -> dict[str, set[str]]:
    """Command word -> the files that name it."""
    found: dict[str, set[str]] = {}
    for f in _files():
        for line in _lines(f.read_text(encoding="utf-8")):
            for m in COMMAND.finditer(line):
                found.setdefault(m.group(2), set()).add(str(f.relative_to(ROOT)))
    return found


def _commands() -> set[str]:
    p = cli.build_parser()
    sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
    return set(sub.choices)


def _baseline() -> dict[str, str]:
    rows = {}
    for line in BASELINE.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            word, _, why = line.partition("  ")
            rows[word.strip()] = why.strip()
    return rows


def test_every_command_the_docs_name_exists():
    known, allowed = _commands(), _baseline()
    unknown = {w: sorted(fs) for w, fs in _named().items() if w not in known and w not in allowed}
    assert not unknown, (
        "the shipped docs name `ddflow <word>` for words that are not commands: fix the doc or "
        f"build the command: {unknown}"
    )


def test_a_word_that_became_a_command_leaves_the_baseline():
    stale = sorted(w for w in _baseline() if w in _commands() or w not in _named())
    assert not stale, (
        f"delete from {BASELINE.name}: now a command, or no longer in the docs: {stale}"
    )


def test_schedule_and_its_alias_are_commands():
    """The command the defect was about: it and `jobs` (D-scheduler-answers) are mounted."""
    assert {"schedule", "jobs"} <= _commands()


def test_the_scan_sees_a_command_the_docs_do_name():
    """The reader is not blind: `ddflow task` is named, found and known."""
    named = _named()
    assert "task" in named and "task" in _commands()
