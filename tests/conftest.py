import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextvars import Context, ContextVar
from pathlib import Path

import _cli_server
import _gitquiet
import marked_ancestors_seam
import pytest
from _cli_helpers import RUN_CLI_TIMEOUT_MAX_S, RUN_CLI_TIMEOUT_S, _text, run_cli, run_setup  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Launch lines -- the MCP entries and hooks tests install -- point at THIS tree. From a
# linked worktree ddflow would otherwise point them at the primary checkout (bug
# B-adopt-worktree-path), and every hook a test installed would run the primary's code
# instead of the code under test. Inherited by every `run_cli` subprocess.
# Assigned, not defaulted: a developer's own exported value must not redirect the suite.
os.environ["DDFLOW_LAUNCH_ROOT"] = str(Path(__file__).resolve().parents[1])

from ddflow.adapters import unreviewed
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import harnessreg

# No background git maintenance in git processes that inherit this environment (B4bb3c23c45): see tests/_gitquiet.py.
_gitquiet.quiet_git(os.environ)

# TMP-root: pytest's temp directory is the lane's folder INSIDE the project (`TMPDIR`, ddflow's own
# `.ddflow/local/tmp/<lane>`). A fixture directory below it must not find the enclosing project's git
# repository (its `origin`, its hooks, its config): git stops looking at the temp root. Inherited by
# every git process the suite starts.
# pytest's own root (`PYTEST_DEBUG_TEMPROOT`) is one too: it may be set without `TMPDIR` (B5255e1e141).
_roots = [tempfile.gettempdir(), os.environ.get("PYTEST_DEBUG_TEMPROOT", "")]
_have = [c for c in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if c]
_ceilings = dict.fromkeys([*(os.path.realpath(r) for r in _roots if r), *_have])
os.environ["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(_ceilings)

# The suite-side owner watchdog (DX-ci-suite-owner-watchdog): registered for every session but
# inert unless `ddflow ci run` handed it an owner pid and a deadline in the environment.
pytest_plugins = ("ddflow.services.ci.owner_watchdog",)


@pytest.fixture(autouse=True)
def _real_processes_where_the_process_is_tested(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fork server is not used by a test that is about the process (`_cli_server.REAL_PROCESS_FILES`)."""
    if request.node.get_closest_marker("real_process") or _cli_server.real_process_file(
        request.path.name
    ):
        monkeypatch.delenv(_cli_server.ENABLE_ENV, raising=False)


def dedupe_sys_path(path: list[str]) -> int:
    """Drop repeated entries from ``path`` in place, keeping each first occurrence (the order
    imports resolve in); returns how many went. Hundreds of test modules insert the same
    directory at import, so a worker that collected the whole suite carried ~1350 entries
    (~130 KB). The kernel refuses one argv or environment string over 128 KB (E2BIG), so
    anything that hands ``sys.path`` to a child failed there: the multiprocessing forkserver
    (a `-c` line holding the repr of the path: BrokenPipeError / ConnectionRefusedError at
    pool start) and a subprocess given it as PYTHONPATH. It showed only where the checkout path
    is long enough to cross the limit, i.e. on a clone, never in a short-path checkout."""
    seen = list(dict.fromkeys(path))
    dropped = len(path) - len(seen)
    path[:] = seen
    return dropped


#: What this process opened of the real project's data since the last test began. Every linked
#: worktree resolves to the primary checkout's `.ddflow`, so a test that opens "its" project by the
#: root of the tree reads, and before the guard also wrote, the real one (bug B273df54c32).
REAL_PROJECT_OPENED: list[str] = []


def _note_real_project(event: str, args: tuple) -> None:
    guard = unreviewed.active()
    if guard is None or event not in ("open", "sqlite3.connect") or isinstance(args[0], int):
        return
    path = unreviewed.database_file(args[0])[0] if event != "open" else os.fsdecode(args[0])
    if not path:
        return
    real, data = guard.resolve(path), guard.primary / ".ddflow"
    own = real.is_relative_to(guard.tree) or real.is_relative_to(guard.temps)
    # The guard itself asks the lease snapshot for the lane.
    if real.is_relative_to(data) and not own and real != data / "local/lease-snapshot.json":
        REAL_PROJECT_OPENED.append(str(real))


sys.addaudithook(_note_real_project)


#: What a test marked `reads_shared_timings` may read: how long tests took on this machine.
SHARED_TIMINGS = ("durations.json", "test-reads.json")


@pytest.fixture(autouse=True)
def _never_the_real_project(request: pytest.FixtureRequest):
    """A test works on a project of its own: one that opens the real project's data fails."""
    REAL_PROJECT_OPENED.clear()
    yield
    opened = sorted(set(REAL_PROJECT_OPENED))
    if request.node.get_closest_marker("reads_shared_timings"):
        opened = [p for p in opened if Path(p).name not in SHARED_TIMINGS]
    assert not opened, f"this test opened the real project's data: {opened[:4]}"


COLLECTED_SYS_PATH: list[str] = []
"""A copy of ``sys.path`` taken right after collection deduped it. Tests that run later may
insert repo directories again, so a test cannot judge the live path; it judges this snapshot."""


def pytest_collection_finish(session: pytest.Session) -> None:
    dedupe_sys_path(sys.path)
    COLLECTED_SYS_PATH[:] = sys.path


@pytest.fixture(autouse=True)
def _an_approval_hint_reads_no_ambient_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """An approval hint that is given no project reads the one the process stands in. For a test
    started from this checkout that is the real one: such a call gets an empty folder instead."""
    from ddflow.services.approvals import hints

    asked, tree = hints._configured_wait, Path(__file__).resolve().parents[1]

    def configured(repo):
        with contextlib.suppress(OSError):  # a working directory that was removed is no project
            if repo is None and Path.cwd().is_relative_to(tree):
                repo = tmp_path_factory.getbasetemp()
        return asked(repo)

    monkeypatch.setattr(hints, "_configured_wait", configured)


@pytest.fixture(autouse=True)
def _dedupe_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The add-time duplicate check (``[dedupe].on_match``, default "ask") is OFF in the
    suite unless a test turns it on. Hundreds of tests file near-identical placeholder
    tasks and bugs to set up something else, and each would be refused as a duplicate of
    the one before. The behaviour itself is tests/test_add_dedupe.py, which sets
    ``DDFLOW_DEDUPE_ON_MATCH`` back; ``run_cli`` subprocesses inherit this environment."""
    monkeypatch.setenv("DDFLOW_DEDUPE_ON_MATCH", "off")


@pytest.fixture(autouse=True)
def _in_process_cli_runs_the_tree_under_test(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI refuses to run when its package came from a linked worktree that is not the
    caller's own tree (``api.guard_launch``). An in-process ``cli.main`` call from a test that
    ``chdir``s into a sandbox repository is exactly that from a lane's worktree (cwd is the
    sandbox, the package is the lane's), though pytest imported the very tree under test on
    purpose: the pins that record the CLI's output recorded the refusal itself, and the suite
    went red in every lane (Bc28808f9c3, Bdc7cd5b259).

    So the wrapper the CLI calls is stubbed here, and ONLY the wrapper: the guard itself
    (``api.guard_launch.guard_foreign_launch``) and its subprocess behaviour are what
    tests/test_foreign_worktree_import.py exercises, and a test that goes through the CLI
    wrapper opts back in with ``@pytest.mark.real_foreign_guard``."""
    if request.node.get_closest_marker("real_foreign_guard"):
        return
    from ddflow.surfaces import cli

    monkeypatch.setattr(cli, "_guard_foreign_launch", lambda: cli.OK)


@pytest.fixture(autouse=True)
def _no_real_job_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[lanes].job_unit`` (default auto) starts every detached job in a transient systemd user
    scope; the suite must never create, stop or inspect a unit of the host it runs on, and
    `run_cli` subprocesses inherit this. tests/test_lane_unit.py turns it back on with a fake
    `systemd-run` first on PATH."""
    monkeypatch.setenv("DDFLOW_LANES_JOB_UNIT", "off")


@pytest.fixture(autouse=True)
def _no_host_process_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[lanes].show_external`` (default on) lists the host's real agent sessions in `ddflow
    lanes`; a test must not see (or depend on) the processes of the machine it runs on, and
    `run_cli` subprocesses inherit this. tests/test_coresident_visibility.py scans a fake process
    table instead."""
    monkeypatch.setenv("DDFLOW_LANES_SHOW_EXTERNAL", "false")


@pytest.fixture(autouse=True)
def _no_real_suite_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[ci].suite_scope`` (default auto) runs every ci / unit_tests suite in a transient systemd
    USER scope; a test that calls `CI.run` started a REAL one on the host (B48e41da237). Off for
    every test, as `[lanes].job_unit` is, and inherited by `run_cli` subprocesses; the tests of the
    scope itself (tests/test_ci_suite_scope.py) turn it on with a fake `systemd-run`."""
    monkeypatch.setenv("DDFLOW_CI_SUITE_SCOPE", "off")


@pytest.fixture(autouse=True)
def _no_host_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[resources].surface_line`` puts this machine's load on status surfaces; goldens and
    budgets must not depend on it. tests/test_resources_surface.py turns it on with fakes."""
    monkeypatch.setenv("DDFLOW_RESOURCES_SURFACE_LINE", "false")


@pytest.fixture(autouse=True)
def _no_host_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[health].host_checks`` (default on) makes `ddflow doctor` read the HOST's systemd user
    manager and units; the suite's doctor tests must not depend on the machine they run on, and
    `run_cli` subprocesses inherit this. tests/test_doctor_host.py turns it on with fakes."""
    monkeypatch.setenv("DDFLOW_HEALTH_HOST_CHECKS", "false")


@pytest.fixture(autouse=True)
def _no_auto_wave_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[waves].auto_stamp`` (default on) tags every open task with ``wave:N`` after a command
    that changed the graph; the many tests that read an item's ``tags`` back would each see
    one more. tests/test_waves_stamp.py clears the variable to run the default."""
    monkeypatch.setenv("DDFLOW_WAVES_AUTO_STAMP", "false")


@pytest.fixture(autouse=True)
def _no_first_call_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[session].first_call`` (default on) appends a session start to the first MCP tool
    call of a connection; the suite's many tests that read a call's content blocks would each
    see one extra. tests/test_mcp_first_call.py turns it back on."""
    monkeypatch.setenv("DDFLOW_SESSION_FIRST_CALL", "false")


@pytest.fixture(autouse=True)
def _claims_need_no_author(monkeypatch: pytest.MonkeyPatch) -> None:
    """`[lease].claim_needs_author` (default on) refuses a claim by an agent that declared no
    model; the suite's many tests claim as bare names. tests/test_claim_needs_author.py turns
    it back on."""
    monkeypatch.setenv("DDFLOW_LEASE_CLAIM_NEEDS_AUTHOR", "false")


@pytest.fixture(autouse=True)
def _standards_rule_as_shipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """`[gates].standards_needs_reviewer` stays at its default: a value the runner's shell carries
    would loosen it for a person's command, and be dropped with a warning from an agent's
    (B9cca7478fe). A test that hand-records a `standards` pass names a reviewer."""
    monkeypatch.delenv("DDFLOW_GATES_STANDARDS_NEEDS_REVIEWER", raising=False)


@pytest.fixture(autouse=True)
def _no_baseline_measure(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[baseline].measure`` (default auto) starts a detached whole-suite run when a gate judged
    a failure on a sha with no record; a test that fails a gate must not leave one running.
    tests/test_gate_baseline_wire.py turns it back on with a fake starter."""
    monkeypatch.setenv("DDFLOW_BASELINE_MEASURE", "off")


@pytest.fixture(autouse=True)
def _a_merge_requires_no_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[merge].checks`` (default ci, unit_tests) refuses a merge whose checks never ran;
    a test about landing something else would have to record both first. So no item owes one in
    this process; `run_cli` says the same to a person's landing (`_cli_helpers.LANDS_UNCHECKED`).
    A FAILED ci refuses here too. tests/test_merge_unrun_checks.py turns both back on."""
    from ddflow.services import merge_force

    monkeypatch.setattr(merge_force, "unsettled_checks", lambda *_a, **_k: [])


@pytest.fixture(autouse=True)
def _no_auto_integrator(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[merge_queue].auto_run`` (default on) starts a detached integrator when a release is
    accepted; the suite's release tests run ``queue run`` themselves and must not race a
    background one. tests/test_integrator_trigger.py turns it back on with a fake starter."""
    monkeypatch.setenv("DDFLOW_MERGE_QUEUE_AUTO_RUN", "off")


@pytest.fixture(autouse=True)
def _no_release_check_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The release check (``[upgrade].release_check``, default on) must never reach a network
    from the suite; ``run_cli`` subprocesses inherit this. tests/test_upgrade_release_check.py
    turns it back on with a fake index."""
    monkeypatch.setenv("DDFLOW_NO_UPDATE_CHECK", "1")


#: What a lane exports to say whose home is the operator's and where the host state lives.
LANE_HOME_VARS = ("DDFLOW_OPERATOR_HOME", "DDFLOW_HOST_STATE_HOME")


@pytest.fixture(autouse=True)
def _no_ambient_lane_homes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lane exports these two (`approvals._harness_scan.operator_home`, `hoststate`): code that
    reads them ahead of HOME then ignores the HOME a test sets, so tests of it failed only inside
    a lane (B172dac87a0). A test of either variable sets it itself; `run_cli` subprocesses
    inherit this."""
    for var in LANE_HOME_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_harness_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A harness's marker in the shell that runs the suite makes every call an agent's, so each
    person-only path a test takes is refused, there and not on CI. `run_cli` subprocesses
    inherit this too. A test of the marker sets it itself."""
    from ddflow.services.identity import HARNESS_MARKERS

    for var in HARNESS_MARKERS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _no_host_gate_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[lanes] gate_preflight`` (default refuse) resolves every gate of a lane's item before
    the lane starts: it runs the probe of each gate tool on PATH and asks each keyless reviewer
    endpoint for its models. The suite's launch tests must not reach the review tool or the
    network of the host they run on, nor be refused because of what that host lacks.
    tests/test_lane_gate_preflight.py puts the real check back with fake probes."""
    from ddflow.services.lanes import gate_preflight

    monkeypatch.setattr(gate_preflight, "check", lambda *a, **kw: gate_preflight.Verdict())


@pytest.fixture(autouse=True)
def _no_controller_records(monkeypatch: pytest.MonkeyPatch) -> None:
    """``[controllers].record`` (default on) registers the control session behind every call
    that wrote, and the suite's calls run under the real harness session of whoever runs it: it
    would add events to unrelated tests. tests/test_controller_wiring.py turns it back on."""
    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "off")


CALLER_IDENTITY_VARS = (
    "DDFLOW_AGENT",
    "DDFLOW_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "GEMINI_SESSION_ID",
    # every packaged harness's session variable: whichever agent runs the suite, none leaks in
    *(var for h in harnessreg.load() if h.env for var in h.env.session_id),
    "CLAUDECODE",  # a harness marker: ddflow would take every test command for an agent's
)


def pytest_configure(config: pytest.Config) -> None:
    """Drop the caller's identity before collection too: module-level reads and parametrize
    lists see the scrubbed environment, not a lane's."""
    for var in CALLER_IDENTITY_VARS:
        os.environ.pop(var, None)
    marked_ancestors_seam.install()  # or an agent's suite could never act as the person
    config.addinivalue_line(
        "markers",
        "reads_shared_timings: may read the test durations of this machine from the real project",
    )
    config.addinivalue_line(
        "markers", "real_process: `run_cli` starts a process even with the fork server on"
    )


@pytest.fixture(autouse=True)
def _no_ambient_caller_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lane exports `DDFLOW_AGENT` (and a harness a session id): ddflow reads them as the
    caller, so tests of person-only or identity paths read false reds under a lane. Gates scrub
    these (`[gates].scrub_env`); a hand-run pytest did not. A test of the variable sets it itself
    (the fixture also guards a test that leaked one)."""
    for var in CALLER_IDENTITY_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _nobody_called_yet() -> None:
    """`services.identity` keeps who called this process (a typed `--agent`, a token, an MCP call) in
    context variables that live as long as the process. A test that ran a command in its own process
    left them set, and the next test of the worker was an agent's: its environment settings were
    ignored (Bac9a5de32a). Each test starts from their defaults, which an empty context holds."""
    from ddflow.services import identity

    for var in vars(identity).values():
        if isinstance(var, ContextVar):
            var.set(Context().run(var.get))


@pytest.fixture(autouse=True)
def _no_ambient_mcp_tool_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    """``DDFLOW_MCP_TOOLS`` is a documented env knob; one exported in a developer's shell
    must not narrow ``tools/list`` under every test (and `run_cli` subprocesses inherit).

    The default profile is the lean core (15 tools); the suite's many tests of tools that it does
    not list run on the flat ``all`` list. A test of the default or of a profile deletes or sets
    the variable itself (tests/test_mcp_tool_profiles.py)."""
    monkeypatch.setenv("DDFLOW_MCP_TOOLS", "all")


@pytest.fixture(autouse=True)
def _own_suite_lock_dir(monkeypatch: pytest.MonkeyPatch, tmp_path_factory) -> None:
    """The host-wide full-suite lock lives under ``$XDG_STATE_HOME``. A test that runs a
    `unit_tests` gate (or `ci run`) would queue on the REAL lock -- held by the very ci run
    this suite is part of -- and wait on itself. Each test gets a lock directory of its own."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A real git repository. Real, not mocked: every worktree, lease-recovery and
    merge rule in this system is a statement about git's actual behaviour, and a mock
    would let those statements be wrong while the tests stayed green."""
    r = tmp_path / "proj"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for k, v in (
        ("user.email", "t@example.com"),
        ("user.name", "Test"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", str(r), "config", k, v], check=True)
    (r / "README.md").write_text("# proj\n")
    subprocess.run(["git", "-C", str(r), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "init"], check=True)
    return r


@pytest.fixture
def cfg() -> Config:
    return Config.load()


@pytest.fixture
def log(repo: Path) -> EventLog:
    return EventLog(repo, "agent-test")


#: Reviewer gates need a model from a family other than the author's, or
#: `agent.reviewer_family_must_differ` refuses the completion.
_CROSS_FAMILY_REVIEWER = "gemini-2.5-pro"


def pass_pipeline(
    repo: Path,
    item: str,
    *,
    reviewer: str = _CROSS_FAMILY_REVIEWER,
    omit: tuple[str, ...] = (),
) -> None:
    """Record a passing outcome for every gate in ``item``'s CONFIGURED pipeline.

    Derived from `gate status`, not from a hardcoded list, so a project that trims or
    reorders its pipeline does not silently stop being exercised here — the same
    mistake `render.board` once made by re-typing the ten default gate ids.

    Exists because `gates.require_outcome` makes silence block completion: a test that
    only wants a finished item, as a fixture for something else, should not have to
    restate the whole quality pipeline to get one.

    All records run in one process: a process each made a long test pass its 420 s limit on a busy
    host (Btests-merge-queue-420s).
    """
    import json as _json

    code, out, err = run_cli(repo, "--json", "gate", "status", item)
    assert code == 0, f"gate status {item}: {out}{err}"
    records = []
    for gate in _json.loads(out)["pipeline"]:
        if gate in omit:
            continue
        extra = ["--evidence", f"{gate} evidence"]
        if gate in ("rubber_duck", "critic", "standards"):
            extra += ["--model", reviewer]
        records.append(["gate", "record", item, gate, "--outcome", "passed", *extra])
    run_setup(repo, *records)


def finish(repo: Path, item: str, *args: str, model: str = "claude-opus-5") -> tuple[int, str, str]:
    """Pass the whole pipeline and complete the item. Returns complete's result."""
    pass_pipeline(repo, item)
    return run_cli(repo, "complete", item, "--model", model, *args)


# -- config writes (services/configwrite.apply_edit), spelled as the tests read best -------


def write_config(repo, pairs, *, check_workflow=True, local=False, dry_run=False, agent=""):
    """`(error, text)` of setting `pairs` the way `config --set` does (values as typed)."""
    from ddflow.services import configwrite as CW

    res = CW.apply_edit(
        repo,
        CW.SetPairs([(k, CW.Spelled(v)) for k, v in pairs]),
        layer="local" if local else "file",
        guards=CW.Guards(workflow=check_workflow),
        dry_run=dry_run,
        agent=agent,
    )
    return res.error, res.text


def append_config(repo, toml_text, *, local=False, agent=""):
    """`(error, path)` of appending TOML text the way `config --append-toml` does."""
    from ddflow.services import configwrite as CW

    res = CW.apply_edit(
        repo, CW.AppendText(toml_text), layer="local" if local else "file", agent=agent
    )
    return res.error, res.path


def add_block(repo, block, *, shared=False, own="", person=False, agent=""):
    """The path a hand-built block (a `[[reviewer]]`) was appended to; ValueError if refused."""
    from ddflow.services import configwrite as CW

    res = CW.apply_edit(
        repo,
        CW.Block(block, own=own),
        layer="file" if shared else "local",
        person=person,
        agent=agent,
    )
    if res.error:
        raise ValueError(res.error)
    return res.path


#: The project a real ddflow 0.1.3 built: the starting point of the upgrade-apply tests.
_OLD_PROJECT = Path(__file__).parent / "fixtures" / "releases" / "0.1.3" / "project"


@pytest.fixture
def old(tmp_path: Path) -> Path:
    r = tmp_path / "old"
    shutil.copytree(_OLD_PROJECT, r)
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(r), "config", k, v], check=True)
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "old"], check=True)
    return r


def _project_of(base: Path) -> Path | None:
    """The project whose temp folder (``<project>/.ddflow/local/tmp``) holds ``base``, or None."""
    for parent in base.parents:
        if (
            parent.name == "tmp"
            and parent.parent.name == "local"
            and parent.parent.parent.name == ".ddflow"
        ):
            return parent.parent.parent.parent
    return None


def pytest_sessionstart(session: pytest.Session) -> None:
    """TMP-pytest-retention: mark this run's base temp as in use (``.run-<pid>``), so a run of the
    same lane that ends first never removes the directory of one still going."""
    config = session.config
    factory = getattr(config, "_tmp_path_factory", None)
    if hasattr(config, "workerinput") or factory is None:
        return
    try:
        base = Path(factory.getbasetemp())
        if _project_of(base.resolve()) is not None:
            (base / f".run-{os.getpid()}").write_text("")
    except OSError:
        return


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """B3476f0e0df: a run that leaves a roborev process of the suite alive FAILS (controller only);
    then TMP-pytest-retention's bookkeeping."""
    config = session.config
    if not hasattr(config, "workerinput") and os.environ.get("DDFLOW_SUITE_HOME"):
        import _isolation

        factory = getattr(config, "_tmp_path_factory", None)
        base = Path(factory.getbasetemp()) if factory is not None else None
        status, why = _isolation.leak_verdict(
            Path(os.environ["DDFLOW_SUITE_HOME"]), int(exitstatus), under=base
        )
        if why:
            _isolation.terminate_suite_daemons(
                Path(os.environ["DDFLOW_SUITE_HOME"])
            )  # then stop them
            reporter = config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(f"ERROR: {why}", red=True)
            session.exitstatus = status
    _retention(session, int(session.exitstatus))  # the status the run exits with, a leak included


def _retention(session: pytest.Session, exitstatus: int) -> None:
    """TMP-pytest-retention: when pytest's base temp is in the project's temp folder, the run says
    what it holds, a green run removes its directory at once, a red run's is kept within
    ``[tmp].pytest_keep`` and ``[tmp].keep_failed_hours``. Controller only (xdist workers skip it)."""
    config = session.config
    factory = getattr(config, "_tmp_path_factory", None)
    if hasattr(config, "workerinput") or factory is None:
        return
    try:
        base = Path(factory.getbasetemp())
        project = _project_of(base.resolve())
        if project is None:
            return
        from ddflow.services import tmproot

        cfg = Config.load(project)
        (base / f".run-{os.getpid()}").unlink(missing_ok=True)  # this run is over
        green = exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED)
        end = tmproot.finish_pytest_run(project, cfg, base, green=green, now=time.time())
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(end.line())
    except (OSError, ValueError):  # a bookkeeping line must never change a run's verdict
        return
