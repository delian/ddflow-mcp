"""The rest of `test_approvals_harness`: split off to keep each test file under the size ratchet."""
# ruff: noqa: F811 -- the fixtures are imported, then named as parameters

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from conftest import run_cli
from test_approvals_harness import (  # noqa: F401 -- fixtures of the head file
    _a_person,
    _answered,
    _approved_row,
    _asked,
    _canon,
    _file,
    _kilo_cfg,
    _kilo_db,
    _kilo_question,
    _kilo_text,
    _question,
    _state,
    cfg,
    log,
)

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import harness as H
from ddflow.services.ask import engine as E


def test_ask_refuses_a_verb_that_chat_can_never_approve(log, cfg, repo):
    from ddflow.api import approvals_harness as AH

    run_cli(repo, "init")
    t3 = _file(log, cfg, _canon(verb="config.reviewer_command", item="", target=""))
    out = AH.approvals_ask(repo, t3["id"], agent="bot")
    assert out.exit == 3 and "never approved over chat" in out.reason


# -- the Kilo channel (RA-channel-harness + Kilo's SQLite store, not JSONL) -------------------


def test_a_kilo_question_answer_attests_and_the_agent_spends_it(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "kilo:prt_1"
    assert E.verified_level(got, cfg) == 2
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_a_kilo_deny_label_denies(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    _, no = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], no)])
    assert H.attest(log, cfg, row["id"])[0]
    got = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert not got.ok and "denied" in got.message


def test_a_kilo_text_part_is_not_an_answer(log, cfg):
    """The agent's own word in Kilo is a text part, not a `question` tool part: never an answer."""
    row = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_text(f"Approve {row['id']}")])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_kilo_uncompleted_question_is_not_an_answer(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_question(row["text"], None, status="in_progress")])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_malformed_kilo_part_does_not_crash(log, cfg):
    """A `question` part whose metadata is a list, not a dict (the reviewer's crafted row)
    must degrade to WAITING, never raise."""
    row = _file(log, _kilo_cfg(cfg))
    bad = {
        "id": "prt_bad",
        "data": {
            "type": "tool",
            "tool": H.KILO_TOOL,
            "callID": "call_bad",
            "state": {
                "status": "completed",
                "input": {"questions": [{"question": row["text"]}]},
                "metadata": [["yes"]],
            },
        },
    }
    _kilo_db(cfg, [bad])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_kilo_answer_to_another_request_cannot_be_replayed(log, cfg):
    first = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_question(first["text"], H.labels(first["id"])[0])])
    second = _file(log, cfg, _canon(item="T2"))
    assert not H.attest(log, cfg, second["id"])[0]


def test_a_kilo_question_answer_never_satisfies_a_t3_verb(log, cfg):
    t3 = _file(log, _kilo_cfg(cfg), _canon(verb="config.reviewer_command", item="", target=""))
    _kilo_db(cfg, [_kilo_question(t3["text"], H.labels(t3["id"])[0])])
    ok, message = H.attest(log, cfg, t3["id"])
    assert not ok and "never approved over chat" in message


def test_a_kilo_answer_holds_only_while_the_part_is_there(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    path = _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    assert H.attest(log, cfg, row["id"])[0]
    got = asks_of(_state(log))[row["id"]]
    assert E.verified_level(got, cfg) == 2
    path.unlink()  # the proof is gone (or never was)
    assert E.verified_level(got, cfg) == 1


def test_the_newest_answer_across_both_channels_wins(log, cfg):
    """The age sort in find_all: the person answered once in Claude (older) and once in Kilo
    (older still); find must return the NEWEST, whichever channel held it (roborev finding:
    the sort's own defect class needed a regression test)."""
    root = Path(cfg.approvals.transcript_dirs[0]).parent
    kilo = root / "kilo.db"
    claude = root / "claude"
    cfg.approvals.transcript_dirs = [str(claude), str(kilo)]

    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])

    con = sqlite3.connect(kilo)
    con.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
        "time_created INTEGER NOT NULL, data TEXT NOT NULL)"
    )
    part = _kilo_question(row["text"], yes)
    con.execute(
        "INSERT INTO part (id, session_id, time_created, data) VALUES (?, ?, ?, ?)",
        (part["id"], "ses_test", 1000, json.dumps(part["data"])),  # 1970: oldest
    )
    con.commit()
    con.close()

    cdir = claude / "slug"
    cdir.mkdir(parents=True)
    (cdir / "s1.jsonl").write_text(
        "\n".join(json.dumps(r) for r in [_asked(row["text"]), _answered(row["text"], yes)]) + "\n"
    )
    assert H.find(cfg, row).tool_use_id == "U1"  # 2026-10-23 > 1970: the newer Claude answer


def test_an_answer_in_kilo_to_the_canonical_ask_is_auto_attested_to_approved(log, cfg):
    """The auto-attest loop (B3068414423): after the operator answers the surfaced CANONICAL
    question in Kilo, `attest_pending` attests it without the agent naming the id -- a chat
    answer alone flips the request to approved, no terminal, no `--all` approve."""
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "kilo:prt_1"
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_auto_attest_leaves_a_request_without_an_answer_pending(log, cfg):
    """Auto-attest waits, never invents: a pending request with no transcript answer is not
    attested, and the run reports it still waiting."""
    row = _file(log, _kilo_cfg(cfg))
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and not r["ok"] for r in results)
    assert asks_of(_state(log))[row["id"]]["state"] == "pending"


def test_a_free_text_question_answered_in_kilo_is_auto_attested(log, cfg):
    """B031f8330d6: a QUESTION ask (free text) answered in the Kilo `question` part with the
    CANONICAL surfaced text (the id embedded) is found by `scan_kilo` and auto-attested by
    `attest_pending` -- a chat answer alone answers it, no terminal and no `approve --all`.
    Before the fix `find_all` scanned `row['text']` (no id), so `scan_kilo`'s id filter matched
    nothing and the request stayed pending."""
    row = _question(log, _kilo_cfg(cfg))
    surfaced = H._surfaced_question(row)  # the canonical payload question text
    assert surfaced == f"{row['text']} [{row['id']}]"
    _kilo_db(cfg, [_kilo_question(surfaced, "red")])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == E.ANSWERED_WORD and got["answer"] == "red"
    assert H.verify(got, cfg)


def test_a_multiple_choice_question_answered_in_kilo_is_auto_attested(log, cfg):
    """B031f8330d6: a QUESTION ask WITH options, answered in Kilo, is auto-attested too: the
    selected option becomes the outcome, the answer stays empty, and `verify` passes against
    that convention over the Kilo channel (not only the JSONL channel)."""
    row = _question(log, _kilo_cfg(cfg), options=("red", "blue"))
    surfaced = H._surfaced_question(row)
    _kilo_db(cfg, [_kilo_question(surfaced, "red")])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "red" and got["answer"] == ""
    assert H.verify(got, cfg)


def test_a_question_answered_in_the_words_of_the_window_opens_none(log, cfg):
    """Free text is whatever the person typed. A question offers no window, so the words of that
    choice are its answer and nothing else: proven, and no setting is written."""
    row = _question(log, _kilo_cfg(cfg))
    words = H.window_label(row["id"])
    _kilo_db(cfg, [_kilo_question(H._surfaced_question(row), words)])
    (got,) = H.attest_pending(log, cfg, repo=log.root)
    assert got["ok"] and "window" not in got["message"], got
    held = asks_of(_state(log))[row["id"]]
    assert held["answer"] == words and held["opened_window"] is False
    assert H.verify(held, cfg)
    assert not (log.root / ".ddflow" / "config.toml").exists()


def test_attest_all_over_the_cli_auto_attests(log, cfg, repo):
    """`ddflow approvals attest --all`: one agent-run call after the operator answers attests
    every pending request whose canonical question is answered, no id named."""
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
    """`ddflow approvals attest` with no id and no --all returns a usage refusal, never a parse
    error that silently attests an empty id (review finding)."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "attest", agent="bot")
    assert code == 3 and "request id" in err, (out, err)


def test_attest_all_with_a_positional_id_is_refused(log, cfg, repo):
    """`ddflow approvals attest --all <id>` is refused, not silently ignoring the id (the guard
    mirrors `approve --all` with ids; roborev/round-3 finding)."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "attest", "--all", "Qwhatever", agent="bot")
    assert code == 3 and "--all" in err, (out, err)


def test_attest_all_reports_a_refused_request_beside_an_attested_one(log, cfg, repo):
    """`attest --all` is not an overall success when one answered request attests and another
    is refused: the refusal is reported, never dropped behind the ok (review finding)."""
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


def test_harness_imports_no_http_roots_and_holds_no_http_home_entry():
    """Regression for Baf66b3bd2b: the harness channel reads Kilo's transcript store through
    ``infra.docindex``, not ``sqlite3``/``urllib``, so ``harness.py`` imports no
    ``urllib``/``http``/``socket`` and the http-home ratchet holds no entry for it. A stale
    entry (listed but no matching import) reds ``test_import_contracts``; a re-added import
    belongs in ``ddflow.adapters.http``, never here."""
    import ast
    import tomllib

    here = Path(__file__).resolve().parents[1]
    harness = here / "ddflow" / "services" / "approvals" / "harness.py"
    roots = set()
    for node in ast.walk(ast.parse(harness.read_text("utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(n.name.split(".")[0] for n in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    assert not roots & {"urllib", "http", "socket"}, (
        f"{harness.name} imports {sorted(roots & {'urllib', 'http', 'socket'})}; "
        "the harness channel reads the transcript through infra.docindex, not the network"
    )
    baseline = tomllib.loads(
        (here / "tests" / "guard_baselines" / "importlinter-http-home.toml").read_text("utf-8")
    )
    stale = [
        e
        for e in baseline["ignore_imports"]
        if e.split(" -> ")[0] == "ddflow.services.approvals.harness"
    ]
    assert not stale, f"stale http-home entry for a module that imports none of it: {stale}"


def test_a_reply_proof_resolves_its_harness_from_descriptor_transcript_roots(tmp_path, monkeypatch):
    """The harness a legacy or namespaced reply proof names is read from the descriptors'
    transcript roots, not a name written in the code: any id works, a foreign root does not."""
    root = tmp_path / "sessions"
    root.mkdir()
    rollout = root / "rollout-1.jsonl"
    rollout.write_text("{}\n")
    monkeypatch.setattr(
        H.harnessreg,
        "load",
        lambda: [SimpleNamespace(id="acme", transcripts=SimpleNamespace(root=(str(root),)))],
    )
    hit = H.Attested(
        tool_use_id=f"{H.CODEX_WORK_QUESTION}:c1:0",
        answer="y",
        at="2026-10-23T10:00:02Z",
        file=str(rollout),
    )
    assert H._proves(hit, "acme:c1:0")
    assert H._proves(hit, hit.tool_use_id)  # legacy: the owner of the file's root
    assert not H._proves(hit, "other:c1:0")
    foreign = H.Attested(hit.tool_use_id, "y", hit.at, str(tmp_path / "rollout-2.jsonl"))
    assert not H._proves(foreign, hit.tool_use_id)


def test_a_reply_proof_naming_a_registered_non_owning_harness_is_refused(tmp_path, monkeypatch):
    mine, theirs = tmp_path / "mine", tmp_path / "theirs"
    mine.mkdir()
    theirs.mkdir()
    rollout = mine / "rollout-1.jsonl"
    rollout.write_text("{}\n")
    monkeypatch.setattr(
        H.harnessreg,
        "load",
        lambda: [
            SimpleNamespace(id="bad", transcripts=SimpleNamespace(root=("~nosuchuser-zz/x",))),
            SimpleNamespace(id="b", transcripts=SimpleNamespace(root=(str(theirs),))),
            SimpleNamespace(id="a", transcripts=SimpleNamespace(root=(str(mine),))),
        ],
    )
    hit = H.Attested(f"{H.CODEX_WORK_QUESTION}:c1:0", "y", "2026-10-23T10:00:02Z", str(rollout))
    assert H._proves(hit, "a:c1:0")
    assert not H._proves(hit, "b:c1:0")


def test_a_legacy_reply_proof_under_a_configured_dir_is_still_accepted(tmp_path, monkeypatch, cfg):
    d = tmp_path / "cfgdir"
    d.mkdir()
    rollout = d / "rollout-1.jsonl"
    rollout.write_text("{}\n")
    other = tmp_path / "elsewhere"
    monkeypatch.setattr(
        H.harnessreg,
        "load",
        lambda: [SimpleNamespace(id="acme", transcripts=SimpleNamespace(root=(str(other),)))],
    )
    cfg.approvals.transcript_dirs = [str(d)]
    hit = H.Attested(f"{H.CODEX_WORK_QUESTION}:c1:0", "y", "2026-10-23T10:00:02Z", str(rollout))
    assert H._proves(hit, hit.tool_use_id, cfg)
    assert not H._proves(hit, hit.tool_use_id)  # no configured dir, no descriptor root


def test_a_configured_dir_does_not_let_a_proof_borrow_another_harnesss_transcript(
    tmp_path, monkeypatch, cfg
):
    a_root, b_root = tmp_path / "a", tmp_path / "b"
    a_root.mkdir()
    b_root.mkdir()
    rollout = a_root / "rollout-1.jsonl"
    rollout.write_text("{}\n")
    monkeypatch.setattr(
        H.harnessreg,
        "load",
        lambda: [
            SimpleNamespace(id="a", transcripts=SimpleNamespace(root=(str(a_root),))),
            SimpleNamespace(id="b", transcripts=SimpleNamespace(root=(str(b_root),))),
        ],
    )
    cfg.approvals.transcript_dirs = [str(a_root)]
    hit = H.Attested(f"{H.CODEX_WORK_QUESTION}:c1:0", "y", "2026-10-23T10:00:02Z", str(rollout))
    assert H._proves(hit, "a:c1:0", cfg)
    assert not H._proves(hit, "b:c1:0", cfg)
