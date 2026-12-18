"""OC-lane-launch-parity: one launch contract, proven for every member of the opencode family.

The family is read from the lane-extension registry (every harness the opencode transport
launches), never typed here: a member added later is held to the same contract. Each member
is launched from the same template, route and code; only its descriptor and its row of the
provider layout differ. No real agent, model, network or HOME is touched.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import endpoint as E
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import SECRET, cat, tpl, tree  # the fake project and route

__all__ = ["tree"]

#: Every harness the opencode transport launches, as the registry holds it.
FAMILY = tuple(n for n in PR.EXTENSIONS.names() if PR.EXTENSIONS[n].transport == OC.TRANSPORT)
ROUTE = "lan-vllm"
#: The operator's standing rule for the family (2026-09-29): a session is never published.
SHARE_OFF = "disabled"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("LAN_ENDPOINT_KEY", SECRET)
    for v in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "DDFLOW_AGENT"):
        monkeypatch.delenv(v, raising=False)


def _hooks(home: Path, harness: str):
    """A hook install that needs no approval: the plugin consent is not what is under test."""
    strength = OC.LH.Strength(harness, "detect", "git-pre-commit", "", "stubbed")
    return OC.LH.Prepared(strength, "lane-7", home, (), {})


def _prepared(tmp_path, tree, monkeypatch, harness: str) -> OC.LanePrep:
    repo, wt, home = tree
    monkeypatch.setattr(OC.LH, "prepare", lambda *a, **k: _hooks(home, harness))
    prep = OC.prepare(
        cat(tmp_path), ROUTE, repo=repo, worktree=wt, home=home, agent="lane-7",
        prompt="do it", item="X-1", binary=OC.Binary(harness, "/x/" + harness, "", False),
        require_tools=False, cfg=Config(),
    )  # fmt: skip
    assert isinstance(prep, OC.LanePrep), prep
    return prep


def test_the_family_is_more_than_one_member_and_each_has_a_descriptor():
    assert len(FAMILY) > 1, "the contract below would prove nothing about parity"
    shipped = {h.id for h in HR.load()}
    assert set(FAMILY) <= shipped, set(FAMILY) - shipped


@pytest.mark.parametrize("harness", FAMILY)
def test_a_route_template_for_each_member_has_no_problems(harness):
    assert T.problems(replace(tpl(), harness=harness)) == []


@pytest.mark.parametrize("harness", FAMILY)
def test_each_member_has_its_own_private_config_place(harness):
    lay = E.layout(harness)
    assert lay is not None, f"no [harness.{harness}] row in the provider layout"
    others = [E.layout(o) for o in FAMILY if o != harness]
    assert all((lay["dir"], lay["file"]) != (o["dir"], o["file"]) for o in others if o)
    # one template renders every member's block: the block is shared, never copied per harness
    assert {E.layout(o)["template"] for o in FAMILY} == {lay["template"]}


@pytest.mark.parametrize("harness", FAMILY)
def test_each_member_is_launched_by_the_same_contract(tmp_path, tree, monkeypatch, harness):
    prep = _prepared(tmp_path, tree, monkeypatch, harness)
    _, wt, home = tree
    lay = E.layout(harness)
    config = home / lay["dir"] / lay["file"]
    assert prep.endpoint.config == config and config.is_file()
    doc = json.loads(config.read_text())
    ep = prep.endpoint.endpoint
    # the model route: a ddflow-owned provider, named by the route, serving the route's model
    assert set(doc["provider"]) == {E.PROVIDER_PREFIX + ROUTE}
    assert doc["model"] == prep.spec.values["model"] == f"{E.PROVIDER_PREFIX}{ROUTE}/{ep.model}"
    # the lane's own ddflow server and instruction file live in that same private file
    assert doc["mcp"]["ddflow"]["environment"] == {"DDFLOW_AGENT": "lane-7"}
    assert doc["instructions"] == [str(home / "ddflow-lane" / "AGENTS.md")]
    # argv is the member's descriptor, on the member's binary
    head = HR.get(harness).headless
    assert prep.spec.argv[0] == "/x/" + harness
    assert prep.spec.argv[1 : len(head.argv)] == tuple(head.argv[1:])
    assert (head.model_flag, "{model}") == _pair_after(prep.spec.argv, head.model_flag)
    assert prep.spec.argv[-2:] == (head.file_flag, "{prompt_file}")
    assert prep.spec.cwd == str(wt) and prep.spec.home == home


@pytest.mark.parametrize("harness", FAMILY)
def test_no_lane_of_the_family_may_publish_its_session(tmp_path, tree, monkeypatch, harness):
    """A lane's HOME is private, so the person's own `share` setting is not read there: the
    lane's config must say it itself, for every member, whatever the binary's default is."""
    prep = _prepared(tmp_path, tree, monkeypatch, harness)
    assert json.loads(prep.endpoint.config.read_text())["share"] == SHARE_OFF


def _pair_after(argv: tuple[str, ...], flag: str) -> tuple[str, str]:
    at = argv.index(flag)
    return argv[at], argv[at + 1]
