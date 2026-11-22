"""`ddflow lanes log <lane>` four ways (RS-lane-io-log): the config file, the CLI, the MCP action
on the existing `lanes` tool, and a plain prompt (the help topic), plus the launch and the anchor
that tie the log to the owner epoch and the committed event log."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import help as H
from ddflow.services import lane_iolog as IO
from ddflow.services import lane_iolog_view as V
from ddflow.services.lanes import owner as OW
from ddflow.surfaces import mcp

LANE = "lane-a"
KEY = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"


def plant(repo: Path, n: int = 5, **kw) -> Path:
    cfg = Config()
    spec = IO.spec_for(repo, cfg, LANE, owner=kw.get("owner", "s-1"), epoch=kw.get("epoch", 1))
    assert isinstance(spec, IO.Spec), spec
    log = IO.open_log(spec)
    assert isinstance(log, IO.IoLog), log
    log.frame("in", "prompt", f"assignment: build the thing {KEY}")
    for i in range(n):
        log.frame("out", "stdout", f"output line {i}")
    log.close()
    return spec.dir


def test_the_cli_renders_a_bounded_tail(repo):
    plant(repo, 30)
    code, out, err = run_cli(repo, "lanes", "log", LANE, "--tail", "3")
    assert code == 0, out + err
    assert "output line 29" in out and "output line 26" not in out
    assert "assignment" in out and KEY not in out
    assert "io.jsonl" in out


def test_the_cli_filters_by_kind_and_text(repo):
    plant(repo, 10)
    code, out, _ = run_cli(repo, "lanes", "log", LANE, "--kind", "prompt")
    assert code == 0 and "1 frames shown" in out
    code, out, _ = run_cli(repo, "lanes", "log", LANE, "--text", "line 7")
    assert code == 0 and "output line 7" in out and "output line 6" not in out


def test_a_lane_without_a_log_says_so_and_exits_2(repo):
    code, out, err = run_cli(repo, "lanes", "log", "nobody")
    assert code == 2 and "no io log for lane nobody" in out + err


@pytest.mark.parametrize("name", ["../x", "a/b", ".."])
def test_a_lane_name_that_is_a_path_is_refused(repo, name):
    code, out, err = run_cli(repo, "lanes", "log", name)
    assert code != 0 and "not a lane name" in out + err


def test_check_walks_the_chain_and_reports_a_break(repo):
    folder = plant(repo, 6)
    code, out, _ = run_cli(repo, "lanes", "log", LANE, "--check")
    assert code == 0 and "chain ok" in out
    path = folder / "io.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    rows[3]["data"] = "EDITED"
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    code, out, _ = run_cli(repo, "--json", "lanes", "log", LANE, "--check")
    assert code == 1  # a broken chain is a failure for a script too
    assert "bad_hash at seq 4" in json.loads(out)["refusal"]["reason"]
    code, out, err = run_cli(repo, "lanes", "log", LANE, "--check")
    assert code == 1 and "bad_hash at seq 4" in out + err


def test_the_mcp_action_is_the_same_view_on_the_existing_tool(repo):
    plant(repo, 4)
    reply = mcp.Server(repo, called_from=repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_lanes",
                "arguments": {"view": "log", "lane": LANE, "tail": 2},
            },
        }
    )
    text = reply["result"]["content"][0]["text"]
    assert "output line 3" in text and "output line 1" not in text


def test_no_new_tool_is_listed_for_it(repo):
    names = {
        t["name"]
        for t in mcp.Server(repo, called_from=repo).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )["result"]["tools"]
    }
    assert not any("iolog" in n or "lane_log" in n for n in names)
    assert "ddflow_lanes" in names


def test_the_knobs_are_set_by_config_and_change_the_answer(repo):
    plant(repo, 30)
    code, _, err = run_cli(repo, "config", "lane_io.tail", "2")
    assert code == 0, err
    code, out, _ = run_cli(repo, "lanes", "log", LANE)
    assert "2 frames shown" in out


def test_frames_of_a_fenced_owner_are_marked_in_the_answer(repo):
    log = EventLog(repo, "ctl")
    OW.record_claim(log, Config(), LANE, _me())
    plant(repo, 3, owner="old", epoch=0)  # written under an older epoch than the lane's own
    code, out, _ = run_cli(repo, "lanes", "log", LANE)
    assert code == 0 and "FENCED" in out


def _me():
    import os

    from ddflow.infra import procowner as PO

    pid = os.getpid()
    return PO.Instance(
        "s-me", PO.boot_id(), PO.pid_namespace(), PO.hostname(), pid, PO.proc_start(pid)
    )


def test_an_anchor_in_the_committed_log_catches_a_cut_tail(repo):
    folder = plant(repo, 6)
    spec = IO.spec_for(repo, Config(), LANE)
    seq, h = IO.verify(folder).last_seq, IO.verify(folder).head
    log = EventLog(repo, "ctl")
    log.append(
        "session.note", LANE, {"text": V.anchor_text(LANE, seq, h, 2e9), "source": V.ANCHOR_SOURCE}
    )
    code, out, _ = run_cli(repo, "lanes", "log", LANE, "--check")
    assert code == 0 and "chain ok" in out
    path = folder / "io.jsonl"
    rows = path.read_text().splitlines()
    path.write_text("\n".join(rows[:-2]) + "\n")  # the last two frames were cut off
    code, out, _ = run_cli(repo, "--json", "lanes", "log", LANE, "--check")
    assert code == 1 and "anchor_ahead" in json.loads(out)["refusal"]["reason"]
    assert spec is not None


def test_a_launch_stamps_the_lanes_owner_and_epoch(repo):
    log = EventLog(repo, "ctl")
    OW.record_claim(log, Config(), LANE, _me())
    spec = V.for_launch(repo, Config(), LANE)
    assert isinstance(spec, IO.Spec)
    assert (spec.owner, spec.epoch) == ("s-me", 1)


def test_a_work_directory_past_its_cap_leaves_the_lane_running_unlogged(repo):
    cfg = Config()
    cfg.work.max_bytes = 10
    folder = repo / ".ddflow" / "local" / "work" / LANE
    folder.mkdir(parents=True)
    (folder / "big.txt").write_text("x" * 100)
    got = V.for_launch(repo, cfg, LANE)
    assert isinstance(got, IO.Refused) and "max_bytes" in got.reason


def test_the_help_topic_gives_prompts_and_names_the_view():
    text = H.render_topic("lane-io-log")
    assert "ddflow lanes log" in text and "Ask your agent" in text


def test_ending_a_launched_lane_anchors_the_head_of_its_log_in_the_committed_log(repo):
    from types import SimpleNamespace

    from ddflow.services.lanes import launch as LA

    folder = plant(repo, 3)
    spec = IO.spec_for(repo, Config(), LANE)
    log = IO.open_log(spec)
    log.frame("out", "stdout", "last words")
    handle = SimpleNamespace(iolog=log)
    driver = SimpleNamespace(status=lambda h: SimpleNamespace(state="exited"))
    cfg = Config()
    cfg.lanes.end_record = False
    seen: list[tuple] = []
    run = LA.Launched(SimpleNamespace(harness="h", model="m", route="r"), handle, None, driver, "")
    run.end_record(lambda *a: seen.append(a), cfg, lane=LANE, item="X-1")
    notes = [a for a in seen if a[0] == "session.note"]
    assert len(notes) == 1 and notes[0][2]["source"] == V.ANCHOR_SOURCE
    seq, h = log.head()
    assert notes[0][2]["text"].startswith(f"lane={LANE} seq={seq} h={h} ts=")
    assert V.anchors_of([], LANE) == {}
    log.close()
    assert folder.exists()


def test_a_max_tokens_below_the_floor_is_refused_not_raised(repo):
    plant(repo, 3)
    code, out, err = run_cli(repo, "lanes", "log", LANE, "--max-tokens", "50")
    assert code != 0 and "at least 100" in out + err


def test_anchors_of_leaves_out_notes_of_an_older_log_of_the_same_name():
    from types import SimpleNamespace as NS

    def note(seq, ts):
        return NS(
            kind="session.note",
            data={"source": V.ANCHOR_SOURCE, "text": V.anchor_text(LANE, seq, "ab", ts)},
        )

    events = [
        note(5, 100.0),
        note(9, 500.0),
        NS(kind="session.note", data={"source": "x", "text": "lane=lane-a seq=1 h=ab"}),
    ]
    assert V.anchors_of(events, LANE) == {5: "ab", 9: "ab"}
    assert V.anchors_of(events, LANE, not_before=300.0) == {9: "ab"}


def test_a_tail_of_zero_is_refused(repo):
    plant(repo, 3)
    code, out, err = run_cli(repo, "lanes", "log", LANE, "--tail", "0")
    assert code != 0 and "at least 1" in out + err


def test_an_unreadable_event_log_gives_no_log_not_an_unowned_one(repo, monkeypatch):
    def boom(self):
        raise OSError("event log unreadable")

    monkeypatch.setattr(EventLog, "read_all", boom)
    got = V.for_launch(repo, Config(), LANE)
    assert isinstance(got, IO.Refused) and "owner and epoch are unknown" in got.reason


def test_a_failing_anchor_note_never_escapes_the_log(repo):
    from types import SimpleNamespace

    from ddflow.services.lanes import launch as LA

    spec = IO.spec_for(repo, Config(), LANE)
    log = IO.open_log(spec)
    boom = SimpleNamespace(append=lambda *a: (_ for _ in ()).throw(RuntimeError("log closed")))
    req = SimpleNamespace(log=boom, item="X-1", agent=LANE, cfg=Config())
    LA._watch_head(req, SimpleNamespace(iolog=log))
    log._anchored_at = 0.0  # one interval has passed
    assert log.frame("out", "stdout", "still written") > 0
    log.close()


def test_a_tail_that_is_not_a_number_is_refused_not_a_traceback(repo):
    from ddflow.api.lanes_log import lanes_log

    out = lanes_log(repo, LANE, Config(), [], {"tail": "abc"})
    assert out.exit == 1 and "whole number" in out.reason
