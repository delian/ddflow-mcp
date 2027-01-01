"""RV-hex-reviewer-checklist: the reviewer prompts carry the r-hexagonal-clean-architecture checklist.

The checklist is DATA (a prompt template, `review_checklist`, operator-editable like the other prompts),
rendered into the reviewer's system prompt (critic, rubber_duck) and into the instruction of each
review gate (critic, rubber_duck, standards). The reviewer's evidence rules do not change."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import prompts as PR
from ddflow.services.gates.defs import load_gates
from ddflow.services.review import checklist as CK

PHRASES = (
    "os, socket, subprocess, tempfile",
    "third-party",
    "ddflow/adapters",
    "ddflow/infra",
    "datetime.now",
    "time.time",
    "os.environ",
    "fake",
    "conformance test",
    "docs page",
    "Ports and adapters",
    "unless the code sits behind a port",
)
REVIEW_GATES = ("critic", "rubber_duck", "standards")


def _flat(text: str) -> str:
    """Whitespace folded: a phrase may wrap across a line in the prompt."""
    return " ".join(text.split())


def _gate_text(repo: Path, gate_id: str) -> str:
    cfg = Config.load(repo)
    gd = load_gates(repo, cfg)[gate_id]
    tmpl = PR.resolve("gate_instruction", repo, PR.overrides_from(cfg))
    return _flat(
        PR.render(tmpl, gate=gd, item="T1", checklist=CK.text(repo, PR.overrides_from(cfg)))
    )


def test_the_checklist_is_a_registered_prompt_with_every_check():
    assert "review_checklist" in PR.TEMPLATE_NAMES
    shipped = _flat(PR.resolve("review_checklist").text)
    for phrase in PHRASES:
        assert phrase in shipped, phrase
    assert len(shipped) < 2400, "the checklist rides on every review request: keep it short"


def test_the_checklist_names_the_exceptions_the_guard_of_test_code_holds():
    """Q04647029a0 and D-ports-rule-portable-path-calls: reviewer and guard say the same."""
    import test_ports_in_tests as guard

    shipped = _flat(PR.resolve("review_checklist").text)
    assert "Test code counts too" in shipped and "Portable pathlib calls need no port" in shipped
    for package in guard.FRAMEWORK:
        assert package.strip("_") in shipped, package
    for path in (guard.BASELINE, Path(guard.__file__)):
        assert path.relative_to(guard.ROOT).as_posix() in shipped, path
    count = ("no", "one", "two", "three", "four", "five", "six", "seven")[len(guard.HELPERS)]
    assert f"its {count} HELPERS" in shipped, "a helper more or less changes the text too"


def test_the_reviewer_system_prompt_carries_it_and_keeps_the_evidence_rules(repo):
    system = _flat(CK.system_prompt(repo, {}, extra_rules=""))
    for phrase in PHRASES:
        assert phrase in system, phrase
    # the evidence rules and the status block are unchanged
    assert "REFUTE it, not to praise it" in system
    assert "If you are uncertain about something, report nothing" in system
    assert "STATUS: FINDINGS 1" in system and "STATUS: NO FINDINGS" in system
    assert "FINDING HIGH path/to/file.py:42" in system and "(HIGH, MEDIUM or LOW)" in system


@pytest.mark.parametrize("gate_id", REVIEW_GATES)
def test_each_review_gate_instruction_carries_it(repo, gate_id):
    text = _gate_text(repo, gate_id)
    for phrase in PHRASES:
        assert phrase in text, (gate_id, phrase)


@pytest.mark.parametrize("gate_id", ("implement", "ci", "research", "dedupe"))
def test_other_gates_do_not(repo, gate_id):
    assert "Ports and adapters" not in _gate_text(repo, gate_id)


def test_an_operator_prompt_replaces_it_and_an_empty_one_removes_the_section(repo, tmp_path):
    mine = tmp_path / "mine.md"
    mine.write_text("Check the diff for MY-RULE only.\n", encoding="utf-8")
    system = CK.system_prompt(repo, {"review_checklist": str(mine)}, extra_rules="")
    assert "MY-RULE" in system and "Ports and adapters" not in system
    empty = tmp_path / "empty.md"
    empty.write_text("\n", encoding="utf-8")
    bare = CK.system_prompt(repo, {"review_checklist": str(empty)}, extra_rules="")
    assert "Architecture checklist" not in bare and "REFUTE it" in bare


def test_the_project_extra_rules_still_follow_the_checklist(repo):
    system = CK.system_prompt(repo, {}, extra_rules="Also check the migrations.")
    assert system.index("Ports and adapters") < system.index("Project-specific rules")
    assert "Also check the migrations." in system
