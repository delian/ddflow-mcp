"""What ddflow costs a session before its first turn is counted, shown by `ddflow doctor`
and ratcheted (B-doctor-no-session-start-cost): the MCP instructions, `tools/list` for the
active profile and the session brief were measured one at a time, so a 30K-token start
was invisible."""

from __future__ import annotations

import json
import re

import pytest
from _cli_helpers import run_cli_here
from conftest import run_cli

from ddflow.config import Config
from ddflow.services import startcost as SC
from ddflow.surfaces import mcp
from ddflow.surfaces.startcost_texts import start_texts

#: A contract test of generated or shared content (the session-start token ceiling): a change to files no import reaches
#: can break it, so every selected ci runs it (GM-guard-tier).
ALWAYS = True

#: Tokens ddflow itself spends on a fresh adopted project at the default `[mcp].tools = all`
#: (chars / 4). Raise only with a reason in the commit; lowering is welcome. Raised 33000 -> 33200 on
#: 2026-11-21 by the operator (D-start-cost-ceiling-33200-2026-11-21); 33200 -> 33600 on 2026-11-22
#: by the operator (D-start-cost-ceiling-33600-2026-11-22). Measured 2026-10-22:
#: instructions ~3.1K, tools/list ~26K, brief ~1.4K.
#: 33600 -> 33800 on 2026-11-24 by the operator (D-start-cost-ceiling-33800-2026-11-24): "Raise the
#: ceiling by 200 tokens", for the `ddflow tree` action on ddflow_view (about 170 tokens measured).
#: 33800 -> 34000 on 2026-12-19 by the operator (D-start-cost-ceiling-34000-2026-12-19, Q204e74f093):
#: "Raise the ceiling 33800 -> 34000", for the `coordinator_report` action on ddflow_view.
#: 34000 -> 34100 on 2026-12-21 by the operator (D-start-cost-ceiling-34100-2026-12-21, Q045e9b5c3e):
#: "Raise the ceiling to 34,100", for the `resources` action on ddflow_view (18 tokens over).
#: 34100 -> 34350 on 2026-12-22 by the operator (D-start-cost-ceiling-34350-2026-12-22, Q567f22cb40):
#: "Raise the ceiling to 34,350", for the `procs` action on ddflow_view (223 tokens over).
#: 34350 -> 34500 on 2026-12-30 by the operator (D-start-cost-ceiling-34500-2026-12-30, Qa3f3e40c01):
#: "Raise it to 34,500", for the `away` action on ddflow_session (145 tokens over).
#: 34500 -> 34100 on 2027-01-01 (TK-shorter-update-wait): shorter texts of ddflow_update and ddflow_wait took
#: 509 tokens off (34480 -> 33971 measured); 129 are left as the margin.
START_COST_CEILING = 34_100


def _adopted(repo):
    run_cli_here(repo, "init")
    return repo


def test_doctor_shows_the_session_start_cost(repo):
    _adopted(repo)
    _code, out, err = run_cli_here(repo, "doctor")
    line = next((x for x in out.splitlines() if "session start cost:" in x), "")
    assert re.search(r"session start cost: \d+ tokens \(budget \d+\)", line), out + err


def test_doctor_over_the_mcp_tool_shows_the_same_line(repo):
    _adopted(repo)
    reply = mcp.Server(repo, called_from=repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_doctor", "arguments": {}},
        }
    )
    assert "session start cost:" in reply["result"]["content"][0]["text"]


def test_the_json_report_carries_the_numbers(repo):
    _adopted(repo)
    _, out, _ = run_cli_here(repo, "--json", "doctor")
    assert json.loads(out)["notes"], out
    assert any("session start cost:" in n for n in json.loads(out)["notes"])


def test_a_cost_past_the_budget_says_over():
    cost = SC.measure({"a": "x" * 400}, bytes_per_token=4.0, budget=50)
    assert (cost.tokens, cost.over) == (100, 50)
    assert cost.line().startswith("session start cost: 100 tokens (budget 50) -- OVER by 50")
    assert SC.measure({"a": "x" * 400}, bytes_per_token=4.0, budget=0).over == 0


def test_the_ratio_is_the_knobs_not_a_constant():
    a = SC.measure({"a": "x" * 400}, bytes_per_token=4.0, budget=0).tokens
    b = SC.measure({"a": "x" * 400}, bytes_per_token=2.0, budget=0).tokens
    assert (a, b) == (100, 200)


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), True])
def test_the_ratio_knob_refuses_what_cannot_divide(bad):
    from ddflow.config import _KNOB_CHECKS

    assert _KNOB_CHECKS["session.start_bytes_per_token"](bad)
    assert not _KNOB_CHECKS["session.start_bytes_per_token"](4)


def test_the_start_cost_stays_under_its_ceiling(repo):
    _adopted(repo)
    cfg = Config.load(repo)
    cost = SC.measure(
        start_texts(repo, "x"),
        bytes_per_token=cfg.session.start_bytes_per_token,
        budget=cfg.session.context_budget_tokens,
    )
    assert all(cost.parts.values()), cost.parts  # a part that measured 0 is a part that broke
    assert cost.tokens <= START_COST_CEILING, cost.line()
    assert cost.over == 0, cost.line()


def test_the_start_cost_with_all_tools_stays_under_its_ceiling(repo):
    """B7270cd9569: [mcp].tools = all must stay under START_COST_CEILING even when auto defaults to lean."""
    _adopted(repo)
    code, _out, err = run_cli_here(repo, "config", "mcp.tools", "all")
    assert code == 0, err
    cfg = Config.load(repo)
    assert cfg.mcp.tools == "all"
    cost = SC.measure(
        start_texts(repo, "x"),
        bytes_per_token=cfg.session.start_bytes_per_token,
        budget=cfg.session.context_budget_tokens,
    )
    assert all(cost.parts.values()), cost.parts
    assert cost.parts.get("tools/list", 0) > 20_000, (
        cost.parts
    )  # must exercise full catalog, not lean (~9k)
    assert cost.tokens <= START_COST_CEILING, cost.line()
    assert cost.over == 0, cost.line()


def test_measuring_leaves_the_once_per_version_notice_alone(repo):
    """Counting the handshake and the brief must not use up the upgrade notice or sweep."""
    from ddflow.api.lifecycle.brief import _upgrade_notices

    _adopted(repo)
    with SC.measuring():
        assert _upgrade_notices(repo, None, None, None, "x") == ""
        assert mcp._upgrade_line(repo, "x") == ""
    assert not SC.is_measuring()


def test_the_cost_is_counted_in_bytes_not_code_points():
    cost = SC.measure({"a": "é" * 400}, bytes_per_token=4.0, budget=0)
    assert (cost.bytes["a"], cost.tokens) == (800, 200)


def test_report_builds_the_texts_while_measuring(repo):
    seen = []

    def texts(_repo, _agent):
        seen.append(SC.is_measuring())
        return {"a": "x" * 40}

    cost = SC.report(repo, Config.load(repo), "x", texts)
    assert seen == [True] and cost.parts["a"] == 10


def test_a_failing_surface_leaves_an_empty_cost_not_a_failed_doctor(repo):
    def boom(_repo, _agent):
        raise RuntimeError("no texts")

    cost = SC.report(repo, Config.load(repo), "x", boom)
    assert cost.notes() == ["session start cost: could not be measured (RuntimeError: no texts)"]
    assert cost.data() == {}


def test_a_pending_notice_is_covered_by_a_reserve_so_the_first_session_fits():
    """The notice cannot be counted without being used up, so the cost holds a reserve for it."""
    plain = SC.measure({"a": "x" * 400}, bytes_per_token=4.0, budget=0)
    held = SC.measure({"a": "x" * 400}, bytes_per_token=4.0, budget=0, reserve=100)
    assert (plain.tokens, held.tokens) == (100, 200)
    assert "upgrade notice (reserve) 100" in held.line()


def test_doctor_counts_the_notice_reserve(repo):
    _adopted(repo)
    _, out, _ = run_cli_here(repo, "--json", "doctor")
    note = next(n for n in json.loads(out)["notes"] if "session start cost:" in n)
    assert "upgrade notice (reserve) 100" in note, note
    run_cli_here(repo, "config", "session.start_notice_reserve_tokens", "0")
    _, out, _ = run_cli_here(repo, "--json", "doctor")
    note = next(n for n in json.loads(out)["notes"] if "session start cost:" in n)
    assert "reserve" not in note, note


def test_the_ratio_knob_is_in_bytes():
    from ddflow.config import KNOB_DOCS

    assert "Bytes (UTF-8)" in KNOB_DOCS["session.start_bytes_per_token"]


def test_nothing_measured_reserves_nothing():
    cost = SC.measure({}, bytes_per_token=4.0, budget=50, reserve=100)
    assert (cost.tokens, cost.over, cost.notes()) == (0, 0, [])


def test_the_default_reserve_covers_the_notice_lines_a_session_start_can_carry():
    """A pending notice cannot be counted without being used up, so a reserve stands for it.
    Each notice is said once and the instructions carry at most one; the brief carries the
    upgrade line and the release line. Together they are two short lines."""
    from ddflow.config import Config
    from ddflow.services import upgrade_check as UC

    release = UC.line("0.2.7", "0.2.8")
    upgraded = (
        "Upgraded ddflow 0.2.7 -> 0.2.8: run `ddflow upgrade --plan` "
        "(12 contested record(s) need `ddflow resolve` first)"
    )
    reserve = Config().session.start_notice_reserve_tokens
    bytes_per_token = Config().session.start_bytes_per_token
    assert len(f"{upgraded}\n\n{release}".encode()) <= reserve * bytes_per_token


def test_the_measured_brief_is_the_one_the_session_start_hook_prints(repo):
    """The hook prints the plain brief (`brief`, not the subagent launch brief of
    `--for-agent`), so that is the text counted."""
    _adopted(repo)
    code, hook, err = run_cli(repo, "hooks", "session-start")
    assert code == 0, err
    measured = start_texts(repo, "")["brief"]
    assert measured and measured.strip().splitlines()[0] in hook


def test_the_real_notice_the_hook_prints_fits_the_default_reserve(tmp_path):
    """Materialised, not constructed: a project a real ddflow 0.1.3 built, so the running
    ddflow is genuinely newer and the hook's brief leads with the real upgrade notice."""
    import shutil
    import subprocess
    from pathlib import Path

    src = Path(__file__).parent / "fixtures" / "releases" / "0.1.3" / "project"
    old = tmp_path / "old"
    shutil.copytree(src, old)
    subprocess.run(["git", "init", "-q", "-b", "main", str(old)], check=True)
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(old), "config", k, v], check=True)
    subprocess.run(["git", "-C", str(old), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(old), "commit", "-qm", "old"], check=True)
    _code, out, _err = run_cli(old, "hooks", "session-start")
    notice = next((x for x in out.splitlines() if x.startswith("Upgraded ddflow")), "")
    assert notice, out[:500]
    cfg = Config()
    assert len(notice.encode()) <= (
        cfg.session.start_notice_reserve_tokens * cfg.session.start_bytes_per_token
    )


def test_only_empty_texts_reserve_nothing():
    cost = SC.measure({"brief": ""}, bytes_per_token=4.0, budget=100, reserve=64)
    assert cost.tokens == 0 and cost.over == 0


def test_measuring_a_pending_notice_neither_shows_nor_uses_it_up(tmp_path):
    """With a notice really pending, the measured brief omits it and the next real brief
    still carries it: remove the guard and the first assertion or the second fails."""
    import shutil
    import subprocess
    from pathlib import Path

    from ddflow.api.lifecycle.brief import brief

    src = Path(__file__).parent / "fixtures" / "releases" / "0.1.3" / "project"
    old = tmp_path / "old"
    shutil.copytree(src, old)
    subprocess.run(["git", "init", "-q", "-b", "main", str(old)], check=True)
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(old), "config", k, v], check=True)
    subprocess.run(["git", "-C", str(old), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(old), "commit", "-qm", "old"], check=True)
    with SC.measuring():
        measured = brief(old, check_recovery=False, agent="x").data["text"]
    assert "Upgraded ddflow" not in measured
    real = brief(old, check_recovery=False, agent="x").data["text"]
    assert "Upgraded ddflow" in real


def test_one_part_that_fails_is_said_not_counted_as_zero(repo, monkeypatch):
    _adopted(repo)

    def boom(*a, **k):
        raise RuntimeError("no handshake")

    monkeypatch.setattr(mcp, "_instructions", boom)
    cost = SC.report(repo, Config.load(repo), "x", start_texts)
    assert cost.notes() == [
        "session start cost: could not be measured (RuntimeError: no handshake)"
    ]


def test_the_reserve_has_a_byte_size_beside_its_tokens():
    cost = SC.measure({"a": "x" * 40}, bytes_per_token=4.0, budget=0, reserve=100)
    assert cost.bytes["upgrade notice (reserve)"] == 400 and set(cost.parts) == set(cost.bytes)
