"""P-spawn.facts: how delegation behaves per harness, recorded as descriptor facts.

The facts live in each descriptor's reserved `[spawn]` section (flat `native.*` and `process.*`
keys) with provenance in `[facts."spawn.<key>"]`. The typed, strictly loaded section is
P-spawn.descriptor's job; this file holds the falsifiable claims of the research item:

- every harness the item names carries the full set of native keys, each with a fact record;
- a value nobody read is `unknown` with status `unverified` (never guessed, never believed);
- `verified` / `documented` carry a source, a date, and (verified) the probe that re-reads it;
- the two binaries installed here (claude, kilo) have a free `--help` probe behind a verified fact;
- the Kilo task tool's blocking stays an operator-observed LEAD (`unverified`), while opencode's
  blocking is observed on 1.19.0 and 2.3.0 and its V2 documentation difference is recorded, not merged;
- the research document lists every harness and says which probes need consent or credentials.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.services import harnessreg

DOC = Path(__file__).resolve().parent.parent / "docs/ddflow/research/spawn-semantics.md"
TARGETS = (
    "claude",
    "kilo",
    "opencode",
    "codex",
    "gemini",
    "cursor",
    "antigravity",
    "copilot",
    "cline",
    "grok",
)
NATIVE = (
    "tool",
    "blocking",
    "background",
    "steer",
    "resume",
    "abort",
    "result",
    "depth",
    "isolation",
)
TRI = ("blocking", "background", "steer", "resume", "abort")
TRI_VALUES = ("yes", "no", "unknown")


def spawn(agent: str):
    h = harnessreg.get(agent)
    assert h is not None, agent
    assert "spawn" in h.reserved, f"{agent}: no [spawn] section"
    return h, h.reserved["spawn"].values


@pytest.mark.parametrize("agent", TARGETS)
def test_every_target_has_every_native_key_with_a_fact(agent):
    h, values = spawn(agent)
    for key in NATIVE:
        assert f"native.{key}" in values, f"{agent}: native.{key} missing"
        assert f"spawn.native.{key}" in h.facts, f"{agent}: native.{key} has no fact record"
    for key in values:
        assert f"spawn.{key}" in h.facts, f"{agent}: {key} has no fact record"


@pytest.mark.parametrize("agent", TARGETS)
def test_three_valued_keys_use_the_vocabulary(agent):
    _, values = spawn(agent)
    for key in TRI:
        assert values[f"native.{key}"] in TRI_VALUES, (agent, key, values[f"native.{key}"])


@pytest.mark.parametrize("agent", TARGETS)
def test_unknown_stays_unknown_and_a_read_fact_is_sourced(agent):
    h, values = spawn(agent)
    for key, value in values.items():
        node = h.facts[f"spawn.{key}"]
        if value == "unknown":
            assert node["s"] == "unverified", f"{agent}.{key}: unknown but {node['s']}"
        elif node["s"] in ("verified", "documented"):
            assert node["src"], (agent, key)
            assert len(node["d"]) == 10 and node["d"][4] == "-", (agent, key, node["d"])
        if node["s"] == "verified":
            assert node.get("probe"), f"{agent}.{key}: verified without the probe that read it"
            assert node.get("ver"), f"{agent}.{key}: verified without a tool version"


@pytest.mark.parametrize("agent", ("claude", "kilo"))
def test_installed_binaries_have_a_free_help_probe(agent):
    h, _ = spawn(agent)
    probes = [
        n["probe"]
        for k, n in h.facts.items()
        if k.startswith("spawn.") and n["s"] == "verified" and "--help" in n.get("probe", "")
    ]
    assert probes, f"{agent}: no verified spawn fact read from --help"


def test_kilo_blocking_is_a_lead_not_a_fact():
    h, values = spawn("kilo")
    node = h.facts["spawn.native.blocking"]
    assert values["native.blocking"] == "yes"
    assert node["s"] == "unverified"
    assert "operator" in node["note"].lower()
    # the independent route: a server session plus an async prompt does not block (claim 1, second half)
    assert "prompt_async" in values["process.steer"]
    assert h.facts["spawn.process.steer"]["s"] == "unverified"


def test_opencode_blocking_observed_and_the_docs_difference_is_kept():
    """B-control-session-foreground: V2 documentation does not erase the operator's observation."""
    h, values = spawn("opencode")
    node = h.facts["spawn.native.blocking"]
    assert values["native.blocking"] == "yes"
    assert node["s"] == "verified" and node["ver"] == "2.3.0"
    note = node["note"].lower()
    for observed in ("ctrl+b", "1.19.0", "always run in the background", "official v2"):
        assert observed in note


def test_claude_background_and_continue_are_recorded():
    h, values = spawn("claude")
    assert values["native.background"] == "yes"
    assert (
        values["native.steer"] == "yes"
        and "SendMessage"
        in values["native.result"] + values["native.tool"] + h.facts["spawn.native.steer"]["note"]
    )
    assert "--bg" in values["process.session"]


def test_claude_declares_its_effective_background_argument_name():
    """B-control-session-foreground rubber-duck #1: the name is descriptor data, not code."""
    from ddflow.services.spawn import facts as F

    got = F.load("claude")
    assert got.spawn.get("native.background_arg") == "run_in_background"
    assert got.native.arguments[got.spawn.get("native.background_arg")] is True


@pytest.mark.parametrize(
    "agent", ("codex", "gemini", "cursor", "antigravity", "copilot", "cline", "grok")
)
def test_not_installed_here_means_no_verified_fact(agent):
    h, values = spawn(agent)
    for key in values:
        assert h.facts[f"spawn.{key}"]["s"] != "verified", (
            f"{agent}.{key} verified without a binary"
        )


def test_research_document_covers_every_harness_and_consent():
    text = DOC.read_text(encoding="utf-8")
    for agent in TARGETS:
        assert f"## {agent}" in text, f"{agent}: no section"
    for word in ("Probe", "unverified", "consent", "needs-operator-credentials", "FALSIFIER"):
        assert word in text, word
    for n in range(1, 8):
        assert f"Claim {n}" in text, f"claim {n}"


def test_research_reconciles_the_opencode_v2_background_contract_with_observed_blocking():
    """B-control-session-foreground: record both sides instead of guessing a new task flag."""
    text = " ".join(DOC.read_text(encoding="utf-8").split())
    for evidence in ("2.3.0", "Ctrl+B", "official V2", "always run in the background"):
        assert evidence in text


@pytest.mark.parametrize("filename", ("opencode.md", "kilo-cline.md"))
def test_driver_guidance_plans_safe_background_routes_without_manual_detachment(filename):
    """B-control-session-foreground: emitted guidance and its template make the same safe promise."""
    root = Path(__file__).resolve().parent.parent
    template = root / "ddflow/templates/drivers/deltas" / filename
    emitted = root / "docs/ddflow/drivers/deltas" / filename
    body = template.read_text(encoding="utf-8")
    assert body in emitted.read_text(encoding="utf-8")
    text = " ".join(body.split())
    assert "`ddflow spawn --plan`" in text
    assert "Never require Ctrl+B or any other manual detachment." in text
    assert "background" in text.lower() and "native" in text.lower()


def test_copilot_plans_carry_the_task_after_its_prompt_flag_not_as_a_subcommand():
    """Ba6b92a358e: copilot's positional is a subcommand; the one-shot form is `copilot -p <text>`."""
    from ddflow.config_sections.spawn import SpawnConfig
    from ddflow.services.spawn import facts as F
    from ddflow.services.spawn import plan as P

    argv = list(F.load("copilot").argv)
    assert argv[argv.index("{brief}") - 1] == "-p", argv
    inp = P.Inputs(
        spawn=SpawnConfig(), repo="/w", master="claude", caller_agent=True, remote=False,
        facts=F.load("copilot"), binary="", brief="fix the parser", item=None, route=None,
        budget_ceiling=5.0,
    )  # fmt: skip
    plan = P.plan(P.Spec(worker="copilot", model="m"), inp)
    got = plan.agent_action["argv"]
    assert got[:3] == ["copilot", "-p", "fix the parser"], got
