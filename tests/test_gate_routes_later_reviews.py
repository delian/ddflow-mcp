"""B38f43cf0dd, continued: what the later standards reviews of the gate-route resolver found
(roborev jobs 7566 to 7577), one test per finding. The fixtures are `test_gate_routes`'s."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import companions as CO
from ddflow.services import gateroutes as GR
from ddflow.services.gates.defs import load_gates
from ddflow.services.review.model import load_reviewers

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gate_routes as T

AUTHOR, REVIEW_GATE, REVIEWER, TOOL = T.AUTHOR, T.REVIEW_GATE, T.REVIEWER, T.TOOL
FakeRunner, bin_dir, probes, project = T.FakeRunner, T.bin_dir, T.probes, T.project
resolved, tool_gate = T.resolved, T.tool_gate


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
    # sixteenth review (roborev job 7587): the command's run reads no key of ddflow's, so a
    # key variable nobody set does not make an installed command reviewer unavailable
    keyless = f'env = {{ PATH = "{own}" }}\n'
    (repo / ".ddflow" / "local" / "reviewers.toml").write_text(rev + keyless)
    assert resolved(repo, ["madeup_review"], lane_env)["madeup_review"].status == GR.OK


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


def test_a_reviewer_the_gates_own_order_leaves_out_does_not_serve_it(tmp_path):
    """Fourteenth review (roborev job 7580): `[review].gate_order` names every reviewer a gate
    may run; a healthy reviewer it leaves out is never run, so it is no route."""
    second = REVIEWER.replace('"r1"', '"r2"') + 'api_key_env = "MADEUP_REVIEW_KEY"\n'
    order = '[review]\ngate_order = ["madeup_review=r2"]\n'
    served = probes(served=["deepseek-chat"])
    free = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER + second)
    assert resolved(free, ["madeup_review"], {}, pr=served)["madeup_review"].status == GR.OK
    held = project(tmp_path, order + REVIEW_GATE, reviewers=REVIEWER + second)
    got = resolved(held, ["madeup_review"], {}, pr=served)["madeup_review"]
    assert got.status == GR.UNAVAILABLE and [r.name for r in got.routes] == ["r2"]


def test_an_order_that_names_no_reviewer_there_is_does_not_leave_the_gate_to_the_agent(tmp_path):
    """Fifteenth review (roborev job 7584): with every named reviewer missing the gate had no
    route at all, which reads as the agent's own gate, and the lane started."""
    order = '[review]\ngate_order = ["madeup_review=nobody"]\n'
    repo = project(tmp_path, order + REVIEW_GATE, reviewers=REVIEWER)
    got = resolved(repo, ["madeup_review"], {}, pr=probes(served=["deepseek-chat"]))
    got = got["madeup_review"]
    assert got.status == GR.UNAVAILABLE and "nobody" in got.line()


def test_a_gate_a_same_family_review_clears_still_needs_a_route_that_works(tmp_path):
    """Seventeenth review (roborev job 7590): `same_family_ok` asks no independence; it was
    also read as "its tools are aids", so its only reviewer being down started the lane."""
    gate = '[gate.madeup_review]\nreviewer = "same_family_ok"\n'
    repo = project(tmp_path, gate, reviewers=REVIEWER)
    down = resolved(repo, ["madeup_review"], {}, author="deepseek-chat", pr=probes(served=[]))
    assert down["madeup_review"].status == GR.UNAVAILABLE
    up = resolved(
        repo, ["madeup_review"], {}, author="deepseek-chat", pr=probes(served=["deepseek-chat"])
    )
    assert up["madeup_review"].status == GR.OK  # the author's own family is enough there


def test_an_author_of_no_recognised_family_leaves_independence_open_not_disproved(tmp_path):
    """Seventeenth review (roborev job 7590): nothing established read as not independent, so
    every reviewer of a lane whose model `[agent].families` does not know was refused."""
    other = REVIEWER.replace('"r1"', '"r2"').replace("deepseek", "qwen")
    repo = project(tmp_path, REVIEW_GATE, reviewers=REVIEWER + other)
    served = probes(served=["deepseek-chat", "qwen-chat"])
    got = resolved(repo, ["madeup_review"], {}, author="madeup-model-9", pr=served)
    got = got["madeup_review"]
    assert got.status == GR.UNKNOWN and "not recognised" in got.line()
    # the author's own model, and its own family, stay disproved
    same = resolved(repo, ["madeup_review"], {}, author="deepseek-chat", pr=served)
    assert [r.status for r in same["madeup_review"].routes] == [GR.UNAVAILABLE, GR.OK]
