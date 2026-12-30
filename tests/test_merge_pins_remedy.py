"""The command a refused merge names for its pins lets a standing rule answer
(B-pins-merge-remedy-skips-standing-rule).

It ended in `--approval request`, which asks a person whatever rule the operator has set. Without it a
rule answers when one covers the pin, and the same command files the request when none does.
"""

# ruff: noqa: F811  (fixtures imported from pins_guard_support)
import json
import re
import shlex

from conftest import run_cli
from pins_guard_support import (  # noqa: F401
    LINES,
    _bypass,
    _code,
    _commit,
    _merge,
    proj,
    tree,
)

from ddflow.api.lifecycle import merge_landing as ML
from ddflow.api.lifecycle import merge_pins as MP
from ddflow.config import Config
from ddflow.services import pins_cover as PC


def _named(reason: str) -> list[list[str]]:
    """The `ddflow pins regenerate` commands a refusal names, as words."""
    found = re.findall(r"`ddflow (pins regenerate[^`]*)`", reason)
    return [shlex.split(line) for line in found]


def _refused(proj, tree) -> str:
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work, and the pin with it")
    out = _merge(proj)
    assert out.exit == 3, out.reason
    return out.reason


def test_an_unapproved_pin_names_the_plain_command_for_each_recipe(proj, tree):
    reason = _refused(proj, tree)
    assert _named(reason) == [["pins", "regenerate", "--only", "golden-snapshots"]], reason
    assert "--approval request" not in reason and "standing rule" in reason


def test_run_by_an_agent_it_files_the_request_when_no_rule_answers(proj, tree):
    (words,) = _named(_refused(proj, tree))
    code, out, err = run_cli(tree, *words, agent="bot")
    assert code == 3 and "approval Q" in out + err, out + err
    code, out, _err = run_cli(proj, "--json", "approvals", "pending")
    assert [r["verb"] for r in json.loads(out)["approvals_pending"]] == ["pins.regenerate"]


def test_a_pin_whose_recipe_is_gone_is_told_the_same():
    """Its command comes after the recipe is back, and is answered in the same way."""
    lost = MP._remedy(Config(), [PC.Unapproved(path="snap.txt", commit="c" * 40, recipe="")])
    assert "needs its recipe back" in lost and "`ddflow pins regenerate --only NAME`" in lost
    assert "standing rule" in lost and "--approval" not in lost
    both = MP._remedy(
        Config(),
        [
            PC.Unapproved(path="a", commit="c" * 40, recipe="one"),
            PC.Unapproved(path="b", commit="c" * 40, recipe=""),
        ],
    )
    assert "--only one`" in both and "--only NAME`" in both and both.count("standing rule") == 1


def test_stale_pins_are_named_one_command_each():
    said = ML._pin_commands(["golden-snapshots", "a b"])
    assert said == (
        "`ddflow pins regenerate --only golden-snapshots` and `ddflow pins regenerate --only 'a b'`"
    )
    many = ML._pin_commands([f"r{n}" for n in range(9)] + ["a b"])
    assert many.count("`ddflow pins") == 8 and "(and the same for r8, 'a b')" in many
    assert "--approval" not in many
