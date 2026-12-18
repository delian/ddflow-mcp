"""OC-descriptor-resume-effort-flags: an effort that is a model-id suffix, not a flag.

opencode 2.4.1 has no effort flag: `run --help` gives `--model provider/model#variant`. A
descriptor says that with `[headless] effort_suffix`, for any harness; the spawn plan and the
generic launch spec append it to the model id, and refuse an effort that has no model to carry it.
"""

from __future__ import annotations

import pytest
from test_spawn_plan import _inputs, _spec

from ddflow.config_sections.spawn import SpawnConfig
from ddflow.infra.paths import package_dir
from ddflow.services import harnessreg as HR
from ddflow.services.harnessv2 import Headless
from ddflow.services.lane_driver import LaunchSpec, Result, spec_from_headless
from ddflow.services.spawn import plan as P

ANY_MODEL = SpawnConfig(require_model=False)


def _refused(plan) -> list[str]:
    return [r["code"] for r in plan.refused]


def test_opencode_plan_carries_the_effort_in_the_model_id():
    plan = P.plan(_spec("opencode", model="prov/m", effort="high"), _inputs("opencode"))
    assert plan.ready, plan.refused
    argv = plan.agent_action["argv"]
    assert argv[argv.index("--model") + 1] == "prov/m#high"
    assert argv.count("high") == 0 and "--variant" not in argv


def test_opencode_plan_without_effort_leaves_the_model_id_alone():
    argv = P.plan(_spec("opencode", model="prov/m"), _inputs("opencode")).agent_action["argv"]
    assert argv[argv.index("--model") + 1] == "prov/m"


def test_a_suffix_effort_with_no_model_is_refused_not_dropped():
    plan = P.plan(_spec("opencode", model="", effort="high"), _inputs("opencode", spawn=ANY_MODEL))
    assert "effort_needs_model" in _refused(plan)


def test_a_model_that_already_names_a_variant_is_not_given_a_second():
    plan = P.plan(_spec("opencode", model="prov/m#low", effort="high"), _inputs("opencode"))
    assert "effort_conflicts_model" in _refused(plan)


def test_a_flag_harness_is_unchanged():
    argv = P.plan(_spec("kilo", effort="high"), _inputs("kilo")).agent_action["argv"]
    assert argv[argv.index("--variant") + 1] == "high" and argv[argv.index("--model") + 1] == "m"


def test_the_generic_launch_spec_appends_any_descriptors_suffix():
    head = Headless(argv=("a",), model_flag="-m", effort_suffix="@")
    spec = spec_from_headless("x", head, model="p/m", effort="max", cwd="/w")
    assert isinstance(spec, LaunchSpec)
    assert spec.values["model"] == "p/m@max" and "{effort}" not in spec.argv
    assert spec.argv == ("a", "-m", "{model}")


@pytest.mark.parametrize("model", ["", "p/m@low"])
def test_the_generic_launch_spec_never_guesses(model):
    head = Headless(argv=("a",), model_flag="-m", effort_suffix="@")
    got = spec_from_headless("x", head, model=model, effort="max")
    assert isinstance(got, Result) and got.status == "unavailable"


def _descriptor(old: str, new: str) -> str:
    """The shipped opencode descriptor with one line replaced."""
    text = (package_dir() / "harnesses" / "opencode.toml").read_text(encoding="utf-8")
    assert old in text
    return text.replace(old, new)


@pytest.mark.parametrize(
    "old,new",
    [
        ('model_flag = "--model"\n', ""),  # nothing to carry it
        ('effort_suffix = "#"', 'effort_suffix = "#"\neffort_flag = "--effort"'),  # two forms
        ('effort_suffix = "#"', 'effort_suffix = "a b"'),
    ],
)
def test_a_descriptor_with_an_unusable_suffix_is_refused(old, new):
    with pytest.raises(HR.DescriptorError, match="effort_suffix"):
        HR.parse(_descriptor(old, new), "opencode")


def test_another_separator_loads_for_any_harness():
    h = HR.parse(_descriptor('effort_suffix = "#"', 'effort_suffix = ":"'), "opencode")
    assert h.headless is not None and h.headless.effort_suffix == ":"
