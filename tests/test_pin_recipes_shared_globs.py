"""Bbc580261fb: the standing rule `pins_regenerate` only covers a recipe whose files all lie inside
`[lease].shared_globs`. Moving a recipe's file (the knob table went from README.md to
docs/guide/configuration.md) without moving the glob silently turned the rule off for that recipe
and made lanes lease-conflict on the file. This guard reads the COMMITTED config and recipes file
(never the machine-local layer) and asks the rule's own predicate."""

from __future__ import annotations

import tomllib
from pathlib import Path

from ddflow.config import Config
from ddflow.core.admission import is_shared
from ddflow.services import pins as PN
from ddflow.services.approvals import policy as PO

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = True  # reads the committed config and recipes: no import reaches it from a change


def _committed_cfg() -> Config:
    cfg = Config()
    cfg.root = ROOT
    data = tomllib.loads((ROOT / ".ddflow" / "config.toml").read_text(encoding="utf-8"))
    cfg.lease.shared_globs = list(data["lease"]["shared_globs"])
    named = data.get("approvals", {}).get("policy_pin_recipes")
    if named is not None:  # a committed override of the standing list is the list to guard
        cfg.approvals.policy_pin_recipes = list(named)
    return cfg


def test_every_standing_pin_recipe_is_covered_by_shared_globs():
    cfg = _committed_cfg()
    recipes = {r.name: r for r in PN.load_recipes(ROOT, cfg)}
    named = cfg.approvals.policy_pin_recipes
    assert named, "the standing rule has no recipes to cover"
    for name in named:
        assert name in recipes, f"policy_pin_recipes names {name!r}, which .ddflow/pins.toml lacks"
        outside = [f for f in recipes[name].files if not is_shared(f, cfg.lease.shared_globs)]
        assert not outside, (
            f"recipe {name!r} writes {outside}, outside [lease].shared_globs in "
            ".ddflow/config.toml: the standing pins_regenerate rule refuses it"
        )
        assert PO._generated_recipe(None, name, cfg), name


def test_every_pins_toml_recipe_is_covered_by_shared_globs():
    """GM-pin-recipes-shared-globs: not only the standing list: EVERY recipe in .ddflow/pins.toml
    (loop-transcript, knowledge-pin were outside), so no generated file sits outside the globs."""
    cfg = _committed_cfg()
    recipes = PN.load_recipes(ROOT, cfg)
    assert recipes, "no recipes in .ddflow/pins.toml"
    for recipe in recipes:
        outside = [f for f in recipe.files if not is_shared(f, cfg.lease.shared_globs)]
        assert not outside, (
            f"recipe {recipe.name!r} writes {outside}, outside [lease].shared_globs in "
            ".ddflow/config.toml"
        )
