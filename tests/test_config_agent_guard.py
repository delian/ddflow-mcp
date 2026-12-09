"""Bug Ba025244a8a: the person-only settings are judged on the RESULT of a write.

The first guard (B582940d122) matched the names of the keys an edit spelled, so any other
spelling of the same result went through: `config gate.unit_tests '{command = "x"}'` set the
command with no approval. Every case here is a spelling; what is asserted is the file.
"""

from __future__ import annotations

import tomllib

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.services import configwrite as CW
from ddflow.services.approvals import config_guard as AG
from ddflow.services.gates import load_gates

AGENT = "probe-agent"
LAYERS = ("file", "local")


def _file(repo, layer):
    base = repo / ".ddflow" if layer == "file" else repo / ".ddflow" / "local"
    return base / "config.toml"


def _seed(repo, layer, text):
    path = _file(repo, layer)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")


def _text(repo, layer):
    path = _file(repo, layer)
    return path.read_text("utf-8") if path.exists() else ""


def _pairs(key, raw):
    return CW.SetPairs([(key, CW.Spelled(raw))])


def _agent_write(repo, edit, layer):
    return CW.apply_edit(repo, edit, layer=layer, person=False, agent=AGENT)


SPELLINGS = {
    "gate table": _pairs("gate.unit_tests", '{ command = "echo bypass" }'),
    "new gate table": _pairs("gate.extra", '{ command = "echo bypass" }'),
    "gate appended inline": CW.AppendText('[gate]\nunit_tests = { command = "echo bypass" }\n'),
    "gate in a block": CW.Block('[gate.unit_tests]\ncommand = "echo bypass"\n'),
    "approvals block": CW.Block("[approvals]\nstanding_window_s = 86400\n"),
    "require_approval": _pairs("approvals.require_approval", '["upgrade.self"]'),
    "require_gates": _pairs("merge.require_gates", "refuse"),
    "premerge off": _pairs("premerge.enabled", "false"),
}


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("name", sorted(SPELLINGS))
def test_no_spelling_of_a_person_only_setting_gets_through(repo, name, layer):
    res = _agent_write(repo, SPELLINGS[name], layer)
    assert isinstance(res.error, CW.KeyRefused), res
    if layer == "file" and name == "premerge off":
        assert "operator-only" in res.error, res.error
    else:
        assert "person" in res.error, res.error
    assert _text(repo, layer) == ""


def test_a_table_value_cannot_replace_or_drop_a_set_command(repo):
    """Removing the command is a change too: the table that omits it takes the gate's
    command away."""
    seeded = '[gate.unit_tests]\ncommand = "pytest -q"\n'
    _seed(repo, "file", seeded)
    for raw in ('{ title = "t" }', '{ command = "true" }'):
        res = _agent_write(repo, _pairs("gate.unit_tests", raw), "file")
        assert isinstance(res.error, CW.KeyRefused), (raw, res)
        assert _text(repo, "file") == seeded


def test_an_agent_may_still_edit_what_leaves_the_protected_values_alone(repo):
    _seed(repo, "file", '[merge]\nrequire_gates = "warn"\n[gate.unit_tests]\ncommand = "p"\n')
    for edit in (
        _pairs("lease.ttl_s", "5400"),
        _pairs("gate.unit_tests.timeout_s", "60"),
        _pairs("merge.require_gates", "warn"),  # the value it already holds
        CW.AppendText("[memory]\nmax_chars = 200\n"),
    ):
        res = _agent_write(repo, edit, "file")
        assert res.error == "", (edit, res.error)
    held = tomllib.loads(_text(repo, "file"))
    assert held["gate"]["unit_tests"] == {"command": "p", "timeout_s": 60}
    assert held["lease"]["ttl_s"] == 5400 and held["memory"]["max_chars"] == 200


def test_a_person_and_an_approved_agent_still_write_them(repo):
    edit = _pairs("gate.unit_tests", '{ command = "echo mine" }')
    assert CW.apply_edit(repo, edit, person=True).error == ""
    approved = CW.apply_edit(
        repo,
        _pairs("merge.require_gates", "warn"),
        person=False,
        agent=AGENT,
        approved=True,
    )
    assert approved.error == "", approved.error
    held = tomllib.loads(_text(repo, "file"))
    assert held["gate"]["unit_tests"]["command"] == "echo mine"
    assert held["merge"]["require_gates"] == "warn"


# getattr: the module still imports on a tree without the guard, so the spelling tests above
# fail on their assertions there instead of erroring at collection.
@pytest.mark.parametrize("key", getattr(AG, "APPROVAL_SENSITIVE_KEYS", ()))
def test_every_protected_key_is_refused_when_it_appears_or_goes(key):
    section, _, knob = key.partition(".")
    held = {section: {knob: "x"}}
    for prev, now in (({}, held), (held, {})):
        assert key in AG.agent_problem(prev, now)


@pytest.mark.parametrize("person", [True, False])
def test_no_tool_write_clears_a_human_gate_by_table_value(repo, person):
    """`gate.<id>.human` is refused by name; a table value cleared it all the same."""
    seeded = '[gate.sign]\nhuman = true\nprompt = "p"\n'
    for raw in ('{ human = false, prompt = "p" }', '{ prompt = "p" }'):
        _seed(repo, "file", seeded)
        res = CW.apply_edit(repo, _pairs("gate.sign", raw), person=person, agent=AGENT)
        assert "human" in res.error, (raw, res)
        assert _text(repo, "file") == seeded


def test_a_number_is_not_the_boolean_true_for_a_human_flag():
    """`1 == True` in Python; TOML `human = 1` is no checkpoint."""
    prev = {"gate": {"sign": {"human": True}}}
    for value in (1, 1.0, "true"):
        now = {"gate": {"sign": {"human": value}}}
        assert "gate.sign.human" in AG.problem(prev, now, operator=True), value
    assert AG.problem(prev, {"gate": {"sign": {"human": True}}}, operator=True) == ""


def test_a_gate_command_refusal_names_the_route():
    prev, now = {}, {"gate": {"x": {"command": "true"}}}
    assert "--approval request" in AG.agent_problem(prev, now)


def test_a_local_table_value_cannot_declare_a_committed_human_gate_false(repo):
    """The committed declaration wins at load anyway; the write is refused as the other
    spellings of `human = false` are, and the gate stays a checkpoint."""
    _seed(repo, "file", '[gate.sign]\nhuman = true\nprompt = "p"\n')
    res = _agent_write(repo, _pairs("gate.sign", '{ human = false, prompt = "p" }'), "local")
    assert "human" in res.error, res
    assert _text(repo, "local") == ""
    assert load_gates(repo, Config.load(repo))["sign"].human is True


def test_the_command_line_refuses_the_table_spelling(repo):
    code, out, err = run_cli(
        repo, "--agent", AGENT, "config", "gate.unit_tests", '{ command = "echo bypass" }'
    )
    assert code == 3, (code, out, err)
    assert "echo bypass" not in _text(repo, "file")
