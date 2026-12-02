"""CLI ask/attest flows for the harness channel."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_harness_support import (
    _a_person,  # noqa: F401 -- autouse isolation fixture
    _answered,
    _approved_row,
    _asked,
    _canon,
    _file,
    _test_cfg,
)
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as C


@pytest.fixture
def cfg(tmp_path):
    return _test_cfg(tmp_path)


def test_ask_and_attest_over_the_cli(repo, tmp_path):
    """Ask prints the payload; attest records the harness-written answer."""
    run_cli(repo, "init")
    projects = tmp_path / "projects"
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[approvals]\ntranscript_dirs = ['{projects}']\n")
    log = EventLog(repo, "bot")
    row = _file(log, Config())
    code, out, err = run_cli(repo, "--json", "approvals", "ask", row["id"], agent="bot")
    assert code == 0, err
    question = json.loads(out)["input"]["questions"][0]["question"]
    assert question == row["text"]
    assert (
        run_cli(repo, "approvals", "attest", row["id"], agent="bot")[0] == 2
    )  # nothing answered yet
    d = projects / "slug"
    d.mkdir(parents=True)
    rows = [_asked(question), _answered(question, f"Approve {row['id']}")]
    (d / "s.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    code, out, err = run_cli(repo, "approvals", "attest", row["id"], agent="bot")
    assert code == 0, (out, err)
    code, out, _e = run_cli(repo, "approvals", "list")
    assert "approved, 0/1 used" in out
    here = Config()
    here.approvals.transcript_dirs = [str(projects)]
    spent = C.operator_gate(log, here, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_ask_refuses_a_verb_that_chat_can_never_approve(log, cfg, repo):
    from ddflow.api import approvals_harness as AH

    run_cli(repo, "init")
    t3 = _file(log, cfg, _canon(verb="config.reviewer_command", item="", target=""))
    out = AH.approvals_ask(repo, t3["id"], agent="bot")
    assert out.exit == 3 and "never approved over chat" in out.reason


def test_attest_all_over_the_cli_auto_attests(log, cfg, repo):
    """One attest --all call attests each canonically answered pending request."""
    run_cli(repo, "init")
    projects = Path(cfg.approvals.transcript_dirs[0])
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[approvals]\ntranscript_dirs = ['{projects}']\n")
    log = EventLog(repo, "bot")
    row = _file(log, Config())
    code, out, err = run_cli(repo, "approvals", "attest", "--all", agent="bot")
    assert code == 2, (out, err)  # nothing answered yet
    d = projects / "slug"
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text("\n".join(json.dumps(r) for r in _approved_row(row)))
    code, out, err = run_cli(repo, "approvals", "attest", "--all", agent="bot")
    assert code == 0, (out, err)
    here = Config()
    here.approvals.transcript_dirs = [str(projects)]
    spent = C.operator_gate(log, here, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_attest_with_no_id_and_no_all_is_refused_not_a_misdispatch(log, cfg, repo):
    """No id and no --all is a usage refusal, never a parse error."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "attest", agent="bot")
    assert code == 3 and "request id" in err, (out, err)


def test_attest_all_with_a_positional_id_is_refused(log, cfg, repo):
    """An id beside --all is refused, never silently ignored."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "attest", "--all", "Qwhatever", agent="bot")
    assert code == 3 and "--all" in err, (out, err)


def test_attest_all_reports_a_refused_request_beside_an_attested_one(log, cfg, repo):
    """One refusal beside one attestation is not an overall clean success."""
    run_cli(repo, "init")
    projects = Path(cfg.approvals.transcript_dirs[0])
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[approvals]\ntranscript_dirs = ['{projects}']\n")
    log = EventLog(repo, "bot")
    row = _file(log, Config())  # T2, answerable over chat
    _file(log, Config(), _canon(verb="config.reviewer_command", item="", target=""))  # T3: refused
    d = projects / "slug"
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text("\n".join(json.dumps(r) for r in _approved_row(row)))
    code, out, err = run_cli(repo, "approvals", "attest", "--all", agent="bot")
    assert code == 3, (out, err)  # attested one, refused one: not a clean success
    assert "refused" in err
    got = asks_of(fold(EventLog(repo, "bot").read_all(), strict=False))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness"
