"""HYB-control-wake-on-question: the control session hears of a lane's new approval or question.

Temporary repositories and fake lanes (an agent name is a lane); no agent, no network."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import approvals_question as AQ
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as MARK
from ddflow.services import inbox as IB
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.lanes import registry as REG

VERB = "gate.skip.failed_review"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *MARK.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "work", "--globs", "src/t1/*.py")
    REG.directory(repo).mkdir(parents=True, exist_ok=True)
    REG.write(REG.Entry(lane="lane-a", holder="lane-a", master="boss", item="T1", repo=str(repo)))
    return repo


def _file(repo, agent="lane-a", target="critic"):
    log = EventLog(repo, agent)
    canon = Canon(verb=VERB, agent=agent, item="T1", target=target, state="s1")
    st = fold(EventLog(repo, "probe").read_all(), strict=False)
    return R.file(log, Config.load(repo), st, canon, reason="needed")


def _heard(repo, agent="boss"):
    return IB.pending(repo, agent)


def test_a_new_approval_request_reaches_the_lanes_master(proj):
    filed = _file(proj)
    (msg,) = _heard(proj)
    assert msg.reason == "approval" and msg.sender == "ddflow"
    assert "lane-a" in msg.text and f"ddflow approvals ask {filed.id}" in msg.text
    assert f"ddflow approvals attest {filed.id}" in msg.text
    assert not _heard(proj, "lane-a")


def test_asking_the_same_thing_again_says_nothing_more(proj):
    first, again = _file(proj), _file(proj)
    assert first.id == again.id and len(_heard(proj)) == 1


def test_a_new_question_reaches_the_master_without_its_text(proj):
    got = AQ.approvals_question(proj, "sekret port?", item="T1", agent="lane-a")
    (msg,) = _heard(proj)
    assert got.data["id"] in msg.text and "sekret" not in msg.text
    AQ.approvals_question(proj, "sekret port?", item="T1", agent="lane-a")
    assert len(_heard(proj)) == 1


def test_the_master_reads_it_at_its_next_brief(proj):
    filed = _file(proj)
    code, out, _err = run_cli(proj, "brief", agent="boss")
    assert code == 0 and filed.id in out


def test_the_masters_own_ask_wakes_nobody(proj):
    _file(proj, agent="boss")
    assert not _heard(proj)


def test_a_lane_nobody_started_wakes_only_subscribers(proj, monkeypatch):
    _file(proj, agent="stray")
    assert not _heard(proj)
    monkeypatch.setenv(
        "DDFLOW_WAKE_SUBSCRIPTIONS", '{"watcher": ["approval"], "other": ["gate_end"]}'
    )
    _file(proj, agent="stray", target="rubber_duck")
    assert len(_heard(proj, "watcher")) == 1 and not _heard(proj, "other")


def test_a_subscriber_is_woken_through_the_machines_sink(proj, tmp_path, monkeypatch):
    steer = tmp_path / "steer.txt"
    monkeypatch.setenv("DDFLOW_WAKE_SUBSCRIPTIONS", '{"boss": ["approval"]}')
    monkeypatch.setenv("DDFLOW_WAKE_SINK", "steer")
    monkeypatch.setenv("DDFLOW_WAKE_STEER", str(steer))
    filed = _file(proj)
    line = steer.read_text()
    assert line.startswith("boss approval ") and filed.id in line
    assert len(_heard(proj)) == 1, "subscriber and master are one recipient"


def test_a_stdout_sink_is_not_written_while_filing(proj, capsys, monkeypatch):
    monkeypatch.setenv("DDFLOW_WAKE_SUBSCRIPTIONS", '{"boss": ["approval"]}')
    monkeypatch.setenv("DDFLOW_WAKE_SINK", "watch")
    _file(proj)
    assert capsys.readouterr().out == ""


def test_it_can_be_turned_off(proj, monkeypatch):
    monkeypatch.setenv("DDFLOW_WAKE_NEW_ASK", "false")
    _file(proj)
    assert not _heard(proj)


def test_a_full_inbox_does_not_break_the_filing_and_is_recorded(proj):
    for i in range(Config().lease.inbox_max_pending):
        IB.send(proj, "boss", f"noise {i}")
    filed = _file(proj)
    assert filed.new
    kinds = [(e.kind, e.subject) for e in EventLog(proj, "probe").read_all()]
    assert ("wake.failed", filed.id) in kinds


def test_the_master_is_woken_through_the_sink_without_subscribing(proj, tmp_path, monkeypatch):
    steer = tmp_path / "steer.txt"
    monkeypatch.setenv("DDFLOW_WAKE_SINK", "steer")
    monkeypatch.setenv("DDFLOW_WAKE_STEER", str(steer))
    filed = _file(proj)
    line = steer.read_text()
    assert line.startswith("boss approval ") and filed.id in line


def test_one_readers_failure_does_not_silence_the_others(proj, monkeypatch):
    from ddflow.services import attention_asks as AT

    monkeypatch.setenv("DDFLOW_WAKE_SUBSCRIPTIONS", '{"alpha": ["approval"]}')
    real = AT.IB.send

    def send(repo, to, *a, **k):
        if to == "alpha":
            raise OSError("no space left")
        return real(repo, to, *a, **k)

    monkeypatch.setattr(AT.IB, "send", send)
    filed = _file(proj)
    assert filed.new and len(_heard(proj)) == 1
    failed = [e for e in EventLog(proj, "probe").read_all() if e.kind == "wake.failed"]
    assert [e.data["to"] for e in failed] == ["alpha"]


def test_a_log_that_cannot_record_the_failure_still_files(proj, monkeypatch):
    from ddflow.services import attention_asks as AT

    def full(*_a, **_k):
        raise OSError("no space left")

    monkeypatch.setattr(AT.IB, "send", full)
    real = EventLog.append

    def append(self, kind, *a, **k):
        if kind == "wake.failed":
            raise OSError("read-only")
        return real(self, kind, *a, **k)

    monkeypatch.setattr(EventLog, "append", append)
    assert _file(proj).new


@pytest.mark.parametrize(
    "module", ["approvals.question", "approvals.request", "approvals.wake", "attention_asks"]
)
def test_each_module_of_the_wake_imports_first(module):
    subprocess.run(
        [sys.executable, "-c", f"import ddflow.services.{module}"],
        check=True,
        cwd=Path(__file__).resolve().parents[1],
    )


def test_an_inbox_that_fails_still_gets_the_sink_wake(proj, tmp_path, monkeypatch):
    from ddflow.services import attention_asks as AT

    steer = tmp_path / "steer.txt"
    monkeypatch.setenv("DDFLOW_WAKE_SINK", "steer")
    monkeypatch.setenv("DDFLOW_WAKE_STEER", str(steer))

    def full(*_a, **_k):
        raise OSError("no space left")

    monkeypatch.setattr(AT.IB, "send", full)
    filed = _file(proj)
    assert filed.id in steer.read_text()


def test_a_value_error_while_recording_the_failure_still_files(proj, monkeypatch):
    from ddflow.services import attention_asks as AT

    def odd(*_a, **_k):
        raise ValueError("odd")

    monkeypatch.setattr(AT.IB, "send", odd)
    real = EventLog.append
    monkeypatch.setattr(
        EventLog,
        "append",
        lambda self, kind, *a, **k: odd() if kind == "wake.failed" else real(self, kind, *a, **k),
    )
    assert AQ.approvals_question(proj, "port?", item="T1", agent="lane-a").data["new"]
