"""AA-approvals-settle: `approvals settle` attests the answered, records the person's answer as
their prompt, and prints one message per waiting agent. It never approves anything itself."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from approvals_policy_support import choose_window
from conftest import run_cli

from ddflow.api import approvals_settle as AS
from ddflow.core import outcome
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors
from ddflow.services.approvals import harness
from ddflow.services.ask import engine as E

CMD = E.Command("fixture.inspect", "prompt", 1, use_ttl_s=3600)
REAL_ATTEST = harness.attest
PERSON = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))


def _ask(log, cfg, name, who=None):
    lg = EventLog(log.root, who) if who else log
    return E.request(
        lg,
        cfg,
        subject=f"fixture.inspect:{name}",
        digest=E.digest_of(name),
        text=f"approve {name}",
        command=CMD,
    ).id


def _row(log, ask_id):
    return asks_of(fold(log.read_all(), strict=False))[ask_id]


def _prompts(log):
    return [e for e in log.read_all() if e.kind == "session.prompt"]


@pytest.fixture
def chat(monkeypatch):
    """The harness transcript: ids in `answers` hold the person's chat answer."""
    answers: dict[str, str] = {}

    def attest(lg, cfg, ask_id, **_k):
        if ask_id not in answers:
            return False, harness.WAITING + "no answer"
        row = _row(lg, ask_id)
        E.answer(lg, cfg, ask_id, answers[ask_id], actor=PERSON, digest=row["digest"])
        return True, f"{ask_id} attested"

    monkeypatch.setattr(harness, "attest", attest)
    return answers


def test_settle_attests_records_the_answer_and_messages_each_agent(repo, cfg, chat):
    log = EventLog(repo, "bot")
    a, b = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "b", "ann")
    waiting = _ask(log, cfg, "c", "zed")
    chat.update({a: "approved", b: "denied"})
    out = AS.approvals_settle(repo, agent="bot")
    assert out.exit == outcome.OK, out.reason
    assert set(out.data["id"]) == {a, b} and out.data["waiting"] == [waiting]
    assert _row(log, a)["outcome"] == "approved" and _row(log, b)["outcome"] == "denied"
    assert _row(log, waiting)["state"] == "pending"
    msgs = out.data["messages"]
    assert msgs[0].startswith("to ann:") and b in msgs[0] and "denied" in msgs[0]
    assert msgs[1].startswith("to zed:") and "spend it at once" in msgs[1] and a in msgs[1]
    assert "usable for 1 h" in msgs[1]
    words = " ".join(str(e.data) for e in _prompts(log))
    assert a in words and "approved" in words and b in words and "denied" in words


def test_nothing_answered_records_nothing_and_exits_nothing_to_do(repo, cfg, chat):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a")
    out = AS.approvals_settle(repo, [one], agent="bot")
    assert out.exit == outcome.NOTHING
    assert _row(log, one)["state"] == "pending" and not _prompts(log)


def test_a_policy_approval_is_not_a_persons_answer_and_is_refused(repo, cfg, chat):
    log = EventLog(repo, "bot")
    policy = E.record_policy(
        log, cfg, subject="fixture.inspect:p", digest=E.digest_of("p"), text="fixture",
        command=CMD, rule_id="fixture", agent="bot", consume=False,
    )  # fmt: skip
    out = AS.approvals_settle(repo, [policy], agent="bot")
    assert out.exit == outcome.REFUSED and "not answered by a person" in out.reason
    assert not _prompts(log) and not out.data["messages"]


def test_an_answer_recorded_earlier_is_messaged_but_not_recorded_twice(repo, cfg, chat):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a")
    chat[one] = "approved"
    AS.approvals_settle(repo, [one], agent="bot")
    before = len(_prompts(log))
    again = AS.approvals_settle(repo, [one], agent="bot")
    assert again.exit == outcome.OK and again.data["messages"]
    assert again.data["recorded"] == [] and len(_prompts(log)) == before


def test_settle_never_approves_by_itself(repo, cfg, chat):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a")
    AS.approvals_settle(repo, agent="bot")
    assert _row(log, one)["state"] == "pending" and _row(log, one)["outcome"] == ""


def test_cli_settle_is_wired(repo, cfg):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "settle", agent="bot")
    assert code == 2, (out, err)


def test_the_spend_window_is_the_one_recorded_on_the_request(repo, cfg, chat):
    log = EventLog(repo, "bot")
    short = E.request(
        log, cfg, subject="fixture.inspect:s", digest=E.digest_of("s"), text="s",
        command=E.Command("fixture.inspect", "prompt", 1, use_ttl_s=900),
    ).id  # fmt: skip
    forever = E.request(
        log, cfg, subject="fixture.inspect:f", digest=E.digest_of("f"), text="f",
        command=E.Command("fixture.inspect", "prompt", 1, use_ttl_s=0),
    ).id  # fmt: skip
    chat.update({short: "approved", forever: "approved"})
    out = AS.approvals_settle(repo, agent="bot")
    by = {m.split("request ")[1].split(" ")[0]: m for m in out.data["messages"]}
    assert "usable for 15 min" in by[short] and "usable with no expiry" in by[forever]


def test_an_answer_attested_elsewhere_and_never_recorded_is_recorded_once(repo, cfg, chat):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a")
    E.answer(log, cfg, one, "approved", actor=PERSON, digest=E.digest_of("a"))
    assert not _prompts(log)
    AS.approvals_settle(repo, [one], agent="bot")
    AS.approvals_settle(repo, [one], agent="bot")
    assert len([p for p in _prompts(log) if f"[{one}]" in str(p.data)]) == 1


def test_cli_prints_the_settled_lines_beside_a_partial_refusal(
    repo, cfg, chat, monkeypatch, capsys
):
    from ddflow.surfaces.commands import approvals as CMDS

    log = EventLog(repo, "bot")
    good, locked = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "b", "ann")
    chat[good] = "approved"
    real = harness.attest
    monkeypatch.setattr(
        harness, "attest",
        lambda lg, c, i, **k: (False, "needs a typed answer") if i == locked else real(lg, c, i, **k),
    )  # fmt: skip

    ctx = SimpleNamespace(json=False, repo=repo, requested_agent="bot", out=print)
    code = CMDS.cmd_approvals_settle(SimpleNamespace(ids=[]), ctx)
    seen = capsys.readouterr()
    assert code == outcome.REFUSED and "to zed:" in seen.out and "needs a typed answer" in seen.err


def test_an_answer_another_settle_recorded_meanwhile_is_not_recorded_again(repo, cfg, chat):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a")
    chat[one] = "approved"
    log.append("session.prompt", "s1", {"text": f"[{one}] approved", "item": ""})
    out = AS.approvals_settle(repo, [one], agent="bot")
    assert out.exit == outcome.OK and out.data["recorded"] == []
    assert len(_prompts(log)) == 1


def test_racing_first_records_exactly_one(repo, cfg, chat):
    import threading

    one = _ask(EventLog(repo, "bot"), cfg, "a")
    chat[one] = "approved"
    E.answer(EventLog(repo, "bot"), cfg, one, "approved", actor=PERSON, digest=E.digest_of("a"))
    row = _row(EventLog(repo, "bot"), one)
    barrier, got = threading.Barrier(4), []

    def settle(i):
        lg = EventLog(repo, f"racer{i}")
        barrier.wait()
        got.append(AS._record(lg, cfg, [row], f"racer{i}"))

    threads = [threading.Thread(target=settle, args=(i,)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(len(g) for g in got) == 1
    assert len([p for p in _prompts(EventLog(repo, "bot")) if f"[{one}]" in str(p.data)]) == 1


def test_a_denial_tells_the_agent_not_to_run_it(repo, cfg, chat):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a", "zed")
    chat[one] = "denied"
    out = AS.approvals_settle(repo, agent="bot")
    assert "do not run the command" in out.data["messages"][0]
    assert "spend it" not in out.data["messages"][0] and "usable" not in out.data["messages"][0]


def test_an_attest_refusal_is_reported_beside_a_settled_request(repo, cfg, chat, monkeypatch):
    log = EventLog(repo, "bot")
    good, locked = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "b", "ann")
    chat[good] = "approved"
    real = harness.attest

    def attest(lg, c, ask_id, **k):
        if ask_id == locked:
            return False, "needs a typed answer (T3) and the chat opt-in is off"
        return real(lg, c, ask_id, **k)

    monkeypatch.setattr(harness, "attest", attest)
    out = AS.approvals_settle(repo, agent="bot")
    assert out.exit == outcome.REFUSED and out.data["waiting"] == []
    assert out.data["refused"] == [
        {"id": locked, "reason": "needs a typed answer (T3) and the chat opt-in is off"}
    ]
    assert out.data["id"] == [good] and out.data["messages"]  # the good one is still messaged


def test_an_equivalent_request_closed_by_the_winner_is_not_a_refusal(repo, cfg, chat):
    log = EventLog(repo, "bot")
    first, twin = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "a", "ann")
    chat[first] = "approved"
    out = AS.approvals_settle(repo, [first, twin], agent="bot")
    assert out.exit == outcome.OK, out.reason
    assert out.data["refused"] == []
    assert any(
        m.startswith("to ann:") and first in m and "closed" in m for m in out.data["messages"]
    )


def test_prompt_logging_off_records_nothing_and_says_so(repo, cfg, chat):
    run_cli(repo, "init")
    conf = repo / ".ddflow" / "config.toml"
    conf.write_text(conf.read_text().replace("[session]\n", "[session]\nlog_prompts = false\n", 1))
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a")
    chat[one] = "approved"
    out = AS.approvals_settle(repo, agent="bot")
    assert out.exit == outcome.OK and out.data["recorded"] == []
    assert out.data["recording"].startswith("off")
    assert "not recorded" in out.data["text"]
    assert not _prompts(log) and not [e for e in log.read_all() if e.kind == "session.started"]


def test_a_closure_by_a_spent_winner_says_to_file_a_new_request(repo, cfg, chat):
    log = EventLog(repo, "bot")
    first, twin = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "a", "ann")
    chat[first] = "approved"
    AS.approvals_settle(repo, [first], agent="bot")
    log.append("ask.consumed", first, {"id": first, "by": "zed"})  # the winner is spent
    out = AS.approvals_settle(repo, [first, twin], agent="bot")
    closure = next(m for m in out.data["messages"] if m.startswith("to ann:"))
    assert "file a new request" in closure and "use that one" not in closure


def test_a_window_is_stale_only_after_its_last_second():
    from ddflow.core import clock

    t = clock.now_utc().timestamp()
    at = lambda s: {"use_ttl_s": 100, "answered_at": clock.iso_at(t - s)}  # noqa: E731
    assert not AS._stale(at(99)) and AS._stale(at(101))
    assert not AS._stale({"use_ttl_s": 0, "answered_at": clock.iso_at(t - 10**6)})


# -- the asker is woken (B178118ded3) ---------------------------------------------------------


def _inbox(repo, agent):
    from ddflow.config import Config
    from ddflow.services import inbox as IB

    return [m.text for m in IB.pending(repo, agent, ttl_s=Config.load(repo).lease.inbox_ttl_s)]


def test_settle_leaves_the_asker_a_message_in_its_inbox(repo, cfg, chat):
    run_cli(repo, "init")
    one = _ask(EventLog(repo, "bot"), cfg, "a", "zed")
    chat[one] = "approved"
    assert AS.approvals_settle(repo, agent="bot").exit == outcome.OK
    assert [t for t in _inbox(repo, "zed") if one in t], _inbox(repo, "zed")


def test_settle_rings_once_and_prints_what_became_of_an_ended_lane(repo, cfg, chat, monkeypatch):
    rung = []
    monkeypatch.setattr(AS, "ring", lambda r: rung.append(r) or ["resumed lane L on T1"], False)
    log = EventLog(repo, "bot")
    assert AS.approvals_settle(repo, agent="bot").exit == outcome.NOTHING and not rung
    for name in ("a", "b"):
        chat[_ask(log, cfg, name, "zed")] = "approved"
    out = AS.approvals_settle(repo, agent="bot")
    assert len(rung) == 1
    assert "resumed lane L on T1" in out.data["text"].splitlines()


# -- the standing window is reported (B00d5d8c9cd) ---------------------------------------------


def _window_config(repo, on):
    """The project's config with the standing window's rules on or off, for the fixture command."""
    run_cli(repo, "init")
    approvals = ["standing_verbs = ['fixture.inspect']", "standing_window_s = 86400"]
    if on:
        approvals.append(f"policy = {list(harness.WINDOW_CHOICE_POLICY)}")
    conf = repo / ".ddflow" / "config.toml"
    conf.write_text("\n".join([conf.read_text(), "[approvals]", *approvals, ""]))


@pytest.mark.parametrize("case", ["enabled", "overridden", "failed", "failed-but-open"])
def test_settle_says_what_became_of_the_standing_window(repo, cfg, chat, monkeypatch, case):
    """`attest` writes one config layer: written is not open when another layer overrides it."""
    _window_config(repo, on=case in ("enabled", "failed-but-open"))
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a", "zed")
    label = harness.window_label(one)
    monkeypatch.setattr(
        harness, "find",
        lambda c, row, typed_only=False: harness.Attested(
            tool_use_id="tool-1", answer=label, at="now", file="chat.jsonl"
        ),
    )  # fmt: skip
    monkeypatch.setattr(harness, "attest", REAL_ATTEST)
    monkeypatch.setitem(E.LEVEL_VERIFIERS, harness.VIA, lambda row, c: True)
    error = "the config is locked" if case.startswith("failed") else ""
    monkeypatch.setattr(harness.CW, "apply_edit", lambda *a, **k: SimpleNamespace(error=error))

    out = AS.approvals_settle(repo, [one], agent="bot")

    assert out.exit == outcome.OK, out.reason
    said = out.data["window"][one]
    assert ("could not be enabled: the config is locked" in said) == case.startswith("failed")
    assert ("24h" in said) != case.startswith("failed")
    assert ("not open now" in said) == (case in ("overridden", "failed"))
    assert ("open until " in said) == (case in ("enabled", "failed-but-open")), (
        "the end as the whole config has it"
    )
    assert f"{one}: {said}" in out.data["text"].splitlines()
    assert [e.data["text"] for e in _prompts(log)] == [f"[{one}] {label}"]


@pytest.mark.parametrize("on", [True, False], ids=["open", "not-open"])
def test_a_window_chosen_in_an_answer_attested_earlier_is_reported_too(repo, cfg, chat, on):
    _window_config(repo, on)
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a", "zed")
    row = _row(log, one)
    choose_window(log, cfg, one, row["digest"])
    out = AS.approvals_settle(repo, [one], agent="bot")
    assert out.exit == outcome.OK, out.reason
    said = out.data["window"][one]
    assert said.startswith("open until ") if on else "not open now" in said
    assert f"{one}: {said}" in out.data["text"].splitlines()


def test_a_plain_approval_says_nothing_of_a_window(repo, cfg, chat):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "a")
    chat[one] = "approved"
    out = AS.approvals_settle(repo, agent="bot")
    assert out.data["window"] == {} and "window" not in out.data["text"].replace("usable", "")


# -- a hand-written answer is nobody's (Ba51d7f6f4d) -------------------------------------------


def _forge(log, ask_id, outcome, supersedes=(), **claims):
    """An `ask.answered` event as an agent could append it by hand."""
    log.append(
        "ask.answered",
        ask_id,
        {
            "id": ask_id, "digest": _row(log, ask_id)["digest"], "by": "harness:x", "human": True,
            "level": 1, "outcome": outcome, "via": "harness", "source": "credential",
            "role": "operator", "proof": "invented", "coded": False,
            "supersedes": list(supersedes), **claims,
        },
    )  # fmt: skip
    assert _row(log, ask_id)["state"] == "answered", "the premise: the row reads as answered"


@pytest.mark.parametrize("kind", ["approval", "question"])
def test_an_answer_whose_proof_does_not_hold_is_refused_and_recorded_nowhere(repo, cfg, chat, kind):
    from ddflow.services.approvals import question as Q

    log = EventLog(repo, "bot")
    if kind == "approval":
        one = _ask(log, cfg, "a", "zed")
    else:
        one = Q.file(
            EventLog(repo, "zed"),
            cfg,
            agent="zed",
            text="Which one?",
            options=["left", "right"],
            now=time.time(),
        ).id
    _forge(log, one, "approved" if kind == "approval" else "left")
    out = AS.approvals_settle(repo, [one], agent="bot")
    assert out.exit == outcome.REFUSED and "proves" in out.reason, out.reason
    assert out.data["messages"] == [] and not _prompts(log)


def test_a_forged_answer_wakes_nobody_when_a_real_one_does(repo, cfg, chat):
    run_cli(repo, "init")
    log = EventLog(repo, "bot")
    good, forged = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "b", "ann")
    chat[good] = "approved"
    _forge(log, forged, "approved")
    out = AS.approvals_settle(repo, [good, forged], agent="bot")
    assert out.data["id"] == [good] and [r["id"] for r in out.data["refused"]] == [forged]
    assert _inbox(repo, "zed") and not _inbox(repo, "ann")


@pytest.mark.parametrize(
    "claims",
    [{}, {"policy": True}, {"policy": True, "via": "policy"}, {"via": "policy"}],
    ids=["person", "person-and-rule", "both-over-policy", "person-over-policy"],
)
def test_a_forged_winner_wakes_neither_its_asker_nor_the_request_it_closed(repo, cfg, chat, claims):
    run_cli(repo, "init")
    log = EventLog(repo, "bot")
    forged, twin = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "a", "ann")
    other = _ask(log, cfg, "b", "bob")
    _forge(log, forged, "approved", supersedes=[twin], **claims)
    assert _row(log, twin)["state"] == "superseded", "the premise: the forged answer closed it"
    chat[other] = "approved"
    out = AS.approvals_settle(repo, [other, forged], agent="bot")
    assert out.data["id"] == [other] and [r["id"] for r in out.data["refused"]] == [forged]
    assert _inbox(repo, "bob") and not _inbox(repo, "zed") and not _inbox(repo, "ann")


@pytest.mark.parametrize("via", ["harness", "signed"])
def test_the_proof_check_of_a_channel_is_there_in_a_fresh_process(via):
    """Each channel registers its check when it is imported; whoever asks for a proof must not
    depend on somebody having imported it."""
    import subprocess
    import sys

    code = f"""
import contextlib
from ddflow.config import Config
from ddflow.services.approvals import question as Q
from ddflow.services.ask import engine as E
assert {via!r} not in E.LEVEL_VERIFIERS, "the premise: nothing has imported the channel"
row = dict(id="Q1", human=True, source="credential", via={via!r}, level=1, type="approval")
with contextlib.suppress(KeyError):  # the row is no whole record: only the look-up matters
    Q.unproven(row, Config())
assert {via!r} in E.LEVEL_VERIFIERS
"""
    got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300)
    assert got.returncode == 0, got.stderr


@pytest.mark.parametrize("claims_window", [False, True])
def test_a_plain_approval_does_not_prove_a_window(cfg, monkeypatch, claims_window):
    """The proof of `Approve <id>` holds for that answer only: a row that borrows it and says the
    person also opened the standing window is not proven."""
    plain = harness.Attested(
        tool_use_id="tool-1", answer=harness.labels("Q1")[0], at="now", file="chat.jsonl"
    )
    monkeypatch.setattr(harness, "find_all", lambda c, row: [plain])
    row = {"id": "Q1", "type": "approval", "proof": "tool-1", "outcome": "approved"}
    assert harness.verify({**row, "opened_window": claims_window}, cfg) is not claims_window


def test_a_request_closed_by_one_that_was_never_approved_is_no_news(repo, cfg):
    """An `ask.withdrawn` written by hand can name any request as the winner."""
    from ddflow.services.approvals import wake as W

    log = EventLog(repo, "bot")
    winner, twin = _ask(log, cfg, "a", "zed"), _ask(log, cfg, "a", "ann")
    log.append("ask.withdrawn", winner, {"id": winner, "by": "zed"})
    log.append("ask.withdrawn", twin, {"id": twin, "by": "x", "superseded_by": winner})
    rows = asks_of(fold(log.read_all(), strict=False))
    assert rows[twin]["state"] == "superseded", "the premise"
    assert not W._believed(rows, rows[twin], cfg)


def test_an_approval_of_another_command_closes_nothing(repo, cfg, chat):
    """A hand-written withdrawal points a request at a genuine approval of something else."""
    from ddflow.services.approvals import wake as W

    log = EventLog(repo, "bot")
    other, mine = _ask(log, cfg, "b", "zed"), _ask(log, cfg, "a", "ann")
    chat[other] = "approved"
    log.append("ask.withdrawn", mine, {"id": mine, "by": "x", "superseded_by": other})
    out = AS.approvals_settle(repo, [other, mine], agent="bot")
    assert out.data["id"] == [other] and [r["id"] for r in out.data["refused"]] == [mine]
    rows = asks_of(fold(log.read_all(), strict=False))
    assert not W._believed(rows, rows[mine], cfg)


def test_a_question_proves_no_window(cfg, monkeypatch):
    chat_answer = harness.Attested(tool_use_id="tool-1", answer="left", at="now", file="c.jsonl")
    monkeypatch.setattr(harness, "find_all", lambda c, row: [chat_answer])
    row = {
        "id": "Q1",
        "type": "question",
        "proof": "tool-1",
        "outcome": "left",
        "options": ["left"],
    }
    assert harness.verify(row, cfg) and not harness.verify({**row, "opened_window": True}, cfg)
