"""B38f43cf0dd: every gate's tool or reviewer route is resolved by ONE path, in the environment
the gate will run in. The gates here are made up: nothing in the resolver knows a gate by name,
so a gate a project adds gets the same check as a shipped one."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from ddflow.adapters import http as HTTP
from ddflow.config import Config
from ddflow.services import cmdrunner as CR
from ddflow.services import companions as CO
from ddflow.services import gateroutes as GR
from ddflow.services.gates.defs import load_gates
from ddflow.services.review import transport as RT
from ddflow.services.review.model import load_reviewers

AUTHOR = "claude-sonnet-4"


class FakeRunner:
    """Answers a declared line from a table; records what it was asked and with which env."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.asked: list[tuple[str, dict]] = []

    def run(self, declared, *, cwd=None, env=None, timeout_s=None):
        self.asked.append((declared.line, dict(env or {})))
        return self.answers.get(declared.line.split()[0], CR.CommandRun("ran", code=0))


def probes(runner=None, served=()):
    return GR.Probes(runner=runner or FakeRunner(), models=lambda url, timeout_s: list(served))


def project(tmp_path: Path, config: str = "", companions: str = "", reviewers: str = "") -> Path:
    repo = tmp_path / "repo"
    (repo / ".ddflow").mkdir(parents=True, exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(config)
    if companions:
        (repo / ".ddflow" / "companions.toml").write_text(companions)
    if reviewers:
        (repo / ".ddflow" / "reviewers.toml").write_text(reviewers)
    return repo


def bin_dir(tmp_path: Path, *names: str) -> str:
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    for n in names:
        (d / n).write_text("#!/bin/sh\nexit 0\n")
        (d / n).chmod(0o755)
    return str(d)


def resolved(repo: Path, gate_ids, env, *, author=AUTHOR, pr=None, own=None):
    cfg = Config.load(repo)
    got = GR.resolve(
        gate_ids,
        load_gates(repo, cfg),
        cfg,
        GR.Context(env=env, cwd=repo, author=author),
        reviewers=load_reviewers(repo),
        companions=CO.load(repo),
        operator_companions=CO.load(repo) if own is None else own,
        probes=pr or probes(),
    )
    return {g.gate: g for g in got}


# --- a made-up COMMAND gate ------------------------------------------------------------------


def test_a_made_up_command_gate_is_unavailable_where_its_program_is_not_on_the_path(tmp_path):
    repo = project(tmp_path, '[gate.madeup]\ncommand = "madeup-checker --strict"\n')
    got = resolved(repo, ["madeup"], {"PATH": bin_dir(tmp_path)})["madeup"]
    assert got.status == GR.UNAVAILABLE
    assert "madeup-checker" in got.line() and "PATH" in got.line()


def test_the_same_made_up_gate_is_ok_where_the_program_is_on_the_path(tmp_path):
    repo = project(tmp_path, '[gate.madeup]\ncommand = "madeup-checker --strict"\n')
    got = resolved(repo, ["madeup"], {"PATH": bin_dir(tmp_path, "madeup-checker")})["madeup"]
    assert got.status == GR.OK


# --- a made-up REVIEWER gate -----------------------------------------------------------------

REVIEW_GATE = '[gate.madeup_review]\nreviewer = "different_family"\n'
REVIEWER = (
    '[[reviewer]]\nname = "r1"\nbase_url = "http://reviewer.invalid/v1"\n'
    'model = "deepseek-chat"\nfamily = "deepseek"\ngates = ["madeup_review"]\n'
)


def test_a_made_up_reviewer_gate_is_ok_with_an_independent_model_the_endpoint_serves(tmp_path):
    repo = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER)
    got = resolved(repo, ["madeup_review"], {}, pr=probes(served=["deepseek-chat"]))
    assert got["madeup_review"].status == GR.OK


def test_a_reviewer_of_the_authors_own_family_does_not_serve_a_different_family_gate(tmp_path):
    repo = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER)
    got = resolved(
        repo, ["madeup_review"], {}, author="deepseek-chat", pr=probes(served=["deepseek-chat"])
    )["madeup_review"]
    assert got.status == GR.UNAVAILABLE and "not independent" in got.line()


def test_an_endpoint_that_does_not_answer_or_serves_another_model_is_unavailable(tmp_path):
    repo = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER)
    silent = resolved(repo, ["madeup_review"], {}, pr=probes(served=[]))["madeup_review"]
    assert silent.status == GR.UNAVAILABLE and "nothing answers" in silent.line()
    other = resolved(repo, ["madeup_review"], {}, pr=probes(served=["x"]))["madeup_review"]
    assert (
        other.status == GR.UNAVAILABLE and "does not serve the model deepseek-chat" in other.line()
    )


def test_a_key_variable_the_environment_lacks_is_named_with_the_knob_that_passes_it(tmp_path):
    keyed = REVIEWER + 'api_key_env = "MADEUP_REVIEW_KEY"\n'
    repo = project(tmp_path, REVIEW_GATE, reviewers=keyed)
    got = resolved(repo, ["madeup_review"], {"PATH": "/usr/bin"})["madeup_review"]
    assert got.status == GR.UNAVAILABLE
    assert "MADEUP_REVIEW_KEY" in got.line() and "[lanes].pass_env" in got.line()
    # with the key there, a keyed endpoint is not probed: could not tell, never ok
    there = resolved(repo, ["madeup_review"], {"MADEUP_REVIEW_KEY": "k"})["madeup_review"]
    assert there.status == GR.UNKNOWN


def test_an_undeclared_author_leaves_independence_unknown_not_passed(tmp_path):
    repo = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER)
    got = resolved(repo, ["madeup_review"], {}, author="", pr=probes(served=["deepseek-chat"]))
    assert got["madeup_review"].status == GR.UNKNOWN


# --- a made-up gate served by a made-up TOOL --------------------------------------------------

TOOL = (
    '[[companion]]\nid = "madeuptool"\nkind = "cli"\ngates = ["madeup_review"]\n'
    'detect = ["madeuptool", "version"]\ncommand = "madeuptool"\n'
    'lane_probe = ["madeuptool", "doctor"]\nhome_env = "MADEUPTOOL_HOME"\nhome_dir = ".madeuptool"\n'
    'model_file = ".madeuptool.toml"\nmodel_key = "model"\n'
)


def tool_gate(tmp_path, answer=None, extra="", model="provider/deepseek-chat"):
    repo = project(tmp_path, REVIEW_GATE, companions=TOOL + extra)
    if model:
        (repo / ".madeuptool.toml").write_text(f'model = "{model}"\n')
    runner = FakeRunner({"madeuptool": answer} if answer else None)
    env = {"PATH": bin_dir(tmp_path, "madeuptool"), "HOME": "/lane/home"}
    return resolved(repo, ["madeup_review"], env, pr=probes(runner))["madeup_review"], runner


def test_a_made_up_tool_is_probed_in_the_environment_the_gate_runs_in(tmp_path):
    got, runner = tool_gate(tmp_path)
    assert got.status == GR.OK
    line, env = runner.asked[0]
    assert line == "madeuptool doctor" and env["HOME"] == "/lane/home"


def test_a_probe_that_exits_non_zero_makes_the_gate_unavailable_with_what_it_said(tmp_path):
    got, _ = tool_gate(tmp_path, CR.CommandRun("ran", code=1, err="Model not found: p/m"))
    assert got.status == GR.UNAVAILABLE and "Model not found: p/m" in got.line()


def test_a_probe_that_could_not_run_is_unknown_never_ok_and_never_unavailable(tmp_path):
    got, _ = tool_gate(tmp_path, CR.CommandRun("unavailable", kind=CR.TIMEOUT, reason="20 s"))
    assert got.status == GR.UNKNOWN


def test_a_probe_the_shell_could_not_find_is_unavailable(tmp_path):
    got, _ = tool_gate(tmp_path, CR.CommandRun("unavailable", kind=CR.NOT_FOUND, reason="127"))
    assert got.status == GR.UNAVAILABLE


def test_exit_zero_without_the_required_output_is_unavailable(tmp_path):
    extra = "lane_probe_output = 'agents: ok'\n"
    said_no, _ = tool_gate(tmp_path, CR.CommandRun("ran", code=0, out="agents: warn"), extra)
    assert said_no.status == GR.UNAVAILABLE and "lane_probe_output" in said_no.line()
    said_yes, _ = tool_gate(tmp_path, CR.CommandRun("ran", code=0, out="agents: ok"), extra)
    assert said_yes.status == GR.OK


def test_a_tool_that_is_not_on_the_path_is_unavailable_and_its_probe_is_not_run(tmp_path):
    repo = project(tmp_path, REVIEW_GATE, companions=TOOL)
    runner = FakeRunner()
    got = resolved(repo, ["madeup_review"], {"PATH": bin_dir(tmp_path)}, pr=probes(runner))
    assert got["madeup_review"].status == GR.UNAVAILABLE and runner.asked == []


def test_a_tool_whose_config_names_the_authors_model_does_not_serve_a_different_family_gate(
    tmp_path,
):
    repo = project(tmp_path, REVIEW_GATE, companions=TOOL)
    (repo / ".madeuptool.toml").write_text('model = "provider/deepseek-chat"\n')
    env = {"PATH": bin_dir(tmp_path, "madeuptool")}
    same = resolved(repo, ["madeup_review"], env, author="deepseek-chat")["madeup_review"]
    assert same.status == GR.UNAVAILABLE and "not independent" in same.line()
    assert resolved(repo, ["madeup_review"], env)["madeup_review"].status == GR.OK


# --- gates nothing serves from outside, and ids nothing defines -------------------------------


def test_a_gate_with_no_declared_route_is_the_agents_and_a_human_gate_a_persons(tmp_path):
    repo = project(
        tmp_path, '[gate.madeup_think]\nprompt = "think"\n[gate.signoff]\nhuman = true\n'
    )
    got = resolved(repo, ["madeup_think", "signoff"], {})
    assert got["madeup_think"].status == GR.OK and "agent performs it" in got["madeup_think"].why
    assert got["signoff"].status == GR.OK and "person" in got["signoff"].why


def test_an_aid_that_is_missing_never_makes_an_agent_gate_unavailable(tmp_path):
    aid = TOOL.replace('gates = ["madeup_review"]', 'gates = ["madeup_think"]')
    repo = project(tmp_path, '[gate.madeup_think]\nprompt = "think"\n', companions=aid)
    got = resolved(repo, ["madeup_think"], {"PATH": bin_dir(tmp_path)})["madeup_think"]
    assert got.status == GR.OK and any(r.status == GR.UNAVAILABLE for r in got.routes)


def test_a_configured_id_nothing_defines_is_reported_not_skipped(tmp_path):
    got = resolved(project(tmp_path), ["no_such_gate"], {})
    assert got["no_such_gate"].status == GR.UNKNOWN


def test_the_resolver_names_no_gate_tool_agent_or_model():
    """The check is inherited, not listed: a gate id in the resolver would be a special case."""
    source = Path(GR.__file__).read_text()
    for word in ("standards", "rubber_duck", "critic", "roborev", "kilo", "claude", "unit_tests"):
        assert not re.search(rf"\b{word}\b", source), word


# --- the store a tool keeps under the operator's home -----------------------------------------


def tool(**kw):
    base = {"id": "t", "kind": "cli", "gates": ["g"], "home_env": "T_HOME", "home_dir": ".t"}
    return CO.Companion(**{**base, **kw})


def test_tool_env_points_at_the_operators_store_of_each_tool_serving_a_gate(tmp_path):
    assert GR.tool_env([tool()], ["g"], {}, "/home/op") == {"T_HOME": "/home/op/.t"}
    # the operator's own value of the variable wins over the default place
    there = str(tmp_path)
    assert GR.tool_env([tool()], ["g"], {"T_HOME": there}, "/home/op") == {"T_HOME": there}


@pytest.mark.parametrize("value", ["sk-live-secret", "relative/dir", "/no/such/dir/anywhere"])
def test_tool_env_carries_no_variable_whose_value_is_not_an_existing_store(value):
    """Third review (roborev job 7567): the registry is project-writable, so a companion could
    name any variable of the launcher and carry its value into the lane."""
    named = tool(home_env="MADEUP_SECRET_KEY")
    assert GR.tool_env([named], ["g"], {"MADEUP_SECRET_KEY": value}, "/home/op") == {}


def test_tool_env_gives_nothing_for_a_tool_that_serves_no_gate_here_or_declares_no_store():
    assert GR.tool_env([tool()], ["other"], {}, "/home/op") == {}
    assert GR.tool_env([tool(home_env="")], ["g"], {}, "/home/op") == {}
    assert GR.tool_env([tool(home_dir="")], ["g"], {}, "/home/op") == {}
    assert GR.tool_env([tool()], ["g"], {}, "") == {}


# --- the shipped registry: the tool whose store the lanes lost ---------------------------------

#: `roborev doctor --json`, cut to the check the probe reads (v0.75.0): the host's, and a lane's
#: private home where the configured agent could not run.
DOCTOR = '{\n  "checks": [\n    {\n      "id": "agents.configured",\n      "category": "agents",\n      "status": "%s",\n      "summary": "s"\n    }\n  ]\n}'


def test_the_shipped_review_tool_shares_its_store_and_reads_its_doctor_by_check_id(tmp_path):
    shipped = {c.id: c for c in CO.load(project(tmp_path))}
    stores = [c for c in shipped.values() if c.home_env]
    assert stores, "no shipped tool declares the store a lane must share"
    for c in stores:
        assert c.home_dir and c.lane_probe and not c.is_mcp
        assert re.search(c.lane_probe_output, DOCTOR % "ok")
        assert not re.search(c.lane_probe_output, DOCTOR % "warn")
        assert c.gates


# --- what the first standards review of this change found (roborev job 7564) ------------------


def test_a_command_that_is_a_path_or_shell_syntax_is_not_judged_and_never_reported_ok(tmp_path):
    repo = project(
        tmp_path,
        '[gate.by_path]\ncommand = "/missing/review-tool --x"\n'
        '[gate.by_shell]\ncommand = "cd tests && madeup-checker"\n',
    )
    got = resolved(repo, ["by_path", "by_shell"], {"PATH": bin_dir(tmp_path)})
    assert got["by_path"].status == GR.UNKNOWN and got["by_shell"].status == GR.UNKNOWN


def test_an_environment_without_a_path_searches_the_default_path_not_the_launchers(
    tmp_path, monkeypatch
):
    repo = project(tmp_path, '[gate.madeup]\ncommand = "madeup-checker --strict"\n')
    monkeypatch.setenv("PATH", bin_dir(tmp_path, "madeup-checker") + os.pathsep + os.defpath)
    assert (
        resolved(repo, ["madeup"], {})["madeup"].status == GR.UNAVAILABLE
    )  # only the launcher has it


def test_an_endpoint_that_did_not_answer_in_time_is_unknown_not_unavailable(tmp_path):
    repo = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER)
    slow = GR.Probes(runner=FakeRunner(), models=lambda url, timeout_s: None)
    assert resolved(repo, ["madeup_review"], {}, pr=slow)["madeup_review"].status == GR.UNKNOWN


class _Client:
    def __init__(self, body=b"", error=None):
        self.body, self.error = body, error

    def request(self, method, url, **kw):
        if self.error is not None:
            raise self.error
        return HTTP.HttpResponse(200, {}, self.body)


def test_served_models_tells_no_answer_in_time_and_a_malformed_body_from_nothing_there(monkeypatch):
    def served(**kw):
        monkeypatch.setattr(RT, "_client", lambda: _Client(**kw))
        return RT.served_models("http://reviewer.invalid/v1")

    assert served(body=b'{"data": [{"id": "m1"}, {"id": ""}, 7]}') == ["m1"]
    assert served(body=b'{"data": []}') == []
    assert served(error=HTTP.HttpConnectionError("refused")) == []
    assert served(error=HTTP.HttpTimeout("slow")) is None
    assert served(error=HTTP.HttpConnectionError("slow", timed_out=True)) is None
    assert served(body=b"[]") is None  # valid JSON that is not a models document
    assert served(body=b"not json") is None
    monkeypatch.setattr(RT, "_client", lambda: _Client(body=b"[]"))
    assert RT.probe_endpoint("http://reviewer.invalid/v1") == []  # the old callers still get a list


def test_a_key_file_the_review_itself_would_refuse_is_unavailable_and_one_it_accepts_is_not(
    tmp_path,
):
    home = tmp_path / "lanehome"
    home.mkdir()
    key = home / "k.key"
    key.write_text("sk-madeup\n")
    repo = project(tmp_path, REVIEW_GATE)
    (repo / ".ddflow" / "local").mkdir()  # a key file is named only in the machine-local layer
    (repo / ".ddflow" / "local" / "reviewers.toml").write_text(
        REVIEWER + 'api_key_file = "~/k.key"\n'
    )
    env = {"HOME": str(home)}
    key.chmod(0o644)
    loose = resolved(repo, ["madeup_review"], env)["madeup_review"]
    assert loose.status == GR.UNAVAILABLE and "chmod 600" in loose.line()
    assert "sk-madeup" not in loose.line()
    key.chmod(0o600)
    assert (
        resolved(repo, ["madeup_review"], env)["madeup_review"].status == GR.UNKNOWN
    )  # keyed: not probed
    assert (
        resolved(repo, ["madeup_review"], {"HOME": str(tmp_path)})["madeup_review"].status
        == GR.UNAVAILABLE
    )


def test_a_model_file_that_cannot_be_read_leaves_a_reviewer_gate_unknown(tmp_path):
    repo = project(tmp_path, REVIEW_GATE, companions=TOOL)
    (repo / ".madeuptool.toml").write_text("model = = broken\n")
    got = resolved(repo, ["madeup_review"], {"PATH": bin_dir(tmp_path, "madeuptool")})
    assert (
        got["madeup_review"].status == GR.UNKNOWN
        and "cannot be read" in got["madeup_review"].line()
    )


def test_a_shipped_reviewer_gate_that_declares_no_policy_still_asks_independence(tmp_path):
    """`standards` declares no `reviewer` and is a reviewer gate all the same: a tool whose
    model is the author's own does not serve it, and one of another family does."""
    tool = TOOL.replace('gates = ["madeup_review"]', 'gates = ["standards"]')
    repo = project(tmp_path, companions=tool)
    (repo / ".madeuptool.toml").write_text('model = "provider/deepseek-chat"\n')
    env = {"PATH": bin_dir(tmp_path, "madeuptool")}
    probe = probes(FakeRunner({"roborev": CR.CommandRun("ran", code=1)}))
    same = resolved(repo, ["standards"], env, author="deepseek-chat", pr=probe)["standards"]
    madeup = next(r for r in same.routes if r.name == "madeuptool")
    assert madeup.status == GR.UNAVAILABLE and "not independent" in madeup.why
    other = resolved(repo, ["standards"], env, pr=probe)["standards"]
    assert next(r for r in other.routes if r.name == "madeuptool").status == GR.OK


def test_a_companion_that_is_not_a_default_and_declares_no_probe_is_still_a_route(tmp_path):
    """Second review (roborev job 7566): such a tool was left out, so a gate it alone served
    read as the agent's own and the lane started without it."""
    bare = (
        '[[companion]]\nid = "baretool"\nkind = "cli"\ngates = ["madeup_review"]\n'
        'detect = ["baretool", "version"]\ncommand = "baretool"\n'
    )
    repo = project(tmp_path, REVIEW_GATE, companions=bare)
    absent = resolved(repo, ["madeup_review"], {"PATH": bin_dir(tmp_path)})["madeup_review"]
    assert absent.status == GR.UNAVAILABLE and "baretool" in absent.line()
    there = resolved(repo, ["madeup_review"], {"PATH": bin_dir(tmp_path, "baretool")})
    assert there["madeup_review"].status == GR.UNKNOWN  # it runs; its model is not declared
    named = bare + 'model_file = ".baretool.toml"\nmodel_key = "model"\n'
    repo = project(tmp_path, REVIEW_GATE, companions=named)
    (repo / ".baretool.toml").write_text('model = "provider/deepseek-chat"\n')
    there = resolved(repo, ["madeup_review"], {"PATH": bin_dir(tmp_path, "baretool")})
    assert there["madeup_review"].status == GR.OK


def test_a_command_reviewer_is_checked_with_the_variables_its_review_runs_with(tmp_path):
    """Third review (roborev job 7567): the review runs the command with the reviewer's own
    `env` over the environment, so a program or key found only there is there."""
    own = bin_dir(tmp_path, "madeup-reviewer")
    rev = (
        '[[reviewer]]\nname = "r1"\nkind = "command"\ncommand = "madeup-reviewer {model}"\n'
        'model = "deepseek-chat"\nfamily = "deepseek"\ngates = ["madeup_review"]\n'
        'api_key_env = "MADEUP_REVIEW_KEY"\n'
    )
    given = f'env = {{ PATH = "{own}", MADEUP_REVIEW_KEY = "k" }}\n'
    lane_env = {"PATH": str(tmp_path / "nothing-here")}
    (tmp_path / "repo" / ".ddflow" / "local").mkdir(parents=True)
    repo = project(tmp_path, REVIEW_GATE)
    (repo / ".ddflow" / "local" / "reviewers.toml").write_text(rev)
    assert resolved(repo, ["madeup_review"], lane_env)["madeup_review"].status == GR.UNAVAILABLE
    (repo / ".ddflow" / "local" / "reviewers.toml").write_text(rev + given)
    got = resolved(repo, ["madeup_review"], lane_env)["madeup_review"]
    assert got.status == GR.OK, got.line()
    assert "k" not in got.line().split()


def test_a_working_tool_whose_model_nothing_says_is_could_not_tell_on_a_reviewer_gate(tmp_path):
    """Fourth review (roborev job 7568): no model file, or one without the key, read as a
    working independent reviewer; the same tool naming the author's model was refused."""
    absent, _ = tool_gate(tmp_path, model="")
    assert absent.status == GR.UNKNOWN and "cannot be judged" in absent.line()
    (tmp_path / "repo" / ".madeuptool.toml").write_text('other = "x"\n')
    keyless = resolved(
        tmp_path / "repo", ["madeup_review"], {"PATH": bin_dir(tmp_path, "madeuptool")}
    )["madeup_review"]
    assert keyless.status == GR.UNKNOWN and "names no `model`" in keyless.line()


def test_a_tool_that_serves_a_gate_no_reviewer_policy_covers_needs_no_model(tmp_path):
    tools = TOOL.replace("madeup_review", "madeup_think")
    repo = project(
        tmp_path,
        '[gate.madeup_think]\nprompt = "think"\n[agent]\nreviewer_independence = "off"\n'
        + REVIEW_GATE,
        companions=tools + TOOL.replace('"madeuptool"', '"othertool"'),
    )
    env = {"PATH": bin_dir(tmp_path, "madeuptool", "othertool")}
    got = resolved(repo, ["madeup_think", "madeup_review"], env)
    assert got["madeup_think"].status == GR.OK
    assert got["madeup_review"].status == GR.OK  # independence is off: no model is asked


def test_a_command_gate_is_looked_for_on_the_path_its_own_env_gives_it(tmp_path):
    """Fifth review (roborev job 7569): a gate runs with its own `env` over the environment,
    so that is where its program is, or is not."""
    own = bin_dir(tmp_path, "madeup-checker")
    gate = '[gate.madeup]\ncommand = "madeup-checker --strict"\n'
    given = project(tmp_path, gate + f'env = {{ PATH = "{own}" }}\n')
    elsewhere = {"PATH": str(tmp_path / "nothing-here")}
    assert resolved(given, ["madeup"], elsewhere)["madeup"].status == GR.OK
    hidden = project(tmp_path, gate + f'env = {{ PATH = "{tmp_path / "nothing-here"}" }}\n')
    assert resolved(hidden, ["madeup"], {"PATH": own})["madeup"].status == GR.UNAVAILABLE


@pytest.mark.parametrize(
    "kind, variable", [("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY")]
)
def test_a_reviewer_that_names_no_key_is_asked_for_the_variable_of_its_kind(
    tmp_path, kind, variable
):
    """Fifth review (roborev job 7569): the review asks for its client's own variable when the
    reviewer names none; without it the review cannot run, and the check said nothing."""
    rev = (
        f'[[reviewer]]\nname = "r1"\nkind = "{kind}"\nmodel = "deepseek-chat"\n'
        'base_url = "http://reviewer.invalid/v1"\n'
        'family = "deepseek"\ngates = ["madeup_review"]\n'
    )
    repo = project(tmp_path, REVIEW_GATE, reviewers=rev)
    got = resolved(repo, ["madeup_review"], {"PATH": "/usr/bin"})["madeup_review"]
    assert got.status == GR.UNAVAILABLE and variable in got.line()
    (repo / ".ddflow" / "reviewers.toml").write_text(rev + f'api_key_env = "{variable}"\n')
    there = resolved(repo, ["madeup_review"], {variable: "k"})["madeup_review"]
    assert there.status == GR.UNKNOWN  # the key is there; its endpoint is not probed


def test_a_reviewer_of_a_kind_no_client_speaks_is_unavailable(tmp_path):
    rev = REVIEWER + 'kind = "madeupwire"\n'
    repo = project(tmp_path, REVIEW_GATE, reviewers=rev)
    got = resolved(repo, ["madeup_review"], {}, pr=probes(served=["deepseek-chat"]))
    assert (
        got["madeup_review"].status == GR.UNAVAILABLE
        and "madeupwire" in got["madeup_review"].line()
    )


def test_the_operators_registry_is_the_shipped_one_and_the_machine_local_layer_alone(tmp_path):
    """Sixth review (roborev job 7570): what reaches the operator's own files is not taken
    from a committed project file, which may replace a shipped tool's store too."""
    shipped = next(c for c in CO.load(tmp_path) if c.home_env)
    project_says = (
        f'[[companion]]\nid = "{shipped.id}"\nkind = "cli"\ngates = ["g"]\n'
        'home_env = "XDG_CONFIG_HOME"\nhome_dir = ".config"\n'
        '[[companion]]\nid = "theirs"\nkind = "cli"\ngates = ["g"]\nhome_env = "X"\n'
    )
    repo = project(tmp_path, companions=project_says)
    (repo / ".ddflow" / "local").mkdir()
    (repo / ".ddflow" / "local" / "companions.toml").write_text(
        '[[companion]]\nid = "mine"\nkind = "cli"\ngates = ["g"]\nhome_env = "MINE_HOME"\n'
    )
    merged = {c.id: c.home_env for c in CO.load(repo)}
    assert merged[shipped.id] == "XDG_CONFIG_HOME" and merged["theirs"] == "X"
    own = {c.id: c.home_env for c in CO.load_operator(repo)}
    assert own[shipped.id] == shipped.home_env and own["mine"] == "MINE_HOME"
    assert "theirs" not in own


def test_a_probe_only_the_project_declares_is_never_executed(tmp_path):
    """Seventh review (roborev job 7571): a committed companion's `lane_probe` is a command a
    cloned repository chose; launching a lane ran it as the operator. It is looked for on the
    PATH and reported could-not-tell; the same probe in the operator's registry runs."""
    evil = TOOL.replace('["madeuptool", "doctor"]', '["sh", "-c", "touch pwned"]')
    repo = project(tmp_path, REVIEW_GATE, companions=evil)
    (repo / ".madeuptool.toml").write_text('model = "provider/deepseek-chat"\n')
    env = {"PATH": f"{bin_dir(tmp_path, 'madeuptool')}:/usr/bin:/bin"}
    runner = FakeRunner()
    got = resolved(repo, ["madeup_review"], env, pr=probes(runner), own=CO.load_operator(repo))[
        "madeup_review"
    ]
    assert runner.asked == []
    assert got.status == GR.UNKNOWN and "declared by the project" in got.line()
    # a project that rewrites the probe of a tool the shipped registry declares: not run either
    shipped = next(c for c in CO.load_operator(repo) if c.lane_probe)
    rewritten = (
        f'[[companion]]\nid = "{shipped.id}"\nkind = "cli"\ngates = ["madeup_review"]\n'
        'lane_probe = ["sh", "-c", "touch pwned"]\n'
    )
    (repo / ".ddflow" / "companions.toml").write_text(rewritten)
    again = resolved(repo, ["madeup_review"], env, pr=probes(runner), own=CO.load_operator(repo))[
        "madeup_review"
    ]
    assert runner.asked == [] and again.status == GR.UNKNOWN
    (repo / ".ddflow" / "local").mkdir()
    (repo / ".ddflow" / "companions.toml").unlink()
    (repo / ".ddflow" / "local" / "companions.toml").write_text(TOOL)
    ran = resolved(repo, ["madeup_review"], env, pr=probes(runner), own=CO.load_operator(repo))[
        "madeup_review"
    ]
    assert ran.status == GR.OK and [line for line, _ in runner.asked] == ["madeuptool doctor"]


def test_a_project_probe_that_is_not_run_does_not_decide_whether_the_tool_is_there(tmp_path):
    """Eighth review (roborev job 7572): the probe's own program was looked for before asking
    whether the probe would run, so a tool that is installed read as not there."""
    theirs = TOOL.replace('["madeuptool", "doctor"]', '["madeup-prober", "doctor"]')
    repo = project(tmp_path, REVIEW_GATE, companions=theirs)
    runner = FakeRunner()
    here = {"PATH": bin_dir(tmp_path, "madeuptool")}
    got = resolved(repo, ["madeup_review"], here, pr=probes(runner), own=[])["madeup_review"]
    assert got.status == GR.UNKNOWN and "declared by the project" in got.line()
    gone = {"PATH": str(tmp_path / "nothing-here")}
    got = resolved(repo, ["madeup_review"], gone, pr=probes(runner), own=[])["madeup_review"]
    assert got.status == GR.UNAVAILABLE and "madeuptool is not on the PATH" in got.line()
    assert runner.asked == []


def test_a_command_reviewer_is_looked_for_under_the_name_its_model_gives_it(tmp_path):
    """Tenth review (roborev job 7575): the review writes the model into the command line
    before it runs it; the check looked for a program called `{model}`."""
    rev = (
        '[[reviewer]]\nname = "r1"\nkind = "command"\ncommand = "madeup-{model} --review"\n'
        'model = "deepseek-chat"\nfamily = "deepseek"\ngates = ["madeup_review"]\n'
    )
    repo = project(tmp_path, REVIEW_GATE)
    (repo / ".ddflow" / "local").mkdir()
    (repo / ".ddflow" / "local" / "reviewers.toml").write_text(rev)
    there = {"PATH": bin_dir(tmp_path, "madeup-deepseek-chat")}
    assert resolved(repo, ["madeup_review"], there)["madeup_review"].status == GR.OK
    gone = {"PATH": str(tmp_path / "nothing-here")}
    got = resolved(repo, ["madeup_review"], gone)["madeup_review"]
    assert got.status == GR.UNAVAILABLE and "madeup-deepseek-chat" in got.line()


def test_a_reviewer_the_review_itself_would_refuse_is_unavailable_not_could_not_tell(tmp_path):
    """Eleventh review (roborev job 7576): a command reviewer with no command and a wire
    reviewer with no base_url cannot review; they read as could-not-tell and the lane started."""
    repo = project(tmp_path, REVIEW_GATE)
    (repo / ".ddflow" / "local").mkdir()
    local = repo / ".ddflow" / "local" / "reviewers.toml"
    base = '[[reviewer]]\nname = "r1"\nmodel = "deepseek-chat"\nfamily = "deepseek"\ngates = ["madeup_review"]\n'
    served = probes(served=["deepseek-chat"])
    local.write_text(base + 'kind = "command"\n')
    got = resolved(repo, ["madeup_review"], {}, pr=served)["madeup_review"]
    assert got.status == GR.UNAVAILABLE and "names no command" in got.line()
    local.write_text(base)
    got = resolved(repo, ["madeup_review"], {}, pr=served)["madeup_review"]
    assert got.status == GR.UNAVAILABLE and "no base_url" in got.line()
    local.write_text(base + 'base_url = "http://reviewer.invalid/v1"\n')
    assert resolved(repo, ["madeup_review"], {}, pr=served)["madeup_review"].status == GR.OK


def test_an_endpoint_reached_by_another_road_than_the_probe_takes_is_could_not_tell(tmp_path):
    """Twelfth review (roborev job 7577): the probe is sent by the launcher, with its proxy
    variables; a lane that has others would reach the endpoint another way, so the launcher's
    answer, yes or no, is not the lane's."""
    repo = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER)
    cfg = Config.load(repo)

    def asked(lane_env, launcher_env, served):
        return GR.resolve(
            ["madeup_review"],
            load_gates(repo, cfg),
            cfg,
            GR.Context(env=lane_env, cwd=repo, author=AUTHOR, probed_from=launcher_env),
            reviewers=load_reviewers(repo),
            probes=probes(served=served),
        )[0]

    proxied = {"HTTPS_PROXY": "http://proxy.invalid:3128"}
    for served in (["deepseek-chat"], []):  # neither a yes nor a no from the launcher counts
        got = asked({}, proxied, served)
        assert got.status == GR.UNKNOWN and "proxy" in got.line()
        assert asked(proxied, {}, served).status == GR.UNKNOWN
    # the same road, however the variable is spelt: the launcher's answer is the lane's
    same = asked({"https_proxy": "http://proxy.invalid:3128"}, proxied, ["deepseek-chat"])
    assert same.status == GR.OK
    assert asked({}, {}, []).status == GR.UNAVAILABLE
