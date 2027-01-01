"""How many ddflow modules a start imports: a ceiling per command that may only go down (B31990d1aa8).

Counts, never seconds: the same start took 1.8 CPU s on a calm host and 4 on a busy one
(R-start-cost-2026-12-24). Each start is a real process, through the console script's entry point.

Three kinds of start. A LIGHT one (`--help`, `<command> --help`, a usage error, `help`) never reaches a
command that acts, and loads no more than the parser needs. `list`, `search` and `session list` only read, and load what a
reader relies on (`tests/test_light_start_guards.py`). Every other start loads the whole api
before its handler runs: modules register guards when they are imported (the lease snapshot, the
approval verifiers, the safeguard kind, the schedule stages), and one that is missing says nothing.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from _templates import installed_project

from ddflow.core import light_start
from ddflow.services.doctypes import guidance

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path(__file__).with_name("import_budget_baseline.toml")
CEILINGS = tomllib.loads(BASELINE.read_text(encoding="utf-8"))

#: The start of each row of the baseline, by its name there.
LIGHT = {
    "--help": ["--help"],
    "gate record --help": ["gate", "record", "--help"],
    "schedule add --help": ["schedule", "add", "--help"],
    "usage error": ["no-such-command"],
    "usage error --json": ["--json", "show"],
    "help": ["help"],
    "help gates": ["help", "gates"],
    "help no-such-topic": ["help", "no-such-topic"],
}
#: Commands that only read, in a light start of their own (`surfaces/light_act.py`).
READ = {
    "list": ["list", "task"],
    "search": ["search", "one"],
    "session list": ["session", "list"],
}
FULL = {
    "next": ["next"],
    "show": ["show", "T1"],
    "status": ["status"],
    "config": ["config", "lease.ttl_s"],
    "task add": ["task", "add", "T9", "--title", "nine"],
    "gate status": ["gate", "status", "T1"],
    "hooks run pre_tool": ["hooks", "run", "pre_tool"],
}

#: Runs one command line as the console script does, then prints what was imported and registered.
PROBE = """
import json, sys, threading
sys.argv = ["ddflow", *json.loads(sys.argv[1])]
# A short command ends the process itself unless something is still running (`surfaces.oneshot`).
done = threading.Event()
threading.Thread(target=done.wait).start()
from ddflow.surfaces.startup import main
try:
    code = main()
except SystemExit as exc:
    code = exc.code
finally:
    done.set()
mods = sorted(m for m in sys.modules if m.partition(".")[0] == "ddflow")
seen = {}
if "ddflow.infra.log" in sys.modules:
    seen["append_hooks"] = sorted(h.__module__ for h in sys.modules["ddflow.infra.log"].APPEND_HOOKS)
if "ddflow.services.ask.engine" in sys.modules:
    seen["verifiers"] = sorted(sys.modules["ddflow.services.ask.engine"].LEVEL_VERIFIERS)
if "ddflow.api.records" in sys.modules:
    seen["kinds"] = sorted(sys.modules["ddflow.api.records"].KINDS)
if "ddflow.services.schedule_tick" in sys.modules:
    seen["stages"] = sorted(sys.modules["ddflow.services.schedule_tick"].STAGES)
sys.stdout.flush()
print("\\n@@" + json.dumps({"code": code, "modules": mods, "registered": seen}))
"""


def _run(code: str, *argv: str, cwd: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "DDFLOW_AGENT"}
    env["PYTHONPATH"] = str(ROOT)
    p = subprocess.run(
        [sys.executable, "-c", code, *argv],
        cwd=cwd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith("@@")]
    assert lines, p.stdout + p.stderr
    return {**json.loads(lines[-1][2:]), "out": p.stdout, "err": p.stderr}


def _start_of(repo: Path, argv: list[str]) -> dict:
    return _run(PROBE, json.dumps(argv), cwd=repo)


@pytest.fixture
def proj(repo: Path) -> Path:
    return installed_project(repo, ["task", "add", "T1", "--title", "one", "--globs", "a.py"])


# --- the ceilings --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [*LIGHT, *READ, *FULL])
def test_a_start_imports_no_more_modules_than_its_ceiling(proj, name):
    got = _start_of(proj, {**LIGHT, **READ, **FULL}[name])
    n, ceiling = len(got["modules"]), CEILINGS["modules"][name]
    assert n <= ceiling, f"`ddflow {name}` imports {n} ddflow modules, its ceiling is {ceiling}"
    slack = CEILINGS["slack"]
    assert n >= ceiling - slack, f"`{name}` is down to {n}: lower its ceiling ({ceiling}) with it"


def test_every_ceiling_has_a_start_and_every_start_a_ceiling():
    assert set(CEILINGS["modules"]) == {*LIGHT, *READ, *FULL}


def test_a_light_start_is_less_than_half_of_a_full_one():
    rows = CEILINGS["modules"]
    assert max(rows[n] for n in LIGHT) * 2 < min(rows[n] for n in FULL)
    assert max(rows[n] for n in READ) * 1.9 < min(rows[n] for n in FULL)


# --- a light start answers as a full one does ----------------------------------------------------


#: The same command line through `cli.main`, which loads everything first.
WHOLE = PROBE.replace("ddflow.surfaces.startup", "ddflow.surfaces.cli")


@pytest.mark.parametrize("name", LIGHT)
@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
def test_a_light_start_answers_what_the_full_one_answers(proj, name, flags):
    argv = [*flags, *LIGHT[name]]
    light, full = _start_of(proj, argv), _run(WHOLE, json.dumps(argv), cwd=proj)
    assert "ddflow.surfaces.cli" not in light["modules"], "this start was not a light one"
    strip = [r["out"].rpartition("\n@@")[0] for r in (light, full)]
    assert strip[0] == strip[1]
    assert (light["code"], light["err"]) == (full["code"], full["err"])


#: Every command's `--help` and a usage error of each, by the one parser of a process begun light or
#: whole. (What the entry point does around the parser is compared above.)
EVERY = """
import argparse, contextlib, io, json, sys
from ddflow.core import light_start
light = sys.argv[1] == "light"
if light:
    light_start.begin()
else:
    import ddflow.surfaces.cli
from ddflow.surfaces import cli_parser

def commands(parser, path=()):
    yield path
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in {id(p): (n, p) for n, p in action.choices.items()}.values():
                yield from commands(sub, (*path, name))

said, parser = {}, cli_parser.build_parser()
for path in commands(parser):
    for tail in ("--help", "--no-such-flag"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = parser.parse_args([*path, tail])
            except SystemExit as exc:
                code = exc.code
        said[" ".join([*path, tail])] = [code, out.getvalue(), err.getvalue()]
print("@@" + json.dumps({"said": said, "modules": sorted(sys.modules)}))
"""


def test_every_command_says_the_same_of_itself_in_a_light_start(proj):
    light, whole = (_run(EVERY, kind, cwd=proj) for kind in ("light", "whole"))
    assert len(light["said"]) > 500
    assert light["said"] == whole["said"]
    assert "ddflow.surfaces.cli" not in light["modules"]
    ran = [m for m in light["modules"] if m.startswith("ddflow.surfaces.commands.")]
    assert not {m.rpartition(".")[2] for m in ran} & {"lifecycle", "queue", "review", "setup"}, ran


def test_a_projects_own_help_page_wins_in_a_light_start(proj):
    page = proj / ".ddflow" / "prompts" / "help" / "gates.md"
    page.parent.mkdir(parents=True)
    page.write_text("our own words about gates\n")
    got = _start_of(proj, ["help", "gates"])
    assert "our own words about gates" in got["out"]


# --- nothing that acts runs light ----------------------------------------------------------------


@pytest.mark.parametrize("name", FULL)
def test_a_command_that_acts_has_every_registration_the_whole_api_makes(proj, name):
    """The guards a module installs when it is imported: missing, they would say nothing."""
    whole = _run(
        "import ddflow.api, ddflow.surfaces.cli\n" + PROBE.partition("try:")[0] + "code = 0\ndone.set()\n"
        + PROBE.partition("done.set()\n")[2],
        "[]", cwd=proj,
    )  # fmt: skip
    got = _start_of(proj, FULL[name])
    assert set(whole["registered"]) == {"append_hooks", "verifiers", "kinds", "stages"}
    assert "ddflow.services.leases.snapshot" in whole["registered"]["append_hooks"]
    for registry, names in whole["registered"].items():
        assert set(names) <= set(got["registered"][registry]), registry
    api = {m for m in whole["modules"] if m.split(".")[1:2] == ["api"]}
    assert api <= set(got["modules"]), sorted(api - set(got["modules"]))


def test_a_handler_reached_in_a_light_process_loads_the_whole_api_first():
    code = (
        "import json\n"
        "from ddflow.core import light_start\n"
        "light_start.begin()\n"
        "from ddflow.surfaces import commands\n"
        "import ddflow.api, sys\n"
        "assert 'ddflow.api.lifecycle' not in sys.modules\n"
        "try:\n    commands.cmd_wait(None, None)\nexcept AttributeError:\n    pass\n"
        "print('@@' + json.dumps(['ddflow.api.lifecycle' in sys.modules, hasattr(ddflow.api, 'claim')]))"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert p.stdout.strip() == "@@[true, true]", p.stderr


def test_importing_the_api_outside_the_entry_point_loads_all_of_it():
    code = "import ddflow.api, sys; print('ddflow.api.lifecycle' in sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert p.stdout.strip() == "True", p.stderr
    assert light_start.light is False, "a test process is never a light start"


# --- the handler table ---------------------------------------------------------------------------


def test_the_handler_table_names_what_the_static_imports_name():
    """The imports are what the test selector and a type checker read; the table is what runs."""
    from ddflow.surfaces import commands

    tree = ast.parse(Path(commands.__file__).read_text(encoding="utf-8"))
    static = {
        a.name: "." * i.level + (i.module or "")
        for n in ast.walk(tree)
        if isinstance(n, ast.If) and ast.unparse(n.test) == "TYPE_CHECKING"
        for i in n.body
        for a in i.names
    }
    assert static == commands.HANDLER_OF


def test_every_named_handler_exists_and_is_bound_late(monkeypatch):
    from importlib import import_module

    from ddflow.surfaces import commands

    for name, where in commands.HANDLER_OF.items():
        module = import_module(where, commands.__name__)
        assert callable(getattr(module, name)), name
        assert getattr(commands, name) is getattr(commands, name), "one function per handler"
        assert getattr(commands, name).__name__ == name
    from ddflow.surfaces.commands import lifecycle

    monkeypatch.setattr(lifecycle, "cmd_wait", lambda a, c: 41)
    assert commands.cmd_wait(None, None) == 41
    with pytest.raises(AttributeError):
        commands.cmd_no_such_handler  # noqa: B018


def test_gate_status_loads_no_export_kind_or_document_source(proj):
    """It reads the document types for their guidance only (PF-gate-status-exporters)."""
    got = _start_of(proj, FULL["gate status"])
    unused = ("ddflow.services.export.kind_", "ddflow.services.doctypes.source_")
    assert not [m for m in got["modules"] if m.startswith(unused)]


def test_gate_status_registers_every_safety_check_next_does(proj):
    status = _start_of(proj, FULL["gate status"])["registered"]
    for registry, names in _start_of(proj, FULL["next"])["registered"].items():
        assert set(names) <= set(status[registry]), registry


def test_guidance_still_reports_a_project_type_with_an_unknown_source(proj):
    types = proj / ".ddflow" / "doctypes"
    types.mkdir(exist_ok=True)
    bad = types / "own.toml"
    bad.write_text(
        '[doctype]\nname = "own"\npath = "OWN.md"\n\n[[doctype.section]]\nid = "a"\n'
        'heading = "A"\nsource = "kind:no-such-kind"\n'
    )
    try:
        assert "dt-unreadable" in [r.id for r in guidance.records(proj)]
    finally:
        bad.unlink()


def test_a_project_type_extending_a_shipped_one_loads_no_export_kind_either(proj):
    """The sections it inherits name the shipped sources, which need no check."""
    types = proj / ".ddflow" / "doctypes"
    types.mkdir(exist_ok=True)
    own = types / "local.toml"
    own.write_text('[doctype]\nname = "local"\nextends = "decisions"\npath = "LOCAL.md"\n')
    try:
        got = _start_of(proj, FULL["gate status"])
        assert "dt-unreadable" not in [r.id for r in guidance.records(proj)]
        unused = ("ddflow.services.export.kind_", "ddflow.services.doctypes.source_")
        assert not [m for m in got["modules"] if m.startswith(unused)]
    finally:
        own.unlink()
