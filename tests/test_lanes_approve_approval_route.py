"""B0136d30f33: `lanes approve` has the approval route its refusal names.

The refusal of `ddflow lanes approve <template>` under an agent identity said "re-run this
command with `--approval request`", and the verb did not parse `--approval`. Operator
2026-11-27: "In principle a user without terminal access should be able to approve too". So the
route works end to end with no terminal: an agent files the request (CLI `--approval request`,
MCP `ddflow_lanes view=approve approval=request`), the request shows what a person needs to
decide (template name, digest, harness, route, budget; for `auth:<harness>` the exact files),
the operator answers it, and the same call with the id records the approval as theirs. A person
at their own terminal needs no id, and the refusal says so.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import approvals_answer as AA
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services.approvals import sites
from ddflow.services.lanes import auth as AU
from ddflow.services.lanes import launch_template as T
from ddflow.surfaces import cli
from ddflow.surfaces.mcp import Server

TEMPLATE = (
    '[template.ds]\nharness="kilo"\nroute="lan-vllm"\nfamily="deepseek"\n'
    "budget_usd=1.5\ntrust=1\nprice_in=1.0\nprice_out=2.0\n"
)
FILES = [".config/kilo/auth.json", ".config/kilo/session.json"]
ASK = re.compile(r"Q[0-9a-f]{10}")


@pytest.fixture(autouse=True)
def _a_person_unless_a_test_says_otherwise(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo, tmp_path):
    assert run_cli(repo, "init")[0] == 0
    tmp = tmp_path / "lane-templates.toml"
    tmp.write_text(TEMPLATE)
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[swarm]\nlaunch_templates_file = '{tmp}'\n")
    local = repo / ".ddflow" / "local" / "config.toml"  # operator-only: the local layer
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(f"[lanes.auth]\nkilo = {json.dumps(FILES)}\n")
    return repo


def template(proj: Path) -> T.Template:
    from ddflow.config import Config

    return T.load(Path(Config.load(proj).swarm.launch_templates_file))[0]["ds"]


def state(proj: Path):
    return fold(EventLog(proj, "probe").read_all(), strict=False)


def mcp(proj: Path, agent: str = "bot", **args):
    """One MCP `tools/call` of ddflow_lanes: (text, refused)."""
    args.setdefault("as_agent", agent)
    reply = Server(proj, agent=agent).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_lanes", "arguments": args},
        }
    )
    res = reply["result"]
    text = res["content"][0]["text"]
    return text, bool(res.get("isError")) or '"refusal"' in text


def asked(text: str) -> str:
    found = ASK.search(text)
    assert found, text
    return found.group(0)


def person_approves(proj: Path, ask_id: str) -> int:
    """The operator answers the request: the same answer a terminal `approvals approve` or a
    chat answer attested by the harness records, made here as the person this test is."""
    row = asks_of(state(proj))[ask_id]
    return AA.approvals_approve(proj, ask_id, digest=row["digest"]).exit


def ddflow(proj: Path, capsys, *argv: str) -> tuple[int, str, str]:
    """The CLI in this process (argparse exits become their code)."""
    capsys.readouterr()
    try:
        code = cli.main(["--repo", str(proj), *argv])
    except SystemExit as exc:
        code = int(exc.code or 0)
    got = capsys.readouterr()
    return code, got.out, got.err


# -- the parser: a refusal never names a flag its verb does not take ----------------------------

#: Sites whose CLI form does not take `--approval`, each with why. Shrink-only: a new gated verb
#: is not added here, it gets the flag. None of them may print the approval route (checked
#: below): a verb can never both name `--approval` in a refusal and refuse to parse it.
NO_APPROVAL_FLAG = {
    "channel.consent": "relayed through `approvals ask`/`attest`, which offer the consent itself",
    "token.manage": "T3 terminal-only by decision (sites.TERMINAL_ONLY; DX-tokens-chat-route)",
    "config.reviewer_command": "T3 terminal-only by decision (sites.TERMINAL_ONLY)",
    "skew.override": "a flag on every write command, relayed consent (--allow-older-version)",
    "release.force": "its refusal names `--force --reason`, which the agent passes itself",
}
#: What a function must call to print the route: the gate that words it, or the shared refusal.
ROUTE_PRINTERS = ("operator_gate", "hints.route", ".refusal(")
ROOT = Path(__file__).resolve().parents[1]


def _source_of(ref: str) -> str:
    """The source text of ``module.py:function`` (a Site's `functions` entry)."""
    path, _, name = ref.partition(":")
    text = (ROOT / path).read_text()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(text, node) or ""
    raise AssertionError(f"{ref}: no such function")


def _sub(parser: argparse.ArgumentParser, word: str) -> argparse.ArgumentParser | None:
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction) and word in a.choices:
            return a.choices[word]
    return None


def _parser_of(command: str) -> argparse.ArgumentParser:
    """The deepest sub-parser the words of a Site's ``command`` lead to."""
    cur = cli.build_parser()
    for word in command.split()[1:]:
        nxt = _sub(cur, word) if re.fullmatch(r"[a-z][a-z-]*", word) else None
        if nxt is None:
            break
        cur = nxt
    return cur


def _takes_approval(parser: argparse.ArgumentParser) -> bool:
    return any("--approval" in a.option_strings for a in parser._actions)


def test_the_exemption_list_names_only_verbs_that_exist():
    stale = sorted(v for v in NO_APPROVAL_FLAG if v not in sites.BY_VERB)
    assert stale == [], f"exempt verbs that no longer exist: {stale}"


def test_every_gated_verb_whose_refusal_names_the_approval_route_parses_it():
    missing = sorted(
        s.verb
        for s in sites.SITES
        if s.verb not in NO_APPROVAL_FLAG and not _takes_approval(_parser_of(s.command))
    )
    assert missing == [], f"refusals name --approval, the verbs do not take it: {missing}"
    exempt = {v: sites.BY_VERB[v] for v in NO_APPROVAL_FLAG if v in sites.BY_VERB}
    fixed = sorted(v for v, site in exempt.items() if _takes_approval(_parser_of(site.command)))
    assert fixed == [], f"these take --approval now: drop them from NO_APPROVAL_FLAG: {fixed}"


def test_an_exempt_verb_never_prints_the_approval_route():
    """The premise, not the list: a Site whose CLI form names the flag is never exempt, and an
    exempt verb's own code calls nothing that words the route."""
    exempt = {v: sites.BY_VERB[v] for v in NO_APPROVAL_FLAG if v in sites.BY_VERB}
    named = sorted(v for v, site in exempt.items() if "--approval" in site.command)
    assert named == [], f"exempt, yet their CLI form names --approval: {named}"
    printing = sorted(
        f"{v}: {ref} calls {word}"
        for v, site in exempt.items()
        for ref in site.functions
        for word in ROUTE_PRINTERS
        if word in _source_of(ref)
    )
    assert printing == [], f"exempt verbs that print the approval route: {printing}"


def test_the_lane_approvals_are_gated_verbs_with_a_cli_form_that_parses():
    for verb in (T.VERB, AU.VERB_CONSENT, AU.VERB_REVOKE):
        site = sites.BY_VERB[verb]
        assert site.command.startswith("ddflow lanes approve ") and "--approval" in site.command
    ns = cli.build_parser().parse_args(["lanes", "approve", "ds", "--approval", "request"])
    assert (ns.view, ns.lane, ns.approval) == ("approve", "ds", "request")


# -- CLI: the agent's request -------------------------------------------------------------------


def test_an_agents_request_shows_the_template_and_the_refusal_names_a_route_that_exists(
    proj, capsys
):
    code, out, err = ddflow(proj, capsys, "--agent", "impl-x", "lanes", "approve", "ds")
    assert code == 3 and "person's act" in err, (out, err)
    assert "A person at their own terminal needs no id" in err
    code, out, err = ddflow(
        proj, capsys, "--agent", "impl-x", "lanes", "approve", "ds", "--approval", "request"
    )
    assert code == 3 and "unrecognized arguments" not in err, (out, err)
    row = asks_of(state(proj))[asked(err)]
    t = template(proj)
    assert row["requested_by"] == "impl-x" and row["verb"] == T.VERB
    for shown in ("target: ds", t.digest(), "harness=kilo", "route=lan-vllm", "budget_usd=1.5"):
        assert shown in row["text"], (shown, row["text"])
    assert not T.approved(state(proj), t).ok  # a request approves nothing


def test_a_person_at_their_own_terminal_needs_no_id(proj, capsys):
    code, out, err = ddflow(proj, capsys, "lanes", "approve", "ds")
    assert code == 0 and "approved at digest" in out, (out, err)
    assert T.approved(state(proj), template(proj)).ok


# -- MCP, end to end with no terminal for the agent ---------------------------------------------


def test_the_template_route_end_to_end_over_mcp(proj):
    t = template(proj)
    text, refused = mcp(proj, view="approve", lane="ds", approval="request", text="LAN route")
    assert refused and "--approval" in text and "needs no id" in text
    ask_id = asked(text)
    # asking again, with or without the word, is the same request: nothing piles up
    assert asked(mcp(proj, view="approve", lane="ds")[0]) == ask_id
    row = asks_of(state(proj))[ask_id]
    assert row["state"] == "pending" and t.digest() in row["text"] and "LAN route" in row["text"]
    text, refused = mcp(proj, view="approve", lane="ds", approval=ask_id)
    assert refused and not T.approved(state(proj), t).ok  # not answered yet
    assert person_approves(proj, ask_id) == 0
    text, refused = mcp(proj, view="approve", lane="ds", approval=ask_id)
    assert not refused, text
    got = T.approved(state(proj), t)
    assert got.ok and "approved at digest" in text
    grant = [e for e in EventLog(proj, "probe").read_all() if e.kind == "approval.granted"][-1]
    assert grant.data["human"] is True and grant.data["proxy"]["ask"] == ask_id
    _text, refused = mcp(proj, view="approve", lane="ds", approval=ask_id)
    assert refused  # single use: a replay spends nothing


def test_an_approval_of_one_digest_is_not_spent_on_an_edited_template(proj):
    text, _ = mcp(proj, view="approve", lane="ds", approval="request")
    ask_id = asked(text)
    assert person_approves(proj, ask_id) == 0
    from ddflow.config import Config

    path = Path(Config.load(proj).swarm.launch_templates_file)
    path.write_text(TEMPLATE.replace("budget_usd=1.5", "budget_usd=150.0"))
    text, refused = mcp(proj, view="approve", lane="ds", approval=ask_id)
    assert refused, text
    assert not T.approved(state(proj), template(proj)).ok


def test_another_templates_approval_does_not_approve_this_one(proj):
    from ddflow.config import Config

    path = Path(Config.load(proj).swarm.launch_templates_file)
    path.write_text(TEMPLATE + TEMPLATE.replace("[template.ds]", "[template.other]"))
    ask_id = asked(mcp(proj, view="approve", lane="other", approval="request")[0])
    assert person_approves(proj, ask_id) == 0
    _text, refused = mcp(proj, view="approve", lane="ds", approval=ask_id)
    assert refused and not T.approved(state(proj), template(proj)).ok


def test_the_login_consent_route_names_the_exact_files_end_to_end(proj):
    text, refused = mcp(proj, view="approve", lane="auth:kilo", approval="request")
    assert refused
    ask_id = asked(text)
    row = asks_of(state(proj))[ask_id]
    assert row["verb"] == AU.VERB_CONSENT
    for f in FILES:
        assert f in row["text"], row["text"]
    assert not AU.consent(state(proj), "kilo", FILES).ok
    assert person_approves(proj, ask_id) == 0
    text, refused = mcp(proj, view="approve", lane="auth:kilo", approval=ask_id, text="for ds")
    assert not refused, text
    assert AU.consent(state(proj), "kilo", FILES).ok
    grant = [e for e in EventLog(proj, "probe").read_all() if e.kind == "approval.granted"][-1]
    assert grant.data["note"].endswith("-- for ds") and FILES[0] in grant.data["note"]
    # and the withdrawal has the same route
    ask_id = asked(mcp(proj, view="approve", lane="revoke-auth:kilo", approval="request")[0])
    assert asks_of(state(proj))[ask_id]["verb"] == AU.VERB_REVOKE
    assert person_approves(proj, ask_id) == 0
    text, refused = mcp(proj, view="approve", lane="revoke-auth:kilo", approval=ask_id)
    assert not refused, text
    assert not AU.consent(state(proj), "kilo", FILES).ok


def test_a_consent_request_for_a_harness_with_no_files_is_refused_before_any_ask(proj):
    text, refused = mcp(proj, view="approve", lane="auth:nonesuch", approval="request")
    assert refused and "lists no file" in text and not ASK.search(text)
    assert asks_of(state(proj)) == {}
