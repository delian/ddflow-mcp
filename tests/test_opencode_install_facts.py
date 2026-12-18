"""OC-install-probe: what the installed opencode 2.4.1 showed offline is what the facts say.

The probe ran on a scratch HOME with no model, endpoint or key (docs/ddflow/research/
opencode-install-probe.md). A fact it re-read carries that version; what it did not read
keeps its older status, and the background-service finding stays written beside the launch.
"""

from __future__ import annotations

from ddflow.services import harnessreg as HR
from ddflow.services.lanes import endpoint as E
from ddflow.services.lanes import opencode as OC

PROBED = "2.4.1"
PROBED_ON = "2026-12-16"
#: The descriptor facts the probe re-read: the flags and the `--auto` profile word from
#: `opencode run --help`, the binary's name from `--version` and from the process list (`ps`)
#: of the service it started. What needs a run against a model is not in this list.
REREAD = (
    "detect.process_names",
    "headless.argv",
    "headless.model_flag",
    "headless.output_flag",
    "headless.output_format",
    "headless.file_flag",
    "headless.dir_flag",
    "autonomy.profiles",
)


#: Read off the same `run --help` again for OC-descriptor-resume-effort-flags.
FLAGS_READ_ON = "2026-12-17"


def _facts() -> dict:
    return HR.get("opencode").facts


def test_the_reread_facts_carry_the_probed_version_and_are_verified():
    facts = _facts()
    for key in REREAD:
        assert facts[key]["s"] == "verified", key
        assert facts[key]["ver"] == PROBED, key
        assert facts[key]["d"] == PROBED_ON, key
        assert PROBED in facts[key]["src"], key
    assert "ps" in facts["detect.process_names"]["probe"]  # a name is read off a process, not help


def test_the_resume_flag_and_the_effort_form_are_read_on_the_probed_version():
    head = HR.get("opencode").headless
    assert head.resume_flag == "--session"
    assert head.effort_suffix == "#" and head.effort_flag == ""
    for key in ("headless.resume_flag", "headless.effort_suffix"):
        fact = _facts()[key]
        assert (fact["s"], fact["ver"], fact["d"]) == ("verified", PROBED, FLAGS_READ_ON), key
        assert PROBED in fact["src"] and fact["probe"] == "opencode run --help", key
    # what the help does not show stays written down
    assert "#variant" in _facts()["headless.effort_suffix"]["note"]


def test_an_opencode_resume_names_the_session_before_the_message():
    b = OC.Binary("opencode", "/x/opencode", f"opencode v{PROBED}", True)
    argv = OC._with_session(b, OC.argv_for(b))
    assert argv[argv.index("--session") + 1] == "{session}"
    assert argv.index("--session") < argv.index(OC.MESSAGE)


def test_the_launch_fact_records_the_background_service_the_probe_saw():
    note = _facts()["headless.argv"]["note"]
    # a run without --standalone starts a detached service that outlives it: never unrecorded
    assert "--standalone" in note and "serve --service" in note


def test_what_the_probe_did_not_read_is_not_promoted():
    facts = _facts()
    for key in ("hooks.emitter", "hooks.lane_denied_tools"):
        assert facts[key]["s"] == "unverified", key


def test_the_private_provider_block_is_verified_on_the_probed_version():
    row = E.layout("opencode")
    assert row["custom_provider"]["s"] == "verified" and row["custom_provider"]["v"] is True
    assert row["custom_provider"]["ver"] == PROBED and row["custom_provider"]["d"] == PROBED_ON
    assert [p for p in E.data_problems() if p.startswith("harness.opencode.")] == []
