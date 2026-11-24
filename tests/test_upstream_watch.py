"""P-schedule.watch: an upstream-change primitive. A change files ONE proposal item with the evidence; the
first read is a baseline; an unreadable source is unavailable, never unchanged; the network and commands
are operator-allowed; reads are bounded and throttled. Sources go through ports with fakes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.adapters.fakes.http import FakeHttpClient
from ddflow.config import Config
from ddflow.core import watch as W
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import schedule_tick as ST
from ddflow.services import watches as SW
from ddflow.services.watches import readers as R
from ddflow.services.watches import state as WS

URL = "https://pypi.org/pypi/ddflow-mcp/json"
DAY = 86400.0


# -- the pure core --------------------------------------------------------------------------------


def test_read_rules_are_a_closed_set():
    assert W.extract("  v1.2.3 \n", "text") == ("v1.2.3", "")
    assert W.extract("a\nb\nc", "line:2") == ("b", "")
    assert W.extract('{"info": {"version": "2.0", "l": [5, 6]}}', "json:info.version") == (
        "2.0",
        "",
    )
    assert W.extract('{"l": [5, 6]}', "json:l.1") == ("6", "")
    for text, rule in [
        ("a", "line:2"),
        ("x", "json:a"),
        ('{"a": {}}', "json:a"),
        ('{"a": 1}', "json:b"),
        ("  ", "text"),
    ]:
        value, why = W.extract(text, rule)
        assert value is None and why
    assert W.extract("a", "regex:.*")[0] is None  # no regex, no code


def test_compare_changed_newer_and_unavailable():
    assert W.compare(None, "1.0", "changed").reason == "baseline"
    assert W.compare("1.0", "1.1", "changed").state == "changed"
    assert W.compare("1.0", "1.0", "changed").state == "same"
    assert W.compare("1.9.0", "1.10.0", "newer").state == "changed"  # numeric, not text order
    assert W.compare("2.0", "1.9", "newer").state == "same"  # a downgrade is not news
    assert W.compare("2.0", "latest", "newer").state == "unavailable"  # never 'unchanged'


@pytest.mark.parametrize(
    "spec",
    [
        {},
        {"source": {"kind": "ftp", "url": "x"}},
        {"source": {"kind": "http", "url": "https://a", "extra": 1}},
        {"source": {"kind": "command", "argv": "git log"}},
        {"source": {"kind": "command", "argv": []}},
        {"source": {"kind": "file", "path": "V"}, "read": "regex:x"},
        {"source": {"kind": "file", "path": "V"}, "compare": "bigger"},
        {"source": {"kind": "file", "path": "V"}, "proposal": "install"},
        {"source": {"kind": "file", "path": "V"}, "surprise": 1},
        {"source": {"kind": "file", "path": "V"}, "interval_s": -1},
    ],
)
def test_a_bad_definition_is_refused(spec):
    watch, errors = W.build("w1", spec)
    assert watch is None and errors


def test_the_proposal_carries_the_evidence_and_one_id_per_new_value():
    w, _e = W.build("pypi", {"source": {"kind": "http", "url": URL}, "tags": ["companion"]})
    a = W.proposal_for(w, "1.0", "1.1", "1.0", "1.1", "2026-11-24T00:00:00Z")
    b = W.proposal_for(w, "1.0", "1.1", "1.0", "1.1", "2027-01-01T00:00:00Z")
    c = W.proposal_for(w, "1.1", "1.2", "1.1", "1.2", "2027-01-01T00:00:00Z")
    assert a.id == b.id != c.id
    assert (
        "old value: 1.0" in a.body
        and "new value: 1.1" in a.body
        and URL in a.body
        and "2026-11-24" in a.body
    )
    assert "nothing was installed" in a.body and a.tags == ["watch", "upgrade", "companion"]


# -- the service over fakes -----------------------------------------------------------------------


@pytest.fixture
def proj(repo: Path):
    assert run_cli(repo, "init")[0] == 0
    return repo


@pytest.fixture(autouse=True)
def fake_ports():
    saved = (R.PORTS.http, R.PORTS.run_argv, R.PORTS.read_file)
    R.PORTS.http = FakeHttpClient()
    yield R.PORTS
    R.PORTS.http, R.PORTS.run_argv, R.PORTS.read_file = saved


def define(repo: Path, wid: str = "pypi", **spec) -> None:
    d = repo / ".ddflow" / "watches"
    d.mkdir(parents=True, exist_ok=True)
    body = {
        "source": {"kind": "http", "url": URL},
        "read": "json:info.version",
        "compare": "newer",
        "interval_s": 3600,
    }
    body.update(spec)
    lines = []
    for k, v in body.items():
        if isinstance(v, dict):
            continue
        lines.append(f"{k} = {v!r}".replace("'", '"'))
    src = body["source"]
    toml = (
        "\n".join(lines)
        + "\n[source]\n"
        + "\n".join(
            f"{k} = {v!r}".replace("'", '"').replace("True", "true") for k, v in src.items()
        )
        + "\n"
    )
    (d / f"{wid}.toml").write_text(toml)


def env_for(repo: Path, clk: FakeClock, **cfg_over) -> ST.TickEnv:
    cfg = Config.load(repo)
    cfg.watch.allowed_hosts = ["pypi.org"]
    cfg.watch.allowed_commands = ["git"]
    for k, v in cfg_over.items():
        setattr(cfg.watch, k, v)
    return ST.TickEnv(repo, cfg, EventLog(repo, "w1"), clk)


def served(version: str) -> None:
    R.PORTS.http = FakeHttpClient()
    R.PORTS.http.when("GET", URL, body=f'{{"info": {{"version": "{version}"}}}}')


def items(repo: Path) -> dict:
    return fold(EventLog(repo, "r").read_all(), strict=False).items


def run_watch(repo, clk, **over):
    env = env_for(repo, clk, **over)
    return SW.run(env, clk.wall())


def test_the_first_read_is_a_baseline_and_a_change_files_one_proposal_with_evidence(proj):
    define(proj)
    clk = FakeClock(wall=1_800_000_000.0)
    served("1.0.0")
    assert [r.state for r in run_watch(proj, clk)] == ["baseline"]
    assert not [i for i in items(proj) if i.startswith("watch-")]
    clk.advance(2 * 3600)
    served("1.1.0")
    (res,) = run_watch(proj, clk)
    assert res.state == "changed" and res.item.startswith("watch-pypi-")
    it = items(proj)[res.item]
    assert "1.0.0" in it.title and "1.1.0" in it.title and "watch" in it.tags
    assert "old value: 1.0.0" in it.body and "new value: 1.1.0" in it.body and URL in it.body
    st = fold(EventLog(proj, "r").read_all(), strict=False)
    assert st.watch_state["pypi"]["value"] == "1.1.0"


def test_the_same_new_value_files_nothing_twice_across_sessions_and_replays(proj):
    define(proj)
    clk = FakeClock(wall=1_800_000_000.0)
    served("1.0.0")
    run_watch(proj, clk)
    clk.advance(2 * 3600)
    served("1.1.0")
    first = run_watch(proj, clk)
    clk.advance(2 * 3600)
    again = run_watch(proj, clk)  # the source still says 1.1.0
    assert first[0].state == "changed" and again[0].state == "unchanged"
    assert len([i for i in items(proj) if i.startswith("watch-pypi-")]) == 1


def test_a_downgrade_under_newer_is_not_news(proj):
    define(proj)
    clk = FakeClock(wall=1_800_000_000.0)
    served("2.0.0")
    run_watch(proj, clk)
    clk.advance(2 * 3600)
    served("1.9.0")
    assert [r.state for r in run_watch(proj, clk)] == ["unchanged"]
    assert not [i for i in items(proj) if i.startswith("watch-")]


def test_an_unreadable_source_is_unavailable_and_counted_never_unchanged(proj):
    define(proj)
    clk = FakeClock(wall=1_800_000_000.0)
    served("1.0.0")
    run_watch(proj, clk)
    clk.advance(2 * 3600)
    R.PORTS.http = FakeHttpClient()
    R.PORTS.http.when("GET", URL, raises="connection")
    (res,) = run_watch(proj, clk)
    assert res.state == "unavailable"
    clk.advance(2 * 3600)
    R.PORTS.http = FakeHttpClient()
    R.PORTS.http.when("GET", URL, body="not json")
    assert run_watch(proj, clk)[0].state == "unavailable"
    st = fold(EventLog(proj, "r").read_all(), strict=False)
    assert st.watch_state["pypi"]["failures"] == 2 and st.watch_state["pypi"]["value"] == "1.0.0"
    clk.advance(2 * 3600)
    served("1.0.0")
    assert run_watch(proj, clk)[0].state == "unchanged"  # recovered
    assert fold(EventLog(proj, "r").read_all(), strict=False).watch_state["pypi"]["failures"] == 0


def test_a_host_the_operator_did_not_allow_is_never_fetched(proj):
    define(proj)
    clk = FakeClock(wall=1_800_000_000.0)
    served("1.0.0")
    (res,) = run_watch(proj, clk, allowed_hosts=[])
    assert res.state == "unavailable" and "allowed_hosts" in res.detail
    assert R.PORTS.http.calls == []


def test_a_command_watch_runs_only_an_allowed_program_as_an_argv(proj):
    define(
        proj,
        "tags",
        source={"kind": "command", "argv": ["git", "tag"]},
        read="line:1",
        compare="changed",
    )
    seen: list = []

    def fake(argv, timeout):
        seen.append((argv, timeout))
        return 0, "v1\nv2\n", ""

    R.PORTS.run_argv = fake
    clk = FakeClock(wall=1_800_000_000.0)
    assert run_watch(proj, clk)[0].state == "baseline" and seen == [(["git", "tag"], 10.0)]
    clk.advance(2 * 3600)
    R.PORTS.run_argv = lambda argv, t: (0, "v9\n", "")
    assert run_watch(proj, clk)[0].state == "changed"
    clk.advance(2 * 3600)
    (res,) = run_watch(proj, clk, allowed_commands=[])
    assert res.state == "unavailable" and "allowed_commands" in res.detail
    R.PORTS.run_argv = lambda argv, t: (1, "", "boom")
    clk.advance(2 * 3600)
    assert "exited 1" in run_watch(proj, clk)[0].detail


def test_a_file_watch_stays_inside_the_project(proj):
    (proj / "VERSION").write_text("3.1\n")
    define(proj, "ver", source={"kind": "file", "path": "VERSION"}, read="text", compare="newer")
    define(proj, "esc", source={"kind": "file", "path": "../secret"}, read="text")
    clk = FakeClock(wall=1_800_000_000.0)
    got = {r.watch: r for r in run_watch(proj, clk)}
    assert got["ver"].state == "baseline"
    assert got["esc"].state == "unavailable" and "inside the project" in got["esc"].detail
    (proj / "VERSION").write_text("3.2\n")
    clk.advance(2 * 3600)
    assert {r.watch: r.state for r in run_watch(proj, clk)}["ver"] == "changed"


def test_a_watch_is_throttled_by_its_interval_and_the_floor(proj):
    define(proj, interval_s=10)  # asks for 10 s; the floor is [watch].min_interval_s
    clk = FakeClock(wall=1_800_000_000.0)
    served("1.0.0")
    assert len(run_watch(proj, clk)) == 1
    clk.advance(60)
    assert run_watch(proj, clk) == []  # inside the floor (3600)
    clk.advance(3600)
    assert len(run_watch(proj, clk)) == 1
    clk.jump_wall(-86400)  # a clock set back never reads twice
    assert run_watch(proj, clk) == []


def test_the_per_tick_cap_and_disabled_watches(proj):
    for n in ("a", "b", "c"):
        define(proj, n)
    define(proj, "off", enabled=False)
    clk = FakeClock(wall=1_800_000_000.0)
    served("1.0.0")
    got = run_watch(proj, clk, max_per_tick=2)
    assert [r.watch for r in got] == ["a", "b"]
    assert [r.watch for r in run_watch(proj, clk, max_per_tick=2)] == [
        "c"
    ]  # a and b wait their interval


def test_a_dry_run_reads_and_writes_nothing(proj):
    define(proj)
    clk = FakeClock(wall=1_800_000_000.0)
    served("1.0.0")
    env = env_for(proj, clk)
    env.dry_run = True
    before = len(EventLog(proj, "r").read_all())
    (res,) = SW.run(env, clk.wall())
    assert res.state == "would-read" and R.PORTS.http.calls == []
    assert (
        len(EventLog(proj, "r").read_all()) == before
        and not (proj / ".ddflow/local/watch.json").exists()
    )


def test_the_value_and_body_are_bounded(proj):
    define(proj, read="text", compare="changed")
    clk = FakeClock(wall=1_800_000_000.0)
    R.PORTS.http = FakeHttpClient()
    R.PORTS.http.when("GET", URL, body="x" * 5000)
    run_watch(proj, clk, max_value_chars=40)
    assert (
        len(fold(EventLog(proj, "r").read_all(), strict=False).watch_state["pypi"]["value"]) <= 40
    )


def test_the_stage_is_the_ticks_and_a_project_without_watches_costs_nothing(proj):
    import ddflow.api.schedule_tick as API

    assert "watch" in list(API.ST.STAGES)
    rep = ST.TickReport(now=1_800_000_000.0, via="t")
    SW.watch_stage(env_for(proj, FakeClock()), rep)
    assert rep.stages == {} and not (proj / ".ddflow/local/watch.json").exists()
    define(proj)
    served("1.0.0")
    SW.watch_stage(env_for(proj, FakeClock(wall=1_800_000_000.0)), rep)
    assert "baseline" in rep.stages["watch"]
    assert WS.checked(proj) == {"pypi": 1_800_000_000.0}


def test_the_service_reads_no_clock_and_runs_no_process_itself():
    import inspect

    for mod in (SW, R, WS, W):
        src = inspect.getsource(mod)
        for banned in ("time.time", "datetime.now", "import time", "os.system", "shell=True"):
            assert banned not in src, (mod.__name__, banned)
