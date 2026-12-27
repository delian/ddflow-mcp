"""Bug Bac9d773a44: `--json search` and `--json session list` printed no body when refused.

The class: a `--json` command whose refusal path prints only to stderr leaves a machine
reader with empty stdout. Every declared command, run at its refusal path, answers a JSON
body on stdout; `search` and `session list` carry the same envelope as their success."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import _cli_helpers
import pytest
from _cli_helpers import count_starts, run_cli_each

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.surfaces.cli import build_parser

#: Commands that serve or wait forever, or run an external tool for minutes: not a refusal path.
LONG_RUNNING = {("mcp",), ("wait",), ("ci",), ("tests",), ("gate", "run")}
BOGUS = "NOPE-bogus"
#: The commands are asked in this many tests, so that none comes near the time limit of one test.
PARTS = 4


def _leaves(p, path=()):
    subs = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        yield path, p
        return
    for sa in subs:
        seen = set()
        for name, sp in sa.choices.items():
            if id(sp) not in seen:
                seen.add(id(sp))
                yield from _leaves(sp, (*path, name))


def _argv(path, p):
    """The command's words, with a bogus value for every required argument."""
    out = list(path)
    for a in p._actions:
        if not a.required or isinstance(a, argparse._HelpAction):
            continue
        if a.option_strings:
            out.append(a.option_strings[0])
            if a.nargs != 0:
                out.append((a.choices and next(iter(a.choices))) or BOGUS)
        else:
            out.append((a.choices and next(iter(a.choices))) or BOGUS)
    return out


LEAVES = [(path, _argv(path, p)) for path, p in _leaves(build_parser()) if path not in LONG_RUNNING]


@pytest.mark.parametrize("part", range(PARTS))
def test_every_command_prints_a_json_body_when_refused(repo, monkeypatch, part):
    run_cli(repo, "init")
    leaves = LEAVES[part::PARTS]
    # One process for all of them: a start each, eight at a time in every xdist worker, passed its
    # 60 s on a busy host and read as a missing body (Bc6f3d0779d).
    # A command that blocks or kills the process is the last one named in the failure.
    starts = count_starts(monkeypatch)
    results = run_cli_each(repo, [["--json", *argv] for _path, argv in leaves])
    assert len(starts) == 1
    bad = []
    for (_path, argv), (code, out, err) in zip(leaves, results, strict=True):
        if code == 0 and not out.strip():
            continue  # a command with nothing to say on success
        if err.lstrip().startswith("usage:"):
            continue  # the parser refused the line, before any command ran
        try:
            json.loads(out)
        except ValueError:
            if code != 0 or out.strip():
                bad.append(f"{' '.join(argv)}: rc={code} stdout={out[:60]!r}")
    assert not bad, "no JSON body on:\n" + "\n".join(bad)


@pytest.mark.parametrize("blocks", [False, True], ids=("ends the process", "blocks"))
def test_a_command_that_never_answers_is_named(repo, monkeypatch, blocks):
    """The commands share a process, so the one that kills or blocks it must be told apart."""
    real = "from ddflow.surfaces.startup import main"
    child = "import os\ndef main(argv):\n    if argv[-1] == 'second': os._exit(7)"
    assert real in _cli_helpers._EACH
    monkeypatch.setattr(_cli_helpers, "_EACH", _cli_helpers._EACH.replace(real, child))
    run = subprocess.run

    def cut_off(cmd, **kw):  # what `run` raises at its limit, without waiting for one
        p = run(cmd, **kw)
        raise subprocess.TimeoutExpired(cmd, kw["timeout"], p.stdout, p.stderr)

    if blocks:
        monkeypatch.setattr(subprocess, "run", cut_off)
    with pytest.raises(AssertionError, match="did not finish" if blocks else "exit 7") as told:
        run_cli_each(repo, [["first"], ["second"], ["third"]])
    assert re.findall(r"started: --repo \S+ (\w+)", str(told.value)) == ["first", "second"]


@pytest.mark.parametrize(
    ("argv", "kind"),
    [
        (("search", "x", "--source", "bogus"), "search"),
        (("session", "list", "--state", "bogus"), "session"),
    ],
)
def test_refused_search_and_session_list_keep_the_list_envelope(repo, argv, kind):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "--json", *argv)
    assert code == 3, err
    body = json.loads(out)
    assert body["record_kind"] == kind and body["rows"] == [] and body["total"] == 0
    assert body["reason"] and body["reason"] in err
    assert body["schema"].startswith("list@")


def test_the_remembered_streams_is_still_the_real_stream():
    """A proxy that lost `isatty`/`fileno` would break colour and `subprocess(stderr=...)`."""
    from ddflow.surfaces.render import remembered_streams

    real = sys.stderr
    with remembered_streams() as (_out, tee):
        assert sys.stderr.isatty() == real.isatty()
        assert sys.stderr.encoding == real.encoding
        print("said", file=sys.stderr)
    assert sys.stderr is real
    assert "said" in tee.text


def test_no_fallback_body_after_a_command_that_printed_text(repo):
    """A command's stdout is one document: the fallback body is appended only when nothing
    reached stdout, so a body is never followed by a second one."""
    run_cli(repo, "init")
    code, out, _err = run_cli(repo, "--json", "reviewers", "list")
    assert code == 2
    assert json.loads(out)["message"].startswith("No reviewers configured")


@pytest.mark.parametrize(
    "argv",
    [
        ("show",),  # a required argument is missing
        ("complete",),  # a required argument is missing
        ("nosuchcommand",),  # the command word does not exist
        ("ci", "--item", "X"),  # a flag the command does not take
    ],
    ids=("missing-required-arg", "missing-required-arg-complete", "nosuchcommand", "unknown-flag"),
)
def test_a_json_usage_error_still_answers_a_body(repo, argv):
    """B831b6afddc: a --json usage error exits 2 with usage on stderr and nothing on stdout,
    because argparse exits inside parse_args before the remembered_streams/refusal fallback. A
    front end then reads an empty body, so the parser's own exit must answer one."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "--json", *argv)
    assert code == 2, err
    # An unknown command word is answered with the nearest-command hint first (UX-typo-first),
    # not the usage block; every other usage error still prints the usage block.
    first = "ddflow: 'nosuchcommand' is not a command" if argv == ("nosuchcommand",) else "usage:"
    assert err.lstrip().startswith(first), err
    body = json.loads(out)  # raises on an empty body
    assert body == {"refusal": {"reason": "usage error", "outcome": "nothing", "exit": 2}}, body


def test_json_help_and_version_do_not_get_a_usage_body_appended(repo):
    """The usage-error body of B831b6afddc fires only on exit 2: --help / --version exit 0
    with their own output already written, and appending a `{"refusal": ...}` behind it would
    make stdout two documents."""
    run_cli(repo, "init")
    code, out, _err = run_cli(repo, "--json", "--help")
    assert code == 0 and "usage:" in out and '"refusal"' not in out
    code, out, _err = run_cli(repo, "--json", "--version")
    assert code == 0 and '"refusal"' not in out


@pytest.mark.parametrize(
    "argv",
    [
        ("reviewers", "presets"),
        ("reviewers", "list"),
        ("reviewers", "detect"),
        ("reviewers", "test", "nope"),
        ("replay",),
        ("hooks", "session-start"),
        ("adopt", "--agents", "claude"),
    ],
)
def test_text_commands_print_exactly_one_json_document(repo, argv):
    """Bug B23076098cb: `adopt` printed two documents, and `reviewers`, `replay` and
    `hooks session-start` printed text under --json."""
    run_cli(repo, "init")
    _code, out, _err = run_cli(repo, "--json", *argv)
    body = json.loads(out)  # raises on text, on two documents, or on nothing
    # The command's own payload, not the generic fallback body the CLI adds when a run
    # printed nothing: the fallback is `{"refusal": ...}` alone.
    assert set(body) - {"schema", "refusal"}, body
