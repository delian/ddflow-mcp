"""B7edd4d6514: the approvals audit is bounded and reads the event log once."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import run_cli

from ddflow.api import _base
from ddflow.api import approvals as API
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon

T0 = 1_800_000_000.0
VERB = "gate.skip.failed_review"


def _requests(repo: Path, count: int = 30) -> list[str]:
    run_cli(repo, "init")
    log = EventLog(repo, "bot")
    ids = []
    for i in range(count):
        canon = Canon(verb=VERB, agent="bot", item=f"T{i}", target="critic", state=f"s{i}")
        state = fold(log.read_all(), strict=False)
        ids.append(R.file(log, Config(), state, canon, reason="r", now=T0 + i).id)
    return ids


def _answer_without_proof(repo: Path, ids: list[str]) -> None:
    log = EventLog(repo, "bot")
    rows = asks_of(fold(log.read_all(), strict=False))
    for ask_id in ids:
        log.append(
            "ask.answered",
            ask_id,
            {
                "id": ask_id,
                "outcome": "approved",
                "digest": rows[ask_id]["digest"],
                "by": "me",
                "human": True,
            },
        )


def _timeline(out: str) -> list[str]:
    return out.partition("\n\nCheck:")[0].splitlines()


def _assert_newest_five(repo: Path, expected: list[str], *args: str) -> None:
    limit_args = ("--limit", *args) if args else ()
    code, out, err = run_cli(repo, "approvals", "log", *limit_args)
    assert code == 0, (out, err)
    lines = _timeline(out)
    assert lines[-1] == "25 more (use --limit 30)", out
    assert [line.split()[1] for line in lines[:-1]] == expected[-5:]


def test_limit_returns_the_newest_five_and_a_footer(repo):
    ids = _requests(repo)
    _assert_newest_five(repo, ids, "5")


def test_json_reports_the_truncation(repo):
    ids = _requests(repo)
    code, out, err = run_cli(repo, "--json", "approvals", "log", "--limit", "5")
    assert code == 0, (out, err)
    body = json.loads(out)
    assert [row["id"] for row in body["approvals"]] == ids[-5:]
    assert (body["total"], body["shown"], body["hidden"]) == (30, 5, 25)


def test_limit_keeps_the_first_warning_entries_and_counts_hidden(repo):
    ids = _requests(repo, 6)
    _answer_without_proof(repo, ids)

    code, out, err = run_cli(repo, "--json", "approvals", "log", "--limit", "2")
    assert code == 0, (out, err)
    body = json.loads(out)
    assert (body["total"], body["shown"], body["hidden"]) == (6, 2, 4)
    assert body["warnings_shown"] == 2
    assert len(body["warnings"]) == 2
    assert body["warnings_hidden"] == body["warnings_total"] - 2
    assert all(any(ask_id in warning for warning in body["warnings"]) for ask_id in ids[:2])
    assert not any(ids[-1] in warning for warning in body["warnings"])

    code, out, err = run_cli(repo, "approvals", "log", "--limit", "2")
    assert code == 0, (out, err)
    assert f"{body['warnings_hidden']} more warning(s)" in out
    assert "--limit 0 for all" in out


def test_allow_full_false_clamps_zero_and_oversized_limits(repo):
    ids = _requests(repo, 51)
    assert run_cli(repo, "config", "output.allow_full", "false")[0] == 0

    cases = (
        ("0", (), 50),
        ("0", ("--limit", "0"), 50),
        ("5", (), 5),
        ("5", ("--limit", "0"), 5),
        ("5", ("--limit", "100000"), 5),
    )
    for configured, args, shown in cases:
        assert run_cli(repo, "config", "output.max_rows", configured)[0] == 0
        code, out, err = run_cli(repo, "approvals", "log", *args)
        assert code == 0, (out, err)
        lines = _timeline(out)
        assert lines[-1] == (
            f"{51 - shown} more ([output].allow_full = false; "
            "narrow with --since, --verb or --agent-filter)"
        ), out
        assert [line.split()[1] for line in lines[:-1]] == ids[-shown:]

    _answer_without_proof(repo, ids)
    code, out, err = run_cli(repo, "approvals", "log", "--limit", "5")
    assert code == 0, (out, err)
    assert (
        "more warning(s) (cap locked by [output].allow_full = false; "
        "raise [output].max_rows to see more)" in out
    )

    assert run_cli(repo, "config", "output.max_rows", "20")[0] == 0
    code, out, err = run_cli(repo, "approvals", "log", "--limit", "5")
    assert code == 0, (out, err)
    assert "46 more (increase --limit (up to [output].max_rows=20))" in out
    assert "more warning(s) (increase --limit (up to [output].max_rows=20))" in out


def test_the_default_uses_output_max_rows_and_zero_lists_everything(repo):
    ids = _requests(repo)
    assert run_cli(repo, "config", "output.max_rows", "5")[0] == 0
    _assert_newest_five(repo, ids)

    code, out, err = run_cli(repo, "approvals", "log", "--limit", "0")
    assert code == 0, (out, err)
    lines = _timeline(out)
    assert [line.split()[1] for line in lines] == ids
    assert "more (use --limit" not in lines[-1]


def test_a_negative_limit_is_refused(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "log", "--limit", "-1")
    assert code != 0
    assert "limit must be 0 (all) or a positive count" in out + err


def test_the_audit_reuses_the_events_it_folded(repo, monkeypatch):
    _requests(repo, 3)
    monkeypatch.setattr(_base, "_run_ticks", lambda *args: None)
    reads = {"count": 0}
    real = EventLog.read_all

    def counted(self, *args, **kwargs):
        reads["count"] += 1
        return real(self, *args, **kwargs)

    monkeypatch.setattr(EventLog, "read_all", counted)
    # An explicit agent: a derived one first reads the tree-identity log (Be23b4ac523), a read of the
    # identity step, not of the audit this counts.
    out = API.approvals_log(repo, agent="auditor")
    assert out.exit == 0
    assert reads["count"] == 1


def test_a_derived_identity_load_reads_and_folds_the_log_once(repo, monkeypatch):
    """B392062475c / Be23b4ac523: a tree-derived name read the log a second time, and folded it,
    to find the lease of the tree it stands in; it reads the State the load folded."""
    from ddflow.core import model

    _requests(repo, 3)
    monkeypatch.setattr(_base, "_run_ticks", lambda *args: None)
    reads = {"count": 0, "folds": 0}
    real_read, real_fold = EventLog.read_all, model.fold

    def counted(self, *args, **kwargs):
        reads["count"] += 1
        return real_read(self, *args, **kwargs)

    def folded(*args, **kwargs):
        reads["folds"] += 1
        return real_fold(*args, **kwargs)

    monkeypatch.setattr(EventLog, "read_all", counted)
    monkeypatch.setattr(_base, "fold", folded)
    assert API.approvals_log(repo).exit == 0  # no agent: the identity is derived from the tree
    assert reads["count"] == 1 and reads["folds"] == 1, reads
