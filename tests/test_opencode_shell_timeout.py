"""fix-Bbca8f4dec9: opencode's shell tool fails with "opencode-pty request timed out" after its own
daemon takes 5 s, and the command still runs (B-opencode-pty-5s-request-limit; reproduced with a
local stand-in model, daemon suspended). ddflow cannot change that limit: the harness descriptor
names the error text and the bug, the lane is told in its brief to check before repeating, and its
result counts such calls from its event stream without saying whether any command ran. Only the
FAKE agent runs here."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled, wait_until
from test_lane_launch_generic import CLAUDE, STREAM_RULES
from test_spawn_run import FAKE_AGENT, WRAPPER, _clean_env, proj, run, spawn  # noqa: F401  (fixtures)

from ddflow.config import Config
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import opencode as OC
from ddflow.services.spawn import result as RS

# ruff: noqa: F811

ERROR = "opencode-pty request timed out"
BUG = "B-opencode-pty-5s-request-limit"


def _known(harness: str) -> dict[str, str]:
    h = HR.get(harness)
    assert h is not None and h.headless is not None
    return h.headless.ran_anyway_errors


def test_the_opencode_descriptor_names_the_error_and_its_bug():
    assert _known("opencode") == {ERROR: BUG}
    assert _known("claude") == {}  # nobody else has that daemon


def test_the_lane_brief_says_to_check_before_repeating(tmp_path):
    text = OC.instructions("lane-7", "X-1", tmp_path, ran_anyway=_known("opencode"))
    line = next(ln for ln in text.splitlines() if ERROR in ln)
    assert "may still have run" in line and "before running it again" in line and BUG in line
    assert ERROR not in OC.instructions("lane-7", "X-1", tmp_path)


def _rows(*errors: str) -> list[dict]:
    return [
        {"seq": n, "event": "tool", "fields": {"name": "shell", "status": "error", "error": e}}
        for n, e in enumerate(errors)
    ]


def test_failures_are_counted_from_the_stream_and_nothing_is_inferred():
    rows = _rows(f"Command failed: ls: {ERROR}", "exit 1", f"Command failed: git status: {ERROR}")
    rows.append({"seq": 9, "event": "tool", "fields": {"name": "read", "output": ERROR}})
    assert RS.ran_anyway(rows, {ERROR: BUG}) == [{"error": ERROR, "bug": BUG, "count": 2}]
    assert RS.ran_anyway(_rows("exit 1"), {ERROR: BUG}) == []
    said = RS.ran_anyway_line({"error": ERROR, "bug": BUG, "count": 2}, at_least=False)
    assert said.startswith("2 call(s)") and BUG in said and "do not file it again" in said
    assert "cannot tell from the stream whether they ran" in said
    assert "at least 2" in RS.ran_anyway_line(
        {"error": ERROR, "bug": BUG, "count": 2}, at_least=True
    )


def test_the_lanes_result_carries_the_line(proj, tmp_path):
    d = proj / ".ddflow" / "harnesses.d" / "claude.toml"
    d.write_text(
        CLAUDE.format(
            rank=HR.get("claude").rank, extra=f'ran_anyway_errors = {{ "{ERROR}" = "{BUG}" }}'
        )
    )
    rules = proj / Config().lanes.stream_rules_dir / "claude.toml"
    rules.write_text(
        STREAM_RULES
        + '\n[[rule]]\nemit = "tool"\nwhen = { path = "type", equals = "tool" }\n'
        + 'fields = { name = "name", error = "error", status = "status" }\n'
    )
    rec = tmp_path / "recording.jsonl"
    rec.write_text(
        json.dumps({"type": "system", "session_id": "s-1"})
        + "\n"
        + json.dumps({"type": "tool", "name": "shell", "status": "error", "error": f"x: {ERROR}"})
        + "\n"
    )
    (tmp_path / "bin" / "claude").write_text(
        WRAPPER.format(py=sys.executable, fake=str(FAKE_AGENT), recording=str(rec), hang="")
    )
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "ended", scaled(90))
    _c, st, out = spawn(proj, "status", lane, "--result")
    res = st["lane"]["result"]
    assert res["ran_anyway_lines"], out
    assert res["ran_anyway"] == [{"error": ERROR, "bug": BUG, "count": 1}], out
    assert BUG in RS.text(res) and "cannot tell from the stream" in RS.text(res)


def test_an_empty_error_text_matches_nothing(tmp_path):
    """A project override with "" would count every failed call, and tell the lane to doubt all."""
    assert RS.ran_anyway(_rows("exit 1"), {"": BUG}) == []
    assert BUG not in OC.instructions("lane-7", "X-1", tmp_path, ran_anyway={"": BUG})
