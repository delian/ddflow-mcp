"""P-agent-parity.launcher (rescoped 2026-11-26): `ddflow spawn resume <lane> [--task T]`.

An ended lane is re-invoked in its recorded session (the descriptor's `[headless].resume_flag` with
the session id its stream reported), under the SAME lane identity, worktree and lease, through the
same supervisor and the same refusals as `spawn --run`. Only the FAKE agent runs (a wrapper that
records each argv, its cwd, identity and stdin): no real agent, no model, no network.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli
from _wait import scaled, wait_until
from test_lane_launch_generic import CLAUDE, STREAM_RULES
from test_spawn_run import EXAMPLE, FAKE_AGENT, TEMPLATE, _cfg, _stop_all, approve, lane_holder

from ddflow.config import Config
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import registry as REG

SESSION_REC = (
    json.dumps({"type": "system", "subtype": "init", "session_id": "s-77"})
    + "\n"
    + json.dumps({"type": "result", "usage": {"total_tokens": 42}})
    + "\n"
)
NO_SESSION_REC = json.dumps({"type": "result", "usage": {"total_tokens": 1}}) + "\n"
#: Records argv, cwd, identity and the prompt on stdin (one JSON line per start), then replays.
WRAPPER = """#!{py}
import json, os, sys
if "--version" in sys.argv:
    print("2.1.0"); sys.exit(0)
prompt = sys.stdin.read()
with open({log!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(),
                        "agent": os.environ.get("DDFLOW_AGENT"), "prompt": prompt}}) + "\\n")
os.execv({py!r}, [{py!r}, {fake!r}, {rec!r}])
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for v in ("DDFLOW_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "DDFLOW_SPAWN_DEPTH"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "lan-key-for-tests-only")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")


def _project(repo: Path, tmp_path: Path, monkeypatch, recording: str, extra: str = "") -> Path:
    run_cli(repo, "init")
    d = repo / ".ddflow" / "harnesses.d"
    d.mkdir(parents=True, exist_ok=True)
    (d / "claude.toml").write_text(CLAUDE.format(rank=HR.get("claude").rank, extra=extra))
    rules = repo / Config().lanes.stream_rules_dir
    rules.mkdir(parents=True, exist_ok=True)
    (rules / "claude.toml").write_text(STREAM_RULES)
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "models.toml").write_text(
        EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    )
    (local / "lane-templates.toml").write_text(TEMPLATE)
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    rec = tmp_path / "recording.jsonl"
    rec.write_text(recording)
    p = b / "claude"
    p.write_text(
        WRAPPER.format(
            py=sys.executable, fake=str(FAKE_AGENT), rec=str(rec), log=str(_log(tmp_path))
        )
    )
    p.chmod(0o755)
    monkeypatch.setenv("PATH", f"{b}{':'}{__import__('os').environ['PATH']}")
    _cfg(repo, enabled=True)
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    approve(repo)
    return repo


def _log(tmp_path: Path) -> Path:
    return tmp_path / "starts.jsonl"


def _starts(tmp_path: Path) -> list[dict]:
    """The starts recorded so far. A line without its newline is still being written: not there yet."""
    p = _log(tmp_path)
    lines = p.read_bytes().splitlines(keepends=True) if p.exists() else []
    return [json.loads(x) for x in lines if x.endswith(b"\n")]


def _lease(repo: Path) -> dict:
    _code, out, _err = run_cli(repo, "--json", "show", "X-1")
    return json.loads(out).get("lease") or {}


def spawn(repo: Path, *argv: str):
    code, out, err = run_cli(repo, "--json", "spawn", *argv)
    return code, (json.loads(out) if out.strip().startswith("{") else {}), out + err


def _ended(repo: Path, lane: str) -> bool:
    e = REG.read(repo, lane)
    return e is not None and e.state in (REG.ENDED, REG.FAILED)


def _run_to_end(repo: Path) -> str:
    code, got, raw = spawn(repo, "--run", "--template", "cl", "--item", "X-1")
    assert code == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: _ended(repo, lane), scaled(60))
    assert _ended(repo, lane)
    return lane


@pytest.fixture
def proj(repo, tmp_path, monkeypatch):
    yield _project(repo, tmp_path, monkeypatch, SESSION_REC)
    _stop_all(repo)


def test_resume_reinvokes_the_session_in_the_same_worktree_and_identity(proj, tmp_path):
    lane = _run_to_end(proj)
    first = _starts(tmp_path)
    assert len(first) == 1 and "--resume" not in first[0]["argv"]
    assert lane_holder(proj, "X-1") == lane
    code, got, raw = spawn(proj, "resume", lane, "--task", "Also add the missing test.")
    assert code == 0, raw
    assert got["lane"]["id"] == lane and got["lane"]["session"] == "s-77"
    wait_until(lambda: len(_starts(tmp_path)) == 2 and _ended(proj, lane), scaled(60))
    second = _starts(tmp_path)[1]
    argv = second["argv"]
    assert argv[argv.index("--resume") + 1] == "s-77"
    assert second["cwd"] == first[0]["cwd"] and second["agent"] == first[0]["agent"] == lane
    assert "Also add the missing test." in second["prompt"]
    e = REG.read(proj, lane)
    assert e.resumes == 1 and e.state == REG.ENDED and e.holder == lane
    assert lane_holder(proj, "X-1") == lane, "resume replaced the lane's original lease"


def test_concurrent_resume_detaches_only_one_supervisor(proj, tmp_path, monkeypatch):
    """Both callers judge the same ended snapshot; one atomic transition wins, the other starts nothing."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from ddflow.api import spawn_run as SR

    lane = _run_to_end(proj)
    barrier = threading.Barrier(2)
    judged = SR._resume_refusals

    def same_snapshot(*args):
        got = judged(*args)
        barrier.wait(timeout=scaled(10))
        return got

    monkeypatch.setattr(SR, "_resume_refusals", same_snapshot)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: SR.resume(proj, lane, agent="master"), range(2)))
    assert sum(o.exit == 0 for o in outcomes) == 1, [(o.exit, o.reason) for o in outcomes]
    wait_until(lambda: len(_starts(tmp_path)) == 2 and _ended(proj, lane), scaled(60))
    assert len(_starts(tmp_path)) == 2 and REG.read(proj, lane).resumes == 1


def test_prune_cannot_delete_a_lane_after_its_stale_snapshot_was_resumed(proj):
    """Prune selected an ended entry, then resume wins admission before its removal starts."""
    lane = _run_to_end(proj)
    selected = REG.read(proj, lane)
    admitted = REG.update_if_current(
        proj, lane, selected, state=REG.STARTING, resumes=selected.resumes + 1
    )
    assert admitted is not None
    removed = REG._remove_lane(proj, selected, REG.directory(proj).resolve())
    assert removed is False
    assert REG.read(proj, lane).state == REG.STARTING
    assert Path(selected.home).is_dir() and Path(selected.log).is_file()


def test_a_task_that_leaves_no_room_for_the_supervisors_own_fields_is_refused(proj):
    lane = _run_to_end(proj)
    base = REG.serialized_size(REG.read(proj, lane))
    room = REG.MAX_ENTRY_BYTES - base - 100  # fits today, but the supervisor adds pids and a start
    code, _got, raw = spawn(proj, "resume", lane, "--task", "x" * room)
    assert code == 3 and "task_too_large" in raw


def test_oversized_resume_task_is_refused_before_any_side_effect(proj, tmp_path):
    lane = _run_to_end(proj)
    before = REG.read(proj, lane).to_dict()
    lease = _lease(proj)
    code, _got, raw = spawn(proj, "resume", lane, "--task", "x" * REG.MAX_ENTRY_BYTES)
    assert code == 3 and "task_too_large" in raw
    assert len(_starts(tmp_path)) == 1
    assert REG.read(proj, lane).to_dict() == before and _lease(proj) == lease


def test_prune_winning_before_admission_does_not_claim_or_renew(proj):
    from ddflow.api import spawn_run as SR

    lane = _run_to_end(proj)
    lease = _lease(proj)
    transition = SR.REG.update_if_current
    claimed = []
    real_claim = SR.claim

    def removed_first(*args, **kwargs):
        REG.path(proj, lane).unlink()
        return transition(*args, **kwargs)

    def claim_spy(*args, **kwargs):
        claimed.append(args)
        return real_claim(*args, **kwargs)

    SR.REG.update_if_current = removed_first
    SR.claim = claim_spy
    try:
        got = SR.resume(proj, lane, agent="master")
    finally:
        SR.REG.update_if_current = transition
        SR.claim = real_claim
    assert got.exit == 3 and claimed == []
    assert _lease(proj) == lease and REG.read(proj, lane) is None


def test_detach_failure_releases_before_publishing_a_resumable_state(proj, monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.api import spawn_run as SR

    lane = _run_to_end(proj)
    seen = []
    real_release = SR.release

    def release_spy(*args, **kwargs):
        seen.append(REG.read(proj, lane).state)
        return real_release(*args, **kwargs)

    monkeypatch.setattr(SR, "job_detach", lambda *args, **kwargs: NS(exit=1, reason="injected"))
    monkeypatch.setattr(SR, "release", release_spy)
    got = SR.resume(proj, lane, agent="master")
    assert got.exit != 0 and seen == [REG.STARTING]
    assert REG.read(proj, lane).state == REG.FAILED and _lease(proj) == {}


def test_a_live_lane_is_not_resumed(proj, tmp_path):
    lane = _run_to_end(proj)
    import subprocess

    from ddflow.services import jobs as J

    # a live supervisor: a child of its own session, so the teardown's group kill hits only it
    sup = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True
    )
    REG.update(
        proj,
        lane,
        state=REG.RUNNING,
        supervisor_pid=sup.pid,
        supervisor_start=J.proc_start(sup.pid),
    )
    code, _got, raw = spawn(proj, "resume", lane)
    assert code == 3 and "still" in raw and "spawn stop" in raw
    assert len(_starts(tmp_path)) == 1


def test_an_unknown_lane_names_the_known_ones(proj):
    code, _got, raw = spawn(proj, "resume", "no-such-lane")
    assert code != 0 and "no spawned lane" in raw


def test_the_run_switch_also_holds_resume(proj, tmp_path):
    lane = _run_to_end(proj)
    (proj / ".ddflow" / "local" / "spawn.off").write_text("")
    code, _got, raw = spawn(proj, "resume", lane)
    assert code == 3 and "kill_file" in raw
    assert len(_starts(tmp_path)) == 1


def test_a_lane_whose_stream_reported_no_session_cannot_be_resumed(repo, tmp_path, monkeypatch):
    _project(repo, tmp_path, monkeypatch, NO_SESSION_REC)
    try:
        lane = _run_to_end(repo)
        code, _got, raw = spawn(repo, "resume", lane)
        assert code == 3 and "no session id" in raw
        assert len(_starts(tmp_path)) == 1
    finally:
        _stop_all(repo)


def test_a_harness_without_a_resume_flag_cannot_be_resumed(repo, tmp_path, monkeypatch):
    _project(repo, tmp_path, monkeypatch, SESSION_REC)
    try:
        lane = _run_to_end(repo)
        d = repo / ".ddflow" / "harnesses.d" / "claude.toml"
        d.write_text(d.read_text().replace('resume_flag = "--resume"\n', ""))
        code, _got, raw = spawn(repo, "resume", lane)
        assert code == 3 and "resume_flag" in raw
        assert len(_starts(tmp_path)) == 1
    finally:
        _stop_all(repo)


def test_resume_is_capped_by_the_knob(proj, tmp_path):
    lane = _run_to_end(proj)
    _cfg(proj, max_resumes=0)
    code, _got, raw = spawn(proj, "resume", lane)
    assert code == 3 and "spawn.max_resumes" in raw


def test_a_session_request_cannot_send_an_empty_prompt(monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.config import Config
    from ddflow.services.lanes import launch as LN

    monkeypatch.setattr(LN.SP, "from_state", lambda *args, **kwargs: "input")
    monkeypatch.setattr(LN.SP, "build", lambda *args: "seed")
    monkeypatch.setattr(LN.SP, "render", lambda seed: "rendered item seed")
    req = NS(
        session="s-77",
        resume_prompt="",
        state=None,
        repo=Path("."),
        item="X-1",
        handoff="",
        handoff_by="",
    )
    _seed, got = LN._prompt(req, Config())
    assert got == "rendered item seed"


def test_the_kilo_lane_argv_gets_its_session_flag_before_the_message():
    from ddflow.services.lanes import opencode as OC

    kilo = OC.Binary("kilo", "/usr/bin/kilo", "7.8.18", True)
    argv = OC.argv_for(kilo)
    got = OC._with_session(kilo, argv)
    at = got.index("--session")
    assert got[at + 1] == "{session}" and got.index(OC.MESSAGE) == at + 2
    opencode = OC.Binary("opencode", "/usr/bin/opencode", "1.19.0", True)
    shipped = HR.get("opencode")
    without = replace(shipped, headless=replace(shipped.headless, resume_flag=""))
    none = OC._with_session(opencode, OC.argv_for(opencode), descriptor=without)
    assert getattr(none, "status", "") == "unavailable" and "resume_flag" in none.detail


def test_registered_prepare_uses_the_project_resume_descriptor(proj, monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.services.lanes import opencode as OC
    from ddflow.services.lanes import prepare as PR

    override = CLAUDE.format(rank=HR.get("opencode").rank, extra='file_flag = "--file"')
    override = override.replace('id = "claude"', 'id = "opencode"').replace(
        'resume_flag = "--resume"', 'resume_flag = "--project-resume"'
    )
    (proj / ".ddflow" / "harnesses.d" / "opencode.toml").write_text(override)
    seen = {}

    def capture(*args, **kwargs):
        seen.update(kwargs)
        return "prepared"

    monkeypatch.setattr(OC, "prepare", capture)
    req = NS(
        harness="opencode", cat=None, route="lan-vllm", repo=proj,
        worktree=Path("/w"), home=Path("/h"), agent="lane", prompt="", item="",
        state=None, model="", binary=None, cfg=Config(), template=None, session="s-77",
    )  # fmt: skip
    assert PR._opencode_prepare(req) == "prepared"
    desc = seen["descriptor"]
    assert desc.headless.resume_flag == "--project-resume"
    binary = OC.Binary("opencode", "/usr/bin/opencode", "1.19.0", True)
    argv = OC._with_session(binary, OC.argv_for(binary, descriptor=desc), descriptor=desc)
    assert argv[argv.index("--project-resume") + 1] == "{session}"


def test_a_dead_running_supervisor_is_unsettled_not_a_new_resume():
    from types import SimpleNamespace as NS

    from ddflow.services.spawn import resume as RSM

    e = NS(state="running", template="h", item="X-1", resumes=0, worktree="/w")
    refs = RSM.refusals(
        "L", e, {"session": "old-session"}, live=False, resume_flag="--resume",
        max_resumes=3, worktree_exists=True,
    )  # fmt: skip
    assert [r.code for r in refs] == ["unsettled"]
    assert "supervisor" in refs[0].reason and "spawn status L" in refs[0].next


def test_a_harness_whose_sessions_live_in_its_removed_agent_home_is_refused():
    from types import SimpleNamespace as NS

    from ddflow.services.spawn import resume as RSM

    e = NS(state="ended", template="h", item="X-1", resumes=0, worktree="/w")
    refs = RSM.refusals(
        "L", e, {"session": "s"}, live=False, resume_flag="--resume", max_resumes=3,
        worktree_exists=True, home_kept=False,
    )  # fmt: skip
    assert [r.code for r in refs] == ["no_agent_home"] and "AA-resume-agent-home" in refs[0].reason


def test_a_template_edited_to_another_harness_does_not_adopt_the_old_session():
    from types import SimpleNamespace as NS

    from ddflow.services.spawn import resume as RSM

    e = NS(state="ended", template="h", item="X-1", resumes=0, worktree="/w", harness="claude")
    kw = {"live": False, "resume_flag": "--resume", "max_resumes": 3, "worktree_exists": True}
    refs = RSM.refusals("L", e, {"session": "s"}, harness_now="opencode", **kw)
    assert [r.code for r in refs] == ["harness_changed"]
    assert "claude" in refs[0].reason and "opencode" in refs[0].reason
    assert RSM.refusals("L", e, {"session": "s"}, harness_now="claude", **kw) == []
    old = NS(state="ended", template="h", item="X-1", resumes=0, worktree="/w", harness="")
    refs = RSM.refusals("L", old, {"session": "s"}, harness_now="opencode", **kw)
    assert [r.code for r in refs] == ["harness_changed"] and "no recorded harness" in refs[0].reason
