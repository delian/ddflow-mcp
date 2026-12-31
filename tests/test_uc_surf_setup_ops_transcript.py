"""The CLI transcript (exit code, stdout, stderr) of the commands the setup/operations
family of the executor slice moves (B-uc-surf-setup-ops): export, ci, bisect, verify, review,
reviewers, workflow, cleanup, cadence, import, external, pins, tests, precommit, onboard,
upgrade, config, prompts, help, adopt, hooks status and init, in one scripted session over a
fresh adopted repository.

The expected transcript (`test_uc_surf_setup_ops_transcript.json`) was recorded from the code
BEFORE the slice. It is re-recorded only on purpose, by `ddflow pins regenerate` (which sets
DDFLOW_UPDATE_GOLDEN=1): the entries that differ are replaced and every other entry is kept
byte for byte, so the diff is exactly the commands whose output changed. Only what differs
between runs is normalised: the repository and package paths, the home directory,
timestamps, short hashes and durations."""

from __future__ import annotations

import contextlib
import getpass
import io
import itertools
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from _cli_helpers import one_parser

import ddflow
from ddflow.infra import hostinfo
from ddflow.surfaces import cli
from tests.pin_norm import rerecord, stable
from tests.sandbox import assert_sandboxed, scrub_git_env

SCRIPT: tuple[tuple[str, ...], ...] = (
# setup of the sandbox
    ("init",), ("phase","add","P1","--title","Phase one"),
    ("task","add","T1","--phase","P1","--title","First task"),
    ("task","add","T2","--phase","P1","--title","Second task","--needs","T1"),
    # export family
    ("export",), ("--json","export"), ("export","changelog"), ("--json","export","changelog"),
    ("export","nosuch"), ("--json","export","nosuch"), ("export","--all"), ("export","validate"),
    ("--json","export","validate"), ("export","validate","changelog"), ("export","enable","changelog"),
    ("export","enable","changelog","--path","CL.md","--mode","whole"),
    ("export","changelog","--diff"), ("export","changelog","--check"), ("export","changelog","--update","--yes"),
    ("export","changelog","--check"), ("export","disable","changelog"), ("export","ack"), ("--json","export","ack"),
    ("export","eject","changelog"),
    ("export","changelog","--diff","--check"), ("export","--out","X.md"),
    # ci
    ("ci",), ("--json","ci"), ("ci","status"), ("ci","record"), ("ci","record","--result","passed","--stage","gate"),
    ("--json","ci","record","--result","failed","--stage","merge"), ("ci","record","--result","passed","--stage","nosuch"),
    ("ci","run"), ("--json","ci","run"), ("ci","run","--command","true","--ref","HEAD"),
    # bisect
    ("bisect","tests/test_a.py::t","--cmd","true"), ("--json","bisect","tests/test_a.py::t","--cmd","true"),
    ("bisect","x","--cmd","true","--candidates","nosuch.py"),
    # verify
    ("verify",), ("verify","T1"), ("--json","verify","T1"), ("verify","nosuch"), ("verify","--all"), ("--json","verify","--all"),
    ("verify","--phase","P1"), ("verify","--phase","nosuch"), ("verify","T1","--all"), ("verify","--reopen"),
    ("verify","T1","--pack"), ("verify","T1","--pack","--judge"), ("verify","--pack"),
    # review
    ("review",), ("review","T1"), ("--json","review","T1"), ("review","nosuch"), ("review","triage","T1"),
    ("review","triage","T1","--gate","critic","--finding","1","--refuted"),
    ("review","triage","T1","--gate","critic","--finding","1","--refuted","--probe","`pytest -k probe` ran it: p","--reason","r"),
    ("review","T1","--gate","nosuch"),
    # reviewers
    ("reviewers",), ("reviewers","list"), ("--json","reviewers","list"), ("reviewers","presets"), ("--json","reviewers","presets"),
    ("reviewers","add"), ("reviewers","add","nosuchpreset"), ("reviewers","approve"),
    ("--json","reviewers","approve"), ("reviewers","approve","nosuch"),
    # workflow
    ("workflow",), ("--json","workflow"), ("workflow","state"), ("--json","workflow","state"),
    ("workflow","pipeline","task","implement,unit_tests,merge"), ("workflow","pipeline","task","implement,unit_tests,merge","--dry-run"),
    ("--json","workflow","pipeline","task","implement,merge"), ("workflow","pipeline","nosuch","a"),
    ("workflow","gate","g1","--command","true","--into","task"), ("workflow","gate","g1","--command","true","--dry-run"),
    # an agent may not set a command (B582940d122): g1 becomes a prompt gate for the drops below
    ("workflow","gate","g1","--prompt","p","--into","task"),
    ("workflow","gate","g2"), ("--json","workflow","gate","g2","--prompt","p"), ("workflow","gate","bad id","--command","x"),
    ("workflow","gate","g3","--into","task"), ("workflow","gate","g1","--after","nosuch","--into","task"),
    ("workflow","drop","g1"), ("workflow","drop","g1","--dry-run"), ("--json","workflow","drop","g1"), ("workflow","drop","nosuch"),
    ("workflow","drop","g1"), ("workflow",),
    # operations
    ("cleanup",), ("--json","cleanup"), ("cleanup","--apply"), ("cadence",), ("--json","cadence"), ("cadence","--ran","nosuch"),
    ("cadence","--ran","architecture","--note","n"), ("import",), ("--json","import"), ("import","--verify"), ("--json","import","--verify"),
    ("import","--apply"), ("import","--max-tasks","1"), ("external","sync"), ("--json","external","sync"),
    ("pins","AGENTS.md"), ("--json","pins","AGENTS.md"), ("pins","nosuch.md"), ("tests",), ("--json","tests"), ("tests","--item","T1"),
    ("tests","--item","nosuch"), ("precommit",), ("--json","precommit"), ("precommit","--write"), ("precommit","--write"),
    # onboard
    ("onboard",), ("--json","onboard"), ("onboard","status"), ("onboard","preflight"), ("--json","onboard","preflight"),
    ("onboard","legacy"), ("onboard","memory"), ("onboard","test-gate"), ("onboard","verify"), ("onboard","preflight","--apply"),
    ("onboard","preflight","--apply","--accept","nosuch"), ("onboard","nosuch"),
    # setup family
    ("upgrade",), ("--json","upgrade"), ("upgrade","--plan"), ("upgrade","--apply"), ("upgrade","--apply","hooks"),
    ("upgrade","--apply","nosuch"), ("upgrade","--confirm","k"), ("upgrade","--confirm","k","--reason","r"), ("upgrade","--restore"),
    ("upgrade","--restore","nosuch"), ("upgrade","--restore","--plan"), ("upgrade","--backup","bogus"), ("upgrade","--snapshot"),
    ("config",), ("--json","config"), ("config","--explain"), ("--json","config","--explain"), ("config","--filter","review"),
    ("config","review.max_rounds"), ("config","review.max_rounds","3","--local"), ("config","--set","review.max_rounds","4"),
    ("config","--set","nosuch.key","1"), ("config","--append-toml","[review]\nmax_rounds = 5\n"), ("config","--append-toml","[nosuch]\nx=1\n"),

    ("prompts",), ("prompts","list"), ("--json","prompts","list"), ("prompts","show","nosuch"), ("prompts","get","nosuch"),
    ("help",), ("help","workflow"), ("help","nosuch"), ("--json","help"), ("adopt","--agents","claude","--refresh-docs"),
    ("adopt","--agents","nosuch"), ("hooks","status"), ("--json","hooks","status"), ("init",),
)  # fmt: skip

EXPECTED = Path(__file__).with_suffix(".json")
PKG = str(Path(ddflow.__file__).resolve().parent)


def _normalise(text: str, repo: Path) -> str:
    text = text.replace(PKG, "<pkg>")
    text = text.replace(str(repo.resolve()), "<repo>").replace(str(repo), "<repo>")
    text = text.replace(str(Path.home()), "<home>")
    text = text.replace(re.sub(r"[/._]", "-", str(repo.resolve())), "<mangled>")
    text = re.sub(r"(?<=-proj-)[0-9a-f]{6}\b", "<h6>", text)
    text = re.sub(r"\d{4}-\d\d-\d\d[T ][\d:.+Z-]+", "<time>", text)
    # `ddflow cadence` names an unproven phase by its creation day: that is today's date
    # on every run, so the pin must not hold it.
    text = re.sub(
        r"\(created \d{4}-\d\d-\d\d, review by \d{4}-\d\d-\d\d\)",
        "(created <date>, review by <date>)",
        text,
    )
    # `ddflow cadence` lists a never-run pass's first run with its offset into the first interval: a
    # stable hash of the project's first event time, which is "now" on every run, so the pin must not
    # hold the number (the instant itself is already <time>).
    text = re.sub(r"\(offset [\d.]+ of", "(offset <n> of", text)
    text = re.sub(r"\bQ[0-9a-f]{10}\b", "<ask>", text)  # an approval request id is random
    text = re.sub(
        r"\b[0-9a-f]{10,40}\b", "<hex>", text
    )  # a sha, short or full (ci run prints its run record)
    text = re.sub(r"\b\d+\.\d+s\b", "<secs>", text)
    return re.sub(rf"(?<![\d.]){re.escape(ddflow.__version__)}(?!\.?\d)", "<VERSION>", text)


_EXPORT = ["--json", "export"]


def _sizes_are_true(argv: list[str], out: str) -> None:
    """An export's byte count is the one of its text. The recording cannot hold the number: the text
    names ddflow's version, so a bump to a longer or shorter one changes it
    (B-changelog-recording-follows-version-length)."""
    said = json.loads(out) if argv[:2] == _EXPORT and out.strip() else {}
    found = said.get("results") if isinstance(said, dict) else None
    for one in found if isinstance(found, list) else []:
        if "bytes" in one and not one["truncated"]:
            size = one["bytes"]
            assert type(size) is int and size == len(one["text"].encode()), one


def _sizeless(row: list) -> list:
    """``row`` with the byte counts an export printed masked, every other character as it is. A
    document's own text cannot match: its quotes are escaped there."""
    if row[0][:2] != _EXPORT:
        return row
    return [*row[:2], re.sub(r'"bytes": \d+', '"bytes": <n>', row[2]), *row[3:]]


def _as_recorded(got: list[list], want: list[list]) -> list[list]:
    """``got``; a row that differs from the recorded one of its command by such a count alone is taken
    from there."""
    pairs = itertools.zip_longest(got, want[: len(got)])
    return [w if w and _sizeless(stable(g)) == _sizeless(stable(w)) else g for g, w in pairs]


#: The identity the pin was recorded under, standing in for whoever runs the test and
#: wherever (B-pin-identity-leak): the OS user that `reviewers approve` stamps and the
#: short host name that prefixes an event shard are the machine's, not ddflow's output.
PIN_USER, PIN_HOST = "pinuser", "pinhost"


def _pin_the_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything the transcript reads off the machine, made the same on every machine:
    the user, the host name, and which programs are on PATH.

    `precommit` reports whether `pre-commit` is installed and whether `ddflow` is found
    from here; a developer's box has both, a CI runner neither, and the pin recorded the
    first. Stubs make that explicit instead of accidental."""
    monkeypatch.setattr(getpass, "getuser", lambda: PIN_USER)
    # A full name on purpose: the shard prefix is `short_host()`, its first label.
    monkeypatch.setattr(hostinfo, "hostname", lambda: f"{PIN_HOST}.example.org")
    bin_dir = tmp_path / "pinbin"
    bin_dir.mkdir()
    for name in ("pre-commit", "ddflow"):
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n")  # presence only: no version line to pin
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list]:
    scrub_git_env(monkeypatch)  # before any git command: a stray GIT_DIR must not redirect them
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(repo), "config", k, v], check=True)
    (repo / "README.md").write_text("# p\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    assert_sandboxed(repo, tmp_path)
    monkeypatch.chdir(repo)
    for key in [k for k in __import__("os").environ if k.startswith("DDFLOW_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("DDFLOW_DEDUPE_ON_MATCH", "off")
    monkeypatch.setenv("DDFLOW_RESOURCES_SURFACE_LINE", "false")
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.setenv("NO_COLOR", "1")
    # Nothing of the machine's own user-level state reaches the transcript.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    _pin_the_machine(tmp_path, monkeypatch)
    one_parser(monkeypatch)
    got = []
    for argv in SCRIPT:
        out, err = io.StringIO(), io.StringIO()
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                assert_sandboxed(repo, tmp_path)
                code = cli.main(["--repo", str(repo), "--agent", "tx", *argv])
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        _sizes_are_true(list(argv), out.getvalue())
        got.append(
            [list(argv), code, _normalise(out.getvalue(), repo), _normalise(err.getvalue(), repo)]
        )
    return got


def test_the_setup_and_operations_cli_transcript_is_unchanged(tmp_path, monkeypatch):
    update = bool(os.environ.get("DDFLOW_UPDATE_GOLDEN"))  # before `record` clears DDFLOW_*
    got = record(tmp_path, monkeypatch)
    want = json.loads(EXPECTED.read_text("utf-8"))
    got = _as_recorded(got, want)
    if update:
        merged = rerecord(got, want)
        if merged != want:
            EXPECTED.write_text(json.dumps(merged, indent=1, ensure_ascii=False) + "\n", "utf-8")
            want = merged
    assert len(got) == len(want)
    bad = [
        f"{' '.join(g[0])}:\n got {g[1:]!r}\nwant {w[1:]!r}"
        for g, w in zip(got, want, strict=True)
        if stable(g) != stable(w)
    ]
    assert not bad, "\n\n".join(bad[:5]) + f"\n({len(bad)} of {len(want)} differ)"


def _row(text: str, size: object, err: str = "") -> list:
    out = json.dumps({"results": [{"text": text, "bytes": size, "truncated": False}]})
    return [["--json", "export", "changelog"], 0, out, err]


def test_a_longer_version_does_not_change_the_recording():
    recorded, longer = _row("v=<VERSION>", 416), _row("v=<VERSION>", 415)
    assert _as_recorded([longer], [recorded]) == [recorded]
    assert _as_recorded([longer, longer], [recorded]) == [recorded, longer], "a new command stays"


_NOTED = 'warning: "bytes": 1'


@pytest.mark.parametrize(
    "other",
    [
        _row("else", 415, _NOTED),
        _row("v=<VERSION>", 416, 'warning: "bytes": 2'),
        [*_row("v=<VERSION>", 416)[:2], _row("v=<VERSION>", 416)[2].replace("false", "0"), _NOTED],
        [*_row("v=<VERSION>", 416)[:2], _row("v=<VERSION>", 416)[2].replace(", ", ","), _NOTED],
    ],
    ids=["the text", "a number on stderr", "a flag as a number", "the format"],
)
def test_any_other_change_is_one(other):
    recorded = _row("v=<VERSION>", 416, _NOTED)
    assert _as_recorded([other], [recorded]) == [other]


def test_a_number_of_another_command_is_compared():
    one, two = ([["status"], 0, f'{{"bytes": {n}}}', ""] for n in (1, 2))
    assert _as_recorded([two], [one]) == [two]


@pytest.mark.parametrize("wrong", [5, -4, "4", None])
def test_a_wrong_byte_count_is_found(wrong):
    argv, _code, out, _err = _row("four", 4)
    _sizes_are_true(argv, out)
    _sizes_are_true(["status"], 'usage: "bytes": 1')
    with pytest.raises(AssertionError):
        _sizes_are_true(argv, _row("four", wrong)[2])
