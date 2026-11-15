"""`bug found` stores a reproduction bundle with the bug (DX-bug-repro-bundle).

Operator 2026-10-16: why are so many bugs not reproducible? The writer's context was lost:
ddflow version and tree, environment (DDFLOW_RUNNING_GATE hid B29d63a65a2), config layer,
the item's state. These pin that the bundle exists, carries those facts, is redacted, is
capped, can be switched off, and is read back.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import state_as_reader as state

from ddflow import __version__
from ddflow.api import knowledge as K
from ddflow.api import show
from ddflow.core import blobref as B
from ddflow.infra.log import EventLog
from ddflow.services import logblobs
from ddflow.services import reprobundle as RB

SECRET = "AKIAIOSFODNN7EXAMPLE"


@pytest.fixture
def proj(repo: Path, monkeypatch) -> Path:
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T1", {"parent": "P1", "title": "parser", "globs": ["src/p.py"]})
    monkeypatch.chdir(repo)
    return repo


def _config(repo: Path, text: str) -> None:
    p = repo / ".ddflow" / "config.toml"
    p.write_text((p.read_text() if p.exists() else "") + text)


def _file(repo: Path, **kw):
    out = K.bug_found(repo, summary="it breaks", item=kw.pop("item", "T1"), agent="a1", **kw)
    assert out.ok, out.reason
    return out.data["id"], state(repo).bugs[out.data["id"]]


def _bundle(repo: Path, bug) -> dict:
    got = RB.read(repo, bug.repro)
    assert isinstance(got, dict), got
    return got


def test_bug_carries_a_bundle_with_the_facts(proj, monkeypatch):
    monkeypatch.setenv("DDFLOW_RUNNING_GATE", "ci")
    _config(proj, '[bugs]\nphase = "fixes"\n')
    bid, bug = _file(proj, repro_cmd="uv run pytest tests/test_x.py")
    got = _bundle(proj, bug)
    head = subprocess.run(
        ["git", "-C", str(proj), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert got["bug"] == bid and got["mode"] == "full"
    assert got["tree"]["ddflow_version"] == __version__
    assert got["tree"]["tree_sha"] == head == got["tree"]["main_sha"]
    assert got["tree"]["branch"] == "main"
    assert got["agent"]["id"] == "a1" and got["agent"]["derived_from"] == "explicit"
    assert got["env"]["DDFLOW_RUNNING_GATE"] == "ci"
    assert got["config_deltas"]["bugs.phase"]["layer"] != "default"
    assert got["item"]["id"] == "T1" and "gates" in got["item"]
    assert "load_avg" in got["machine"] and "disk_free_mb" in got["machine"]
    assert got["commands"]["last"], got[
        "commands"
    ]  # the fixture's `ddflow init` recorded to the log
    run = got["repro_cmd"]
    assert run["command"] == "uv run pytest tests/test_x.py"
    # DX-bug-repro-verify: the command is run AT FILING, in a scratch checkout of the
    # recorded sha; what the runs answered is recorded with it (never "given, not executed").
    # tests/test_x.py does not exist in the recorded sha: pytest exits non-zero, so the
    # verdict is deterministic -- an always-"no" runner would fail this once the field
    # could only answer the run.
    assert run["executed"] is True and run["at"] == head and run["reproduced"] == "yes"
    assert logblobs.problems(proj, EventLog(proj, "r").read_all()) == []


def test_secrets_in_env_and_config_are_redacted(proj, monkeypatch):
    monkeypatch.setenv("DDFLOW_API_KEY", "hunter2-not-for-logs")
    monkeypatch.setenv("DDFLOW_NOTE", f"deploy with {SECRET} please")
    monkeypatch.setenv("DDFLOW_EXTRA", "zebra-98765")
    _config(proj, f'[bugs]\nphase = "{SECRET}"\nrepro_redact_extra = ["zebra-\\\\d+"]\n')
    _, bug = _file(proj)
    got = _bundle(proj, bug)
    assert got["env"]["DDFLOW_API_KEY"] == "[set]"
    raw = (proj / ".ddflow" / "blobs").rglob("*.json")
    text = "".join(p.read_text() for p in raw)
    for leaked in ("hunter2-not-for-logs", SECRET, "zebra-98765"):
        assert leaked not in text, leaked
    assert "REDACTED" in got["env"]["DDFLOW_NOTE"]


def test_a_bundle_holds_no_claude_account_or_socket_identifier(proj, monkeypatch):
    # B6307b787dd: the default [bugs].repro_env pattern "CLAUDE*" recorded the Claude Code
    # account/org UUIDs and the messaging socket path -- operator identity leaving the
    # project without consent (r-consent-outward) -- and none of their names is
    # credential-named, so none was masked. The default is narrowed to the behaviour-
    # explaining variables (D-debug-capabilities-2026-11-05: stop recording the account and
    # org UUIDs), so those identifiers never enter the bundle at all.
    acct = "acct-00000000-1111-2222-3333-444444444444"
    org = "org-55555555-6666-7777-8888-999999999999"
    sock = "/home/operator/.claude/bridge.sock"
    monkeypatch.setenv("CLAUDE_CODE_BRIDGE_OWNER_ACCOUNT_UUID", acct)
    monkeypatch.setenv("CLAUDE_CODE_BRIDGE_OWNER_ORG_UUID", org)
    monkeypatch.setenv("CLAUDE_CODE_BRIDGE_SOCKET", sock)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "/usr/local/bin/claude")
    monkeypatch.setenv("CLAUDECODE", "claude")
    _, bug = _file(proj)
    got = _bundle(proj, bug)
    for name in (
        "CLAUDE_CODE_BRIDGE_OWNER_ACCOUNT_UUID",
        "CLAUDE_CODE_BRIDGE_OWNER_ORG_UUID",
        "CLAUDE_CODE_BRIDGE_SOCKET",
    ):
        assert name not in got["env"], name
    text = "".join(p.read_text() for p in (proj / ".ddflow" / "blobs").rglob("*.json"))
    for leaked in (acct, org, sock):
        assert leaked not in text, leaked
    # the behaviour-explaining variables are still recorded
    assert got["env"]["CLAUDECODE"] == "claude"
    assert got["env"]["CLAUDE_CODE_ENTRYPOINT"] == "/usr/local/bin/claude"


def test_capture_off_stores_nothing(proj):
    _config(proj, '[bugs]\nrepro_capture = "off"\n')
    _, bug = _file(proj)
    assert bug.repro == {}
    assert not list((proj / ".ddflow" / "blobs").rglob("*.json"))


def test_the_call_can_override_the_config(proj):
    _config(proj, '[bugs]\nrepro_capture = "off"\n')
    _, bug = _file(proj, repro_capture="basic")
    got = _bundle(proj, bug)
    assert got["mode"] == "basic" and "item" not in got and "machine" not in got
    bad = K.bug_found(proj, summary="x", repro_capture="loud")
    assert not bad.ok and "repro_capture" in bad.reason


def test_the_cap_truncates(proj, monkeypatch):
    for i in range(60):
        monkeypatch.setenv(f"DDFLOW_BIG_{i}", "v" * 300)
    _config(proj, "[bugs]\nrepro_max_bytes = 2048\n")
    _, bug = _file(proj)
    assert bug.repro["truncated"] is True and bug.repro["bytes"] <= 2048
    got = _bundle(proj, bug)
    assert got["truncated"] is True and got["bug"] and len(B.body(got)) <= 2048


def test_the_blob_is_read_back_by_show_and_a_lost_blob_says_so(proj):
    bid, bug = _file(proj)
    shown = show(proj, bid)
    item = shown.data["item"]
    assert item["repro_bundle"]["bug"] == bid
    assert (
        "repro bundle (full" in item["repro_text"] and "ddflow " + __version__ in item["repro_text"]
    )
    path = proj / ".ddflow" / "blobs" / B.hexof(bug.repro["ref"])[:2]
    next(path.glob("*.json")).unlink()
    gone = RB.read(proj, bug.repro)
    assert not isinstance(gone, dict) and "unavailable" in gone
    assert logblobs.problems(proj, EventLog(proj, "r").read_all())


def test_test_id_runs_pytest_and_keeps_the_tail(proj):
    (proj / "test_probe.py").write_text("def test_probe():\n    assert 1 == 2, 'probe-marker'\n")
    _, bug = _file(proj, test="test_probe.py::test_probe")
    got = _bundle(proj, bug)["test"]
    assert got["exit_code"] == 1 and "probe-marker" in got["tail"]


def test_repro_cmd_is_run_at_the_recorded_sha_in_a_scratch_checkout(proj):
    _, bug = _file(proj, repro_cmd="touch ran.txt")
    # Relative path: the run's cwd is the SCRATCH CHECKOUT of the recorded sha, so the
    # filing tree stays clean -- the command was executed there, not "given, never run".
    assert not (proj / "ran.txt").exists()
    run = _bundle(proj, bug)["repro_cmd"]
    assert run["executed"] is True and run["at"] and run["reproduced"] == "no"


def test_cli_flags_and_claiming_the_fix_task_prints_the_bundle(proj):
    code, out, err = run_cli(
        proj, "bug", "found", "--summary", "boom", "--item", "T1", "--id", "BX1",
        "--repro-cmd", "ddflow nope", "--repro-capture", "basic", agent="a1",
    )  # fmt: skip
    assert code == 0, err
    assert "repro bundle stored (basic)" in out
    code, out, err = run_cli(proj, "show", "BX1")
    assert code == 0 and "repro bundle (basic" in out and "re-run: ddflow nope" in out
    code, out, _ = run_cli(proj, "--json", "show", "BX1")
    assert json.loads(out)["repro_bundle"]["repro_cmd"]["command"] == "ddflow nope"
    code, out, err = run_cli(proj, "claim", "fix-BX1", agent="a1")
    assert code == 0, err
    assert "Repro bundle of bug BX1" in out


def test_the_claim_lead_rides_the_answer_for_json_and_the_api(proj):
    # DX-bug-repro-gate-and-mcp: RB.lead_with is wired into `api/lifecycle/claim.py`, so the
    # repro lead is part of the claim ANSWER's guidance -- `--json` and the MCP tool carry it,
    # not just the pretty CLI text that used to add it in `lifecycle_cli.claim_text`.
    from ddflow.api import lifecycle as LC

    out = K.bug_found(proj, summary="boom", item="T1", agent="a1", repro_capture="basic")
    assert out.ok, out.reason
    fix = out.data["fix_task"]
    bid = out.data["id"]
    claimed = LC.claim(proj, fix, agent="a1")
    assert claimed.exit == 0, claimed.reason
    assert f"Repro bundle of bug {bid}" in claimed.data["guidance"]
    code, outj, err = run_cli(proj, "--json", "claim", fix, agent="a1")
    assert code == 0, err
    assert f"Repro bundle of bug {bid}" in json.loads(outj)["guidance"]
    # `claim <bug id>` normalises to the fix task in the surface, then claims it: the lead
    # resolves the SAME item and still carries the bundle (the reviewer's exact scenario).
    code, outj, err = run_cli(proj, "--json", "claim", bid, agent="a1")
    assert code == 0, err
    assert f"Repro bundle of bug {bid}" in json.loads(outj)["guidance"]


def test_an_unknown_mode_is_refused_not_degraded_to_basic(proj):
    from ddflow.config import Config

    log = EventLog(proj, "a1")
    with pytest.raises(ValueError, match="ful"):
        RB.build(proj, Config.load(proj), state(proj), log.read_all(), bug="B1", mode="ful")
    out = RB.attach(proj, Config.load(proj), state(proj), log, "B1", capture="ful")
    assert "unavailable" in out["repro"] and "ref" not in out["repro"]


def test_a_check_that_raises_degrades_the_evidence_not_the_filing(proj, monkeypatch):
    # Filing must never fail for want of evidence: the repro RUN is inside the same
    # guard as the bundle, so a check that raises returns an unavailable link instead
    # of propagating (the round's finding: RC.check lived outside the try).
    from ddflow.config import Config

    def boom(*_a, **_k):
        raise ValueError("no checkout: probe")

    monkeypatch.setattr(RB.RC, "check", boom)
    out = RB.attach(
        proj, Config.load(proj), state(proj), EventLog(proj, "a1"), "B1", repro_cmd="true"
    )
    assert "unavailable" in out["repro"] and "no checkout" in out["repro"]["unavailable"]


def test_a_basic_bundle_does_not_point_at_a_section_it_lacks(proj):
    _, bug = _file(proj, repro_capture="basic")
    got = _bundle(proj, bug)
    # The fixture's `ddflow init` wrote to the command log, so `commands` is the `last`
    # list (not the note that would say "see recent_events"); a basic bundle carries no
    # "recent_events" section to point at either.
    assert "recent_events" not in got and "last" in got["commands"]
    _, bug = _file(proj, repro_capture="full")
    assert "recent_events" in _bundle(proj, bug)


def _spy(monkeypatch):
    from ddflow.services import repro_facts as RF

    seen = []
    real = RF.P.capture
    monkeypatch.setattr(RF.P, "capture", lambda argv, **kw: seen.append(argv) or real(argv, **kw))
    return RF, seen


def test_a_test_id_that_looks_like_an_option_is_not_one(proj, monkeypatch):
    # The invariant, not one pytest's wording: nothing is run and the id is reported missing.
    # Python 3.12.3 (the GitHub runner) reads `pytest -- --co` as `--co`: exit 5, nothing found.
    _, seen = _spy(monkeypatch)
    _, bug = _file(proj, test="--co")
    got = _bundle(proj, bug)["test"]
    assert got["exit_code"] != 0 and "--co" in got["tail"] and "not found" in got["tail"]
    assert not seen  # a missing path never reaches pytest, whichever argparse it has


def test_a_dash_led_test_path_that_exists_is_never_a_bare_option(tmp_path, monkeypatch):
    RF, seen = _spy(monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "-test_x.py").write_text("def test_ok():\n    pass\n")
    got = RF.test_run(tmp_path, "-test_x.py", 4000, 60)
    assert got["exit_code"] == 0, got["tail"]
    assert "-test_x.py" not in seen[0] and "./-test_x.py" in seen[0]


def test_the_test_run_does_not_inherit_the_callers_pytest_options(tmp_path, monkeypatch):
    RF, _ = _spy(monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "test_x.py").write_text("def test_ok():\n    pass\n")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--co")  # would "collect" without running
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    got = RF.test_run(tmp_path, "test_x.py", 4000, 60)
    assert got["exit_code"] == 0 and "1 passed" in got["tail"], got["tail"]


def test_a_cwd_outside_the_project_is_not_recorded_whole(proj, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _, bug = _file(proj)
    cwd = _bundle(proj, bug)["tree"]["cwd"]
    assert cwd == "<outside the project>/elsewhere" and str(tmp_path) not in cwd


def test_the_test_runs_where_the_bug_was_seen_not_at_the_project_root(proj, tmp_path, monkeypatch):
    here = tmp_path / "tree"
    here.mkdir()
    (here / "test_here.py").write_text("def test_here():\n    assert True\n")
    monkeypatch.chdir(here)
    _, bug = _file(proj, test="test_here.py::test_here")  # exists only in the cwd, not in proj
    got = _bundle(proj, bug)["test"]
    assert got["exit_code"] == 0 and "1 passed" in got["tail"]
