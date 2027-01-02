"""A lane that ends is asked about each refusal that no record of its run names
(RP-refusals-asked-at-the-end). Trial 6 ended with a refusal it knew of and had not filed.

It is an ask: the answer, the exit code and the act stay as they are."""

from __future__ import annotations

import json
import re
import shlex
from importlib import import_module
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.adapters import refusal_store as AS
from ddflow.api import refusal_ask as ASK
from ddflow.api import refusal_notes as RN
from ddflow.api.report import item_report
from ddflow.infra.log import EventLog
from ddflow.services import refusals as RF
from ddflow.services import refusals_open as RO

LANE = "lane-a"
REASON = (
    "T1 is not claimed by you: claim it first, the claim checks its files against those of others"
)
JOB = "ddflow job run T1 'ddflow complete T1'"


@pytest.fixture
def repo(tmp_path) -> Path:
    where = installed_project(
        tmp_path / "p", ["task", "add", "T1", "--title", "Widen the widget", "--globs", "a.py"]
    )
    assert run_cli(where, "claim", "T1", agent=LANE)[0] == 0
    return where


def _refuse(repo: Path, command: str = JOB, reason: str = REASON, who: str = LANE) -> str:
    RF.store(repo).add(AS.Refusal("2999-01-01T00:00:00Z", who, command, reason))
    return RO.ident(command, reason)


def _report(repo: Path, **kw) -> str:
    return item_report(repo, item="T1", **kw).data["text"]


def _bug(repo: Path, bid: str, summary: str) -> None:
    EventLog(repo, "earlier").append("bug.found", bid, {"summary": summary})


def _commands(text: str) -> list[list[str]]:
    lines = [x.strip() for x in text.splitlines()]
    return [shlex.split(x)[1:] for x in lines if " bug found " in x]


# -- the ask ------------------------------------------------------------------


@pytest.mark.parametrize("line", [("stop",), ("session", "end")])
def test_a_lane_that_ends_is_asked_about_what_was_refused(repo, line):
    rid = _refuse(repo)
    code, out, err = run_cli(repo, *line, agent=LANE)
    assert code == 0 and rid not in out, "what the command answers stays as it was"
    assert rid in err and "not claimed by you" in err and "ddflow job run T1" in err


def test_the_ask_reaches_a_json_reader_beside_the_body(repo):
    rid = _refuse(repo)
    code, out, err = run_cli(repo, "stop", "--json", agent=LANE)
    assert code == 0 and json.loads(out)["paused"] == ["T1"] and rid in err


def test_other_commands_and_a_run_without_refusals_ask_nothing(repo):
    assert "settle" not in run_cli(repo, "stop", agent=LANE)[2].lower()
    rid = _refuse(repo)
    assert rid not in run_cli(repo, "show", "T1", agent=LANE)[2]


def test_a_command_that_ends_nothing_does_not_load_the_search(repo):
    line = "import sys; from ddflow.surfaces.startup import main; main(sys.argv[1:]); "
    line += "print('ddflow.api.refusal_ask' in sys.modules, file=sys.stderr)"
    from _cli_helpers import _python

    said = _python(repo, ["-c", line, "--repo", str(repo), "show", "T1"], "show").stderr
    assert said.strip().endswith("False"), said


def test_a_stop_that_the_harness_makes_by_itself_asks_nobody(repo):
    rid = _refuse(repo)
    assert rid not in run_cli(repo, "stop", "--auto", agent=LANE)[2]


def test_over_mcp_the_ask_is_a_block_of_its_own_after_the_answer(repo):
    from ddflow.surfaces import mcp

    rid = _refuse(repo)
    params = {"name": "ddflow_stop", "arguments": {"as_agent": LANE}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    result = mcp.Server(repo).handle(msg)["result"]
    first, *rest = (c["text"] for c in result["content"])
    assert result["_meta"]["exit"] == 0 and rid not in first
    assert any(rid in x and "ddflow_bug" in x for x in rest)


def test_an_automatic_stop_over_mcp_asks_nobody_either(repo):
    from types import SimpleNamespace as NS

    from ddflow.surfaces.mcp import _refusals

    _refuse(repo)
    for auto, blocks in ((True, 1), (False, 2)):
        reply = {"result": {"_meta": {"exit": 0}, "content": [{"type": "text", "text": "{}"}]}}
        _refusals.note(repo, NS(name="ddflow_stop", args={"auto": auto}, agent=LANE), reply)
        assert len(reply["result"]["content"]) == blocks


def test_the_refusals_of_others_are_not_asked_of_this_lane(repo):
    rid = _refuse(repo, who="lane-b")
    assert rid not in ASK.ask(repo, LANE)


def test_an_ask_that_cannot_be_built_changes_nothing(repo, monkeypatch):
    _refuse(repo)

    def boom(*_a, **_kw):
        raise OSError("disk gone")

    monkeypatch.setattr(ASK.Config, "load", boom)
    assert RN.at_the_end(repo, LANE, "stop") == ""


def test_an_ask_that_cannot_be_loaded_or_shown_changes_nothing(repo, monkeypatch, capsys):
    from ddflow.surfaces import cli_parser as CP

    _refuse(repo)

    def missing(_name):
        raise ImportError("half an installation")

    with monkeypatch.context() as m:
        m.setattr(RN, "import_module", missing)
        assert RN.at_the_end(repo, LANE, "stop") == ""

    class Torn(Exception):
        """As the search index raises them: of no class that is caught by name."""

    def torn(*_a, **_kw):
        raise Torn("database disk image is malformed")

    with monkeypatch.context() as m:
        m.setattr(ASK, "ask", torn)
        assert RN.at_the_end(repo, LANE, "stop") == ""

    class Closed:
        def write(self, _text):
            raise BrokenPipeError("nobody reads this")

    monkeypatch.setattr(CP.sys, "stderr", Closed())
    CP._ask(repo, LANE, "stop")


def test_the_likeliest_open_bug_is_named_with_the_command_that_matches_it(repo):
    _bug(repo, "BOTHER", "the colour of the button is wrong in the dark theme")
    _bug(
        repo, "BJOB", "ddflow job run refuses complete: the item is not claimed by you after merge"
    )
    rid = _refuse(repo)
    text = ASK.ask(repo, LANE)
    assert "BJOB" in text and "BOTHER" not in text
    (command,) = _commands(text)
    assert run_cli(repo, *command)[0] == 0, command
    assert rid not in ASK.ask(repo, LANE), "settled by the very command that was shown"
    assert f"{rid}, matched to BJOB" in _report(repo)


@pytest.mark.parametrize(
    "command, verb",
    [
        ("ssh prod-host", "ssh"),
        ("git push origin main", "git"),
        ("ddflow similar secret-word", "ddflow similar"),
        ("ddflow_merge id=T1", "ddflow_merge"),
        ("/home/alice/bin/deploy --host internal", "a command"),
        ("./scripts/deploy.sh --prod", "a command"),
        ("GITLAB_TOKEN=secret git push", "a command"),
        ("--host internal", "a command"),
        ("", "a command"),
    ],
)
def test_no_word_that_may_be_an_argument_is_in_the_command_to_copy(command, verb):
    assert ASK._verb(command) == verb


def test_a_short_reason_offers_a_bug_only_when_it_is_really_alike(repo):
    _bug(repo, "BDEPLOY", "ddflow deploy was refused: blocked")
    _refuse(repo, "ddflow deploy T1", "blocked")
    assert "BDEPLOY" in ASK.ask(repo, LANE)


def test_a_bug_that_shares_a_few_words_is_not_offered_for_a_refusal_without_a_reason(repo):
    """Trial 6: a bug about a slow start was the likeliest for `ddflow job run`."""
    _bug(
        repo,
        "BSLOW",
        "Lane supervisor spends 3.5 CPU minutes on a job before ddflow starts the agent",
    )
    _refuse(repo, reason="")
    assert "BSLOW" not in ASK.ask(repo, LANE) and "--new" in ASK.ask(repo, LANE)


def test_the_endings_are_commands_and_tools_that_exist():
    from ddflow.surfaces.tools import TOOLS

    assert {f"ddflow_{e.replace(' ', '_')}" for e in RN.ENDINGS} <= set(TOOLS)


def test_a_closed_bug_is_not_offered(repo):
    _bug(
        repo, "BJOB", "ddflow job run refuses complete: the item is not claimed by you after merge"
    )
    EventLog(repo, "earlier").append("bug.invalid", "BJOB", {"reason": "x"})
    _refuse(repo)
    assert "BJOB" not in ASK.ask(repo, LANE)


def test_without_a_likely_bug_the_command_files_a_new_one(repo):
    rid = _refuse(repo)
    (command,) = _commands(ASK.ask(repo, LANE))
    assert "--new" in command and run_cli(repo, *command)[0] == 0
    assert ASK.ask(repo, LANE) == ""
    assert re.search(rf"{rid}, filed as B\w+", _report(repo))


def test_equal_refusals_are_one_and_a_long_list_says_what_it_leaves_out(repo):
    for _ in range(3):
        _refuse(repo)
    for n in range(ASK.SHOWN + 2):
        _refuse(repo, f"ddflow claim X{n}", f"X{n} is held")
    text = ASK.ask(repo, LANE)
    assert text.count("ddflow job run T1") <= 2 and "(3 times)" in text
    assert "3 more" in text and "ddflow report T1" in text


def test_the_command_to_copy_names_the_verb_and_leaves_its_arguments_out(repo):
    """What is filed is pushed; a refused line can name a host (operator, Q968ec1985e)."""
    _refuse(repo, "ddflow merge T1 --note secret-host", "ci has not passed")
    (command,) = _commands(ASK.ask(repo, LANE))
    assert "ddflow merge was refused: ci has not passed" in command[-1]
    assert "secret-host" not in command[-1]


@pytest.mark.parametrize(
    "told",
    [
        "`ddflow job run T1 'ddflow complete T1'` was refused before it ran",
        "exit 3: `not claimed by you after its merge, so claim it first and run`, although it landed",
    ],
)
def test_a_bug_that_tells_of_the_refusal_in_its_own_words_settles_it(repo, told):
    """Trial 6 filed two of its refusals that way, before anybody had shown it an id."""
    _refuse(
        repo, reason="T1 is not claimed by you after its merge, so claim it first and run again"
    )
    line = ("bug", "found", "--summary", "job run gives up", "--evidence", told)
    assert run_cli(repo, *line, agent=LANE)[0] == 0
    assert ASK.ask(repo, LANE) == ""


def test_a_bug_with_a_few_of_the_same_words_settles_nothing(repo):
    rid = _refuse(repo)
    line = ("bug", "found", "--summary", "the item T1 is not claimed by anyone in the list")
    assert run_cli(repo, *line, agent=LANE)[0] == 0
    assert rid in ASK.ask(repo, LANE)


def test_a_task_settles_a_refusal_only_by_its_id(repo):
    """A follow-up task may quote a command without being about its refusal."""
    rid = _refuse(repo)
    log = EventLog(repo, LANE)
    log.append("task.added", "T8", {"title": f"tidy up after {JOB}"})
    assert rid in ASK.ask(repo, LANE)
    log.append("task.added", "T9", {"title": f"let a landed item complete in a job ({rid})"})
    assert ASK.ask(repo, LANE) == "" and f"{rid}, filed as T9" in _report(repo)


def test_events_that_can_be_read_only_once_settle_the_same(repo):
    rid = _refuse(repo)
    EventLog(repo, LANE).append("task.added", "T8", {"title": f"tidy up after {JOB}"})
    events = EventLog(repo, LANE).read_all()

    def inside(_at, agent):
        return agent == LANE

    rows = RO.of_ddflow(RF.store(repo).read().rows, inside)
    assert [(r.id, r.settled) for r in RO.settled(rows, iter(events), inside)] == [(rid, "")]


def test_nothing_is_folded_or_searched_when_nothing_is_open(repo, monkeypatch):
    monkeypatch.setattr(ASK, "fold", lambda *_a, **_kw: pytest.fail("folded"))
    assert ASK.ask(repo, LANE) == ""


# -- a question answered "no" is no refusal -------------------------------------


FILED = "refusing: approval Q12ab34cd requested for 'merge.force' (T2): the operator approves it"


@pytest.mark.parametrize(
    "command, reason, outcome",
    [
        ("ddflow complete T1 --check", "3 unmet condition(s) for T1", AS.FAILED),
        ("ddflow review show T1 --gate critic", "no review with numbered findings", AS.FAILED),
        ("ddflow gate status T9", "no item 'T9'", AS.FAILED),
        ("ddflow show T9", "no item 'T9'", AS.FAILED),
        ("ddflow_review_show id=T1 gate=critic", "no review with numbered findings", AS.FAILED),
        ("ddflow_complete id=T1 check=true", "3 unmet condition(s) for T1", AS.FAILED),
        ("ddflow merge T1 --force --approval request", FILED, AS.REFUSED),
        ("ddflow merge T1 --approval=request", FILED, AS.REFUSED),
        ("ddflow_merge id=T1 approval=request", FILED, AS.REFUSED),
    ],
)
def test_a_question_and_a_filed_request_are_no_refusals(repo, command, reason, outcome):
    RN.note(repo, LANE, command, reason, outcome)
    assert RF.store(repo).read() is None or not RF.store(repo).read().rows


@pytest.mark.parametrize(
    "command, reason, outcome",
    [
        # refused, whatever was asked
        ("ddflow complete T1 --check", "T1 is held by another lane", AS.REFUSED),
        ("ddflow show T1", "this checkout is not yours", AS.REFUSED),
        ("ddflow_review_show id=T1", "this checkout is not yours", AS.REFUSED),
        # a check that stops an act
        ("ddflow hooks check-commit", "1 staged path(s) are not covered by a lease", AS.FAILED),
        ("ddflow gate verify T1 --gate ci", "the evidence does not hold", AS.FAILED),
        ("ddflow complete T1", "3 unmet condition(s) for T1", AS.FAILED),
        ("ddflow review triage T1 --probe 'run it with --check'", "no such test", AS.FAILED),
        ("ddflow_bug_found summary=--check", "it reads like B1", AS.FAILED),
        # a gate that asks a person by itself, and a request that was not filed
        ("ddflow merge T1", FILED, AS.REFUSED),
        ("ddflow merge T1 --approval request", "T1 has a failed gate", AS.REFUSED),
        ("ddflow merge T1 --approval Q12ab34cd", FILED, AS.REFUSED),
    ],
)
def test_what_was_refused_is_still_asked_about(repo, command, reason, outcome):
    RN.note(repo, LANE, command, reason, outcome)
    (row,) = RF.store(repo).read().rows
    assert row.command == command and RO.ident(row.command, row.reason) in ASK.ask(repo, LANE)


def test_the_shell_and_mcp_follow_the_same_rule(repo):
    from ddflow.surfaces import mcp

    assert run_cli(repo, "complete", "T1", "--check", agent=LANE)[0] == 1
    assert run_cli(repo, "show", "T9", agent=LANE)[0] == 1
    params = {"name": "ddflow_show", "arguments": {"id": "T9", "as_agent": LANE}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    assert mcp.Server(repo).handle(msg)["result"]["_meta"]["exit"] == 1
    assert RF.store(repo).read().rows == []
    assert run_cli(repo, "complete", "T1", agent=LANE)[0] == 3
    assert [r.outcome for r in RF.store(repo).read().rows] == [AS.REFUSED]


# -- what ddflow says beside a reason is not the reason ------------------------


CACHE = (
    "ddflow: warning: the temporary cache holds 1170740547 bytes, past [tmp].cache_max_bytes, and "
    + ("is kept: ddflow could not tell in the time it has whether a test run still uses it; " * 5)
)
REFUSED = "cannot close B1: the named test did not FAIL on the pre-fix tree"
WAITING = "ddflow: waiting for the events lock (5s so far, gives up after 30s). Held by pid 1"


def _said(repo: Path, stderr: str, stdout: str = "", code: int = 3, *flags: str) -> str:
    """The reason kept of a command that says these."""
    import sys

    from ddflow.surfaces import cli_parser as CP
    from ddflow.surfaces.registry import Notices

    typed = ["--repo", str(repo), "--agent", LANE, *flags, "heartbeat", "T1"]
    parser = CP.build_parser()

    def run(_args) -> int:
        print(stderr, end="", file=sys.stderr)
        print(stdout, end="")
        return code

    assert CP.answer(parser, CP.parse(parser, typed, typed), typed, run, Notices()) == code
    (row,) = RF.store(repo).read().rows
    return row.reason


@pytest.mark.parametrize("aside", [CACHE, WAITING, "NOTE: z", "RECALL: 1 lesson"])
def test_the_reason_is_kept_though_something_else_is_said_before_it(repo, aside):
    assert _said(repo, f"{aside}\n{aside}\n{REFUSED}\n") == REFUSED


def test_a_reason_on_stdout_is_found_beside_a_warning_on_stderr(repo):
    assert _said(repo, f"{CACHE}\n", f"{REFUSED}\n") == REFUSED


def test_the_reason_in_a_json_body_is_found_behind_a_warning(repo):
    body = json.dumps({"refusal": {"reason": f"{CACHE}\n{REFUSED}", "outcome": "refused"}})
    assert _said(repo, f"{CACHE}\n", body, 3, "--json") == REFUSED


@pytest.mark.parametrize(
    "said",
    [
        "ddflow: the call is refused: this checkout is not yours",
        "ddflow: refused: a warning: is no reason to stop",
        "ddflow: 1 staged path(s) are not covered by a lease you hold.",
        "warning: cannot push: protected branch",  # another tool's only explanation
        "note: the branch is locked",
    ],
)
def test_a_refusal_that_begins_like_ddflows_own_words_is_the_reason(repo, said):
    assert _said(repo, f"{said}\n", "checking the branch\n") == said, "not what stdout says"


def test_when_nothing_but_a_warning_was_said_it_is_kept(repo):
    assert _said(repo, "ddflow: warning: the log could not be read\n").startswith("ddflow: warning")


# -- settling with a reason ---------------------------------------------------


def test_a_written_reason_settles_a_refusal_and_the_report_shows_it(repo):
    rid = _refuse(repo)
    shown = next(x for x in ASK.ask(repo, LANE).splitlines() if " session note " in x)
    line = shown.replace(
        "<why the refusal was right>", "it was right, the item was finished already"
    )
    assert run_cli(repo, *shlex.split(line)[1:])[0] == 0
    assert ASK.ask(repo, LANE) == ""
    assert f"{rid}, the lane's reason: {rid}: it was right, the item was finished already" in (
        _report(repo)
    )


def test_one_note_gives_each_refusal_only_its_own_reason(repo):
    first = _refuse(repo)
    second = _refuse(repo, command="ddflow merge T1", reason="ci has not passed")
    note = f"{first}: the job refusal was expected\n{second}: the merge refusal was expected"
    assert run_cli(repo, "session", "note", "--text", note, agent=LANE)[0] == 0

    lines = _report(repo).splitlines()
    for rid, other, reason, other_reason in (
        (first, second, "the job refusal was expected", "the merge refusal was expected"),
        (second, first, "the merge refusal was expected", "the job refusal was expected"),
    ):
        line = next(x for x in lines if f"[{rid}, the lane's reason:" in x)
        assert f"the lane's reason: {rid}: {reason}" in line
        assert other not in line and other_reason not in line


def test_cross_references_are_not_mistaken_for_reason_sections(repo):
    first = _refuse(repo)
    second = _refuse(repo, command="ddflow merge T1", reason="ci has not passed")
    note = (
        f"{first}: same cause as {second}: a cross-reference, not a new section, "
        f"{second}: the cap was reached; {first}: the job refusal was expected too"
    )
    assert run_cli(repo, "session", "note", "--text", note, agent=LANE)[0] == 0

    lines = _report(repo).splitlines()
    first_line = next(x for x in lines if f"[{first}, the lane's reason:" in x)
    second_line = next(x for x in lines if f"[{second}, the lane's reason:" in x)
    assert f"{first}: same cause as {second}: a cross-reference, not a new section" in first_line
    assert f"{first}: the job refusal was expected too" in first_line
    assert "the cap was reached" not in first_line
    assert f"the lane's reason: {second}: the cap was reached" in second_line
    assert "same cause as" not in second_line and second_line.count("the cap was reached") == 1


@pytest.mark.parametrize("joiner", [" ", ", "], ids=["spaces", "commas"])
def test_a_shared_reason_names_each_refusal_with_its_own_id(repo, joiner):
    first = _refuse(repo)
    second = _refuse(repo, command="ddflow merge T1", reason="ci has not passed")
    note = f"{first}{joiner}{second}: both refusals were expected for the same reason"
    assert run_cli(repo, "session", "note", "--text", note, agent=LANE)[0] == 0

    lines = _report(repo).splitlines()
    for rid, other in ((first, second), (second, first)):
        line = next(x for x in lines if f"[{rid}, the lane's reason:" in x)
        assert f"the lane's reason: {rid}: both refusals were expected" in line
        assert other not in line


def test_a_prefixed_shared_reason_keeps_the_whole_id_list(repo):
    first = _refuse(repo)
    second = _refuse(repo, command="ddflow merge T1", reason="ci has not passed")
    note = f"hook denied: {first},\n{second}: both refusals had the same cause"
    assert run_cli(repo, "session", "note", "--text", note, agent=LANE)[0] == 0

    lines = _report(repo).splitlines()
    for rid, other in ((first, second), (second, first)):
        line = next(x for x in lines if f"[{rid}, the lane's reason:" in x)
        assert f"the lane's reason: {rid}: both refusals had the same cause" in line
        assert other not in line


def test_a_bare_id_does_not_share_the_next_lines_reason(repo):
    first = _refuse(repo)
    second = _refuse(repo, command="ddflow merge T1", reason="ci has not passed")
    note = f"{first}\n{second}: only the merge refusal was expected"
    assert run_cli(repo, "session", "note", "--text", note, agent=LANE)[0] == 0

    report = _report(repo)
    assert f"{first}, named in a note of the lane]" in report  # never the next line's reason
    assert f"{second}, the lane's reason: {second}: only the merge refusal was expected" in report


def test_an_id_without_a_reason_settles_nothing(repo):
    rid = _refuse(repo)
    assert run_cli(repo, "session", "note", "--text", f"{rid}:", agent=LANE)[0] == 0
    assert rid in ASK.ask(repo, LANE)


def test_another_lanes_note_settles_nothing(repo):
    rid = _refuse(repo)
    assert run_cli(repo, "session", "note", "--text", f"{rid}: fine by me", agent="lane-b")[0] == 0
    assert rid in ASK.ask(repo, LANE)


# -- the closing report -------------------------------------------------------


def test_the_report_lists_what_stayed_unsettled_as_not_done(repo):
    rid = _refuse(repo)
    text = _report(repo)
    assert f"{rid}, not settled" in text.split("## Not done")[0]
    assert f"refusal {rid} was not settled by the lane" in text.split("## Not done")[1]


def test_the_copy_in_the_log_gives_the_numbers_only(repo):
    rid = _refuse(repo)
    text = _report(repo, local=False)
    assert "1 command(s) that ddflow refused, 1 not settled" in text
    assert rid not in text and "job run" not in text


def test_a_refusal_of_a_guard_is_asked_about_and_names_its_guard(repo):
    for source, guard in (
        ("forbidden-command:claude", "the forbidden-commands hook"),
        ("forbidden-command:lane-plugin", "the lane's plugin"),
    ):
        text = f"Refused `git {source[-6:]}` (forbidden: x)"
        EventLog(repo, LANE).append("session.note", "s1", {"text": text, "source": source})
        assert f"refused by {guard}: {text}" in _report(repo)
    assert ASK.ask(repo, LANE).count("(forbidden: x)") >= 2


# -- the three faults of B09ed89fe34 ------------------------------------------


def test_a_reason_printed_as_the_answer_is_kept(repo):
    assert run_cli(repo, "job", "run", "T1", "true", agent="lane-b")[0] == 3
    (row,) = RF.store(repo).read().rows
    assert "held by lane-a" in row.reason


def test_a_reviewer_that_could_not_run_for_any_reason_is_under_not_done(repo):
    evidence = {"review_unanswered": [{"reviewer": "gemini", "reason": "not signed in"}]}
    data = {"gate": "standards", "by": LANE, "evidence": evidence, "reason": ""}
    EventLog(repo, LANE).append("gate.passed", "T1", data)
    assert "standards: reviewer gemini gave no answer (not signed in)" in _report(repo)


def _round_of(status: int, degraded: str, chain: list[str]) -> dict:
    from types import SimpleNamespace as NS

    run = import_module("ddflow.api.review.run_reviewers")
    kept: dict = {"failover": {"chain": chain}} if chain else {}
    reviewer = NS(name="grok", model="m", resolved_family=lambda: "xai")
    result = NS(status=status, reason="not signed in", degraded=degraded)
    run._note_degraded(result, reviewer, "critic", 60.0, kept, lambda _text: None)
    return {k: [r["reviewer"] for r in v] for k, v in kept.items() if k != "failover"}


def test_a_review_round_keeps_every_reviewer_that_did_not_answer():
    from ddflow.services.review import model as RV

    assert _round_of(RV.UNAVAILABLE, "", []) == {"review_unanswered": ["grok"]}
    assert _round_of(RV.UNAVAILABLE, "HTTP 403", []) == {"review_degraded": ["grok"]}, "read too"
    assert _round_of(RV.REVIEWED, "", []) == {}


def test_a_reviewer_of_a_chain_that_hits_its_quota_is_kept_too():
    """It gets no ``review_degraded``: that would shed it from the chain."""
    from ddflow.services.review import model as RV

    assert _round_of(RV.UNAVAILABLE, "HTTP 403", ["grok"]) == {"review_unanswered": ["grok"]}
