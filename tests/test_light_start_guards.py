"""B31990d1aa8: `list`, `search` and `session list` run without the whole api, and miss nothing by it.

What a module registers when it is imported is missing without a word where the module is not loaded.
So: a light command that comes to write stops first and starts over with every guard; the registries
its modules read hold what they hold in a whole process; and it answers as the whole one does."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from _templates import installed_project
from _wait import slow_factor
from conftest import run_cli

from ddflow.adapters import proc
from ddflow.adapters.env import DEFAULT as ENV

ROOT = Path(__file__).resolve().parents[1]

#: Runs a command line as the console script does; `PLANT` is put in before it.
START = """
import json, sys
sys.argv = ["ddflow", *json.loads(sys.argv[1])]
PLANT
from ddflow.surfaces.startup import main
sys.exit(main())
"""
#: The same through `cli.main`, which loads everything first.
WHOLE = START.replace("surfaces.startup", "surfaces.cli")
#: Says at the end whether the run was a light one.
SAYS = """
import atexit
def say():
    from ddflow.core import light_start
    sys.stderr.write(f"\\n@@light={light_start.light}\\n")
atexit.register(say)
"""
#: Lets a command that writes begin as a light one.
ALLOW = "from ddflow.surfaces import light_run\nlight_run.LIGHT |= {('task', 'add'), ('lesson', 'add')}\n"


def _py(code: str, argv: list[str], cwd: Path, plant: str = "") -> proc.Captured:
    env = {k: v for k, v in ENV.snapshot().items() if not k.startswith("DDFLOW_")}
    env |= {"PYTHONPATH": str(ROOT), "DDFLOW_AGENT": "w1", "PYTHONHASHSEED": "0"}
    command = [sys.executable, "-c", code.replace("PLANT", plant), json.dumps(argv)]
    return proc.capture(command, timeout=300 * slow_factor(), cwd=cwd, env=env).unwrap()


def _events(repo: Path) -> list[str]:
    return [
        json.loads(line)["kind"]
        for shard in sorted((repo / ".ddflow" / "events").glob("*.jsonl"))
        for line in shard.read_text().splitlines()
    ]


@pytest.fixture
def proj(repo: Path) -> Path:
    return installed_project(
        repo,
        ["task", "add", "T1", "--title", "count the herons", "--globs", "a.py"],
        ["lesson", "add", "--id", "L1", "--title", "heron ladders", "--rule", "a tall one"],
        ["bug", "found", "--id", "B1", "--summary", "a heron is counted twice"],
        ["session", "start"],
        ["record", "risk", "add", "R-one", "--set", "title=a heron may bite"],
        ["record", "safeguard", "add", "S-one", "--set", "title=a net for the heron"],
    )


# --- a light command never writes ----------------------------------------------------------------


def test_a_light_command_that_comes_to_write_starts_over_with_every_guard(proj):
    before = _events(proj)
    ran = _py(
        START, ["task", "add", "T9", "--title", "nine", "--globs", "b.py"], proj, SAYS + ALLOW
    )
    assert ran.returncode == 0, ran.stderr
    assert "@@light=False" in ran.stderr
    assert _events(proj)[len(before) :].count("task.added") == 1, "written once, by the whole run"
    assert ran.stdout.count("T9") == _py(
        WHOLE, ["task", "add", "T8", "--title", "eight", "--globs", "c.py"], proj
    ).stdout.count("T8"), "and said once"


WRITES = {
    "append": "log.append('memory.recorded', 'M9', {'text': 'x'})",
    "append_many": "log.append_many([('memory.recorded', 'M9', {'text': 'x'})])",
    "redact": "log.redact_event_text(log.read_all()[0].id, 'title', '-')",
}


@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES)
def test_no_write_to_the_log_gets_through_in_a_light_command(proj, write):
    shards = sorted((proj / ".ddflow" / "events").glob("*.jsonl"))
    before = [s.read_bytes() for s in shards]
    code = (
        "from pathlib import Path\nfrom ddflow.core import light_start\nlight_start.begin()\n"
        "from ddflow.infra.log import EventLog\nlog = EventLog(Path('.').resolve(), 'w1')\n"
        "try:\n    with light_start.reading():\n"
        f"        {write}\n"
        "except light_start.NeedsAll:\n    print('stopped')\n"
    )
    ran = _py(code, [], proj)
    assert ran.stdout.strip() == "stopped", ran.stdout + ran.stderr
    assert sorted((proj / ".ddflow" / "events").glob("*.jsonl")) == shards
    assert [s.read_bytes() for s in shards] == before


def test_the_stop_is_no_exception_a_handler_could_swallow():
    from ddflow.core import light_start

    assert not issubclass(light_start.NeedsAll, Exception)


def test_a_missing_name_of_the_api_loads_it_all():
    code = (
        "from ddflow.core import light_start\nlight_start.begin()\nimport ddflow.api as A\n"
        "print(light_start.light, callable(A.claim), light_start.light, hasattr(A, 'no_such'))"
    )
    assert _py(code, [], ROOT).stdout.split() == ["True", "True", "False", "False"]


# --- the registries a reader relies on -----------------------------------------------------------

#: Every container a ddflow module, or an object of ours in one, holds when a command has run.
DUMP = """
import atexit, re
def dump():
    def rows(v):
        if not isinstance(v, (dict, list, set, tuple, frozenset)):
            return None
        out = [
            f"{getattr(x, '__module__', '')}.{x.__qualname__}" if hasattr(x, "__qualname__") else re.sub(" at 0x[0-9a-f]+", "", repr(x))[:90]
            for x in list(v)
        ]
        return sorted(out) if isinstance(v, (set, frozenset)) else out
    held = {}
    for name, module in list(sys.modules.items()):
        if name.partition(".")[0] != "ddflow":
            continue
        for key, value in list(vars(module).items()):
            if key.startswith("__"):
                continue
            if (got := rows(value)) is not None:
                held[f"{name}:{key}"] = got
            elif type(value).__module__.startswith("ddflow."):
                for k, v in list(getattr(value, "__dict__", {}).items()):
                    if (got := rows(v)) is not None:
                        held[f"{name}:{key}.{k}"] = got
    from ddflow.core import light_start
    open(".git/held.json", "w").write(json.dumps([light_start.light, held]))
atexit.register(dump)
from ddflow.surfaces import oneshot
oneshot.leave = lambda code: None
"""
#: What a light process may lack, and why no reader misses it.
MAY_DIFFER = {
    "ddflow.adapters.lanes:TRANSPORTS.table": "how a lane is started",
    "ddflow.surfaces.vocabulary:_tools": "the names `doctor` looks for in texts",
    "ddflow.api.upgrade_live:_FACTORY": "what `upgrade` rewrites names with",
    "ddflow.infra.store._foldseed:_SEEDS": "this process's own fold, by address",
    # Memos keyed by id(State), dropped when the State is collected: no module registers in them,
    # their keys are addresses (never equal in two processes), and what is still alive at exit
    # is a matter of the collector.
    "ddflow.infra.store._foldseed:_RECORDED": "the lease times of this process's own folds",
    "ddflow.api._base:_FOLDED_FROM": "what this process's own folds were folded from",
}
#: The registries other modules fill and a reader asks. (A registry of a module that only the whole
#: process loads has no reader here: whoever reads it imports it.)
READER_NEEDS = (
    "ddflow.api.records:KINDS",
    "ddflow.core.defs:DEF_KINDS.table",
    "ddflow.core.participation:DECLARED",
    "ddflow.core.provenance:TABLE_KIND",
)
#: What only the console script's own start loads.
ENTRY = {f"ddflow.surfaces.{name}" for name in ("startup", "light_run", "light_act")}
READS = {
    "list": ["list", "task"],
    "search": ["search", "heron"],
    "session list": ["session", "list"],
}


@pytest.mark.parametrize("name", READS)
def test_a_light_command_holds_every_registration_its_modules_have_in_a_whole_process(proj, name):
    held = {}
    for kind, code in (("light", START), ("whole", WHOLE)):
        ran = _py(code, READS[name], proj, DUMP)
        assert ran.returncode == 0, ran.stderr
        was_light, held[kind] = json.loads((proj / ".git" / "held.json").read_text())
        assert was_light is (kind == "light")
    light, whole = held["light"], held["whole"]
    assert "ddflow.core.participation:DECLARED" in light and len(light) > 500
    for needed in READER_NEEDS:
        assert light.get(needed), f"{needed}: not there at all"
    loaded = {key.partition(":")[0] for key in light} - ENTRY
    ours, theirs = (
        {k: v for k, v in held.items() if k.partition(":")[0] in loaded} for held in (light, whole)
    )
    differ = {
        k: (ours.get(k), theirs.get(k)) for k in ours | theirs if ours.get(k) != theirs.get(k)
    }
    assert set(differ) <= set(MAY_DIFFER), {k: v for k, v in differ.items() if k not in MAY_DIFFER}


# --- it answers as the whole one does ------------------------------------------------------------

LINES = [
    ["list"], ["list", "phase"], ["list", "bug", "--all"], ["list", "research"], ["list", "lesson"],
    ["list", "session"], ["list", "search", "--query", "heron"], ["list", "search"],
    ["list", "task", "--query", "x"], ["list", "task", "--state", "no-such"], ["list", "--priority"],
    ["search", "heron"], ["search", "bite"], ["search", "net"], ["search", "zebra"],
    ["search", "heron", "--exact"], ["search", "heron", "--limit", "1"],
    ["session", "list"], ["session", "list", "--state", "ended"], ["session", "list", "--state", "x"],
]  # fmt: skip


@pytest.mark.parametrize("argv", LINES, ids=" ".join)
def test_a_light_command_answers_what_the_whole_one_answers(proj, argv):
    for line in (argv, ["--json", *argv]):
        light, whole = _py(START, line, proj, SAYS), _py(WHOLE, line, proj)
        said, _, rest = light.stderr.partition("\n@@light=")
        assert (light.returncode, light.stdout) == (whole.returncode, whole.stdout)
        assert said.rstrip("\n") == whole.stderr.rstrip("\n")
        assert rest.strip() in ("True", ""), "a light one, unless the process ended itself"


def test_a_light_command_leaves_the_log_and_the_index_alone(proj):
    """An index built without a kind's table would be wrong for everybody who shares it."""
    for old in (proj / ".ddflow").glob("index.db*"):
        old.unlink()
    before = _events(proj)
    for argv in LINES:
        _py(START, argv, proj)
    assert _events(proj) == before
    assert not list((proj / ".ddflow").glob("index.db*"))


@pytest.mark.parametrize("argv", [["list", "decision"], ["list", "task", "--allow-older-version"]])
def test_what_needs_the_whole_api_gets_it(proj, argv):
    light, whole = _py(START, argv, proj, SAYS), _py(WHOLE, argv, proj)
    assert (light.returncode, light.stdout) == (whole.returncode, whole.stdout)
    assert "@@light=True" not in light.stderr


def test_what_a_command_said_before_it_started_over_is_said_once(proj):
    """Its temp folder cannot be made: that is said before the command finds out what it needs."""
    (proj / "taken").write_text("a file, no folder")
    code, _out, err = run_cli(proj, "config", "tmp.root", str(proj / "taken" / "tmp"))
    assert code == 0, err
    for argv in (["list", "decision"], ["list", "task"]):
        light, whole = _py(START, argv, proj), _py(WHOLE, argv, proj)
        assert "without the project temp folder" in whole.stderr, whole.stderr
        assert (light.stdout, light.stderr) == (whole.stdout, whole.stderr)


@pytest.mark.parametrize("argv", READS.values(), ids=READS)
def test_a_project_that_does_not_load_is_refused_in_the_same_words(proj, argv):
    config = proj / ".ddflow" / "config.toml"
    good = config.read_text()
    for bad in (
        "\n[gate.unit_tests]\nno_such_field = 1\n",
        "\n[lease\n",
        "\n[lease]\nttl_s = 'x'\n",
    ):
        config.write_text(good + bad)
        light, whole = _py(START, argv, proj), _py(WHOLE, argv, proj)
        assert (light.returncode, light.stdout, light.stderr) == (
            whole.returncode, whole.stdout, whole.stderr
        ), bad  # fmt: skip


def test_the_fixture_has_a_record_of_a_declared_kind(proj):
    assert "R-one" in run_cli(proj, "search", "bite")[1]
    assert "S-one" in run_cli(proj, "search", "net")[1]
