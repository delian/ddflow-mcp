"""XA-headless-dir-file-fields: the working-directory flag and the task-file flag are descriptor data.

`[headless] dir_flag` carries the lane's worktree ({dir}) and `[headless] file_flag` carries the
private task file ({prompt_file}); `lane_driver.spec_from_headless` renders both for any agent that
names them, and the kilo/opencode lane (`lanes/opencode.argv_for`) reads them from the descriptor
instead of keeping `--dir` and `--file` as code constants. No agent runs here.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from ddflow.services import harnessreg as HR
from ddflow.services import lane_driver as LD
from ddflow.services.harnessv2 import Autonomy, DescriptorError, Headless
from ddflow.services.lanes import opencode as OC

ROOT = Path(__file__).resolve().parents[1]
AUTO = Autonomy(profiles={"auto": "--auto"})


def _head(**kw) -> Headless:
    base = {"argv": ("agent", "run"), "model_flag": "--model", "autonomy": "auto"}
    return Headless(**{**base, **kw})


def test_a_dir_flag_carries_the_lane_worktree():
    spec = LD.spec_from_headless("a", _head(dir_flag="--dir"), autonomy=AUTO, cwd="/w")
    assert spec.argv == ("agent", "run", "--dir", "{dir}", "--auto")
    assert spec.values["dir"] == "/w"


def test_no_dir_flag_and_no_cwd_add_nothing():
    assert "--dir" not in LD.spec_from_headless("a", _head(), autonomy=AUTO, cwd="/w").argv
    assert "--dir" not in LD.spec_from_headless("a", _head(dir_flag="--dir"), autonomy=AUTO).argv


def test_a_file_flag_carries_the_task_file_last():
    spec = LD.spec_from_headless(
        "a",
        _head(file_flag="--file", output_flag="--format", output_format="json"),
        autonomy=AUTO,
        prompt="do it",
    )
    # --file takes a list in kilo and opencode, so it is the last flag
    assert spec.argv[-2:] == ("--file", "{prompt_file}")
    assert spec.argv.index("--format") < spec.argv.index("--file")


def test_a_file_flag_without_a_prompt_or_with_the_slot_in_argv_is_not_added_twice():
    assert "--file" not in LD.spec_from_headless("a", _head(file_flag="--file"), autonomy=AUTO).argv
    head = _head(argv=("agent", "run", "--file", "{prompt_file}"), file_flag="--file")
    spec = LD.spec_from_headless("a", head, autonomy=AUTO, prompt="x")
    assert spec.argv.count("{prompt_file}") == 1


@pytest.mark.parametrize("field", ["dir_flag", "file_flag"])
@pytest.mark.parametrize("bad", ["dir", "--a b", "-"])
def test_a_flag_that_is_not_one_flag_word_is_refused(field, bad):
    raw = (ROOT / "ddflow/harnesses/kilo.toml").read_text("utf-8")
    raw = re.sub(rf"(?m)^{field} = .*\n", "", raw)  # drop the shipped value, if any
    raw = raw.replace("[headless]\n", f'[headless]\n{field} = "{bad}"\n', 1)
    raw = re.sub(rf'(?ms)^\[facts\."headless\.{field}"\].*?(?=^\[)', "", raw)
    with pytest.raises(DescriptorError, match=field):
        HR.parse(raw, "kilo")


@pytest.mark.parametrize(("hid", "dir_flag"), [("kilo", "--dir"), ("opencode", "")])
def test_kilo_and_opencode_declare_their_directory_and_file_flag_facts(hid, dir_flag):
    hl = HR.get(hid).headless
    assert (hl.dir_flag, hl.file_flag) == (dir_flag, "--file")
    for key in ("headless.dir_flag", "headless.file_flag"):
        fact = HR.get(hid).facts[key]
        assert fact["s"] == "verified" and fact["d"] and fact["src"], key


def test_the_lane_argv_reads_the_flags_from_the_descriptor():
    b = OC.Binary("kilo", "/x/kilo", "7.8.27", True)
    kilo = HR.get("kilo")
    moved = dataclasses.replace(
        kilo, headless=dataclasses.replace(kilo.headless, dir_flag="--cwd", file_flag="-f")
    )
    argv = OC.argv_for(b, descriptor=moved)
    assert argv[argv.index("--cwd") + 1] == "{dir}" and "--dir" not in argv
    assert argv[-2:] == ("-f", "{prompt_file}") and "--file" not in argv


def test_an_old_opencode_descriptor_dir_flag_is_ignored_for_v2_upgrade():
    b = OC.Binary("opencode", "/x/opencode", "opencode v2.3.0", True)
    current = HR.get("opencode")
    legacy = dataclasses.replace(
        current, headless=dataclasses.replace(current.headless, dir_flag="--dir")
    )

    argv = OC.argv_for(b, descriptor=legacy)

    assert "--dir" not in argv and "--worktree" not in argv
    assert argv[-2:] == ("--file", "{prompt_file}")


def test_an_opencode_v1_descriptor_dir_flag_still_renders():
    b = OC.Binary("opencode", "/x/opencode", "1.19.0", True)
    current = HR.get("opencode")
    legacy = dataclasses.replace(
        current, headless=dataclasses.replace(current.headless, dir_flag="--dir")
    )

    argv = OC.argv_for(b, descriptor=legacy)

    assert argv[argv.index("--dir") + 1] == "{dir}"
    assert argv[-2:] == ("--file", "{prompt_file}")


def test_a_lane_whose_descriptor_names_no_file_flag_is_refused():
    b = OC.Binary("kilo", "/x/kilo", "7.8.27", True)
    kilo = HR.get("kilo")
    bare = dataclasses.replace(kilo, headless=dataclasses.replace(kilo.headless, file_flag=""))
    with pytest.raises(ValueError, match="file_flag"):
        OC.argv_for(b, descriptor=bare)


def test_an_agent_without_the_flags_launches_as_before():
    hermes = HR.get("hermes")
    spec = LD.spec_from_headless(
        "h", hermes.headless, autonomy=hermes.autonomy, cwd="/w", prompt="x"
    )
    assert "--dir" not in spec.argv and "--file" not in spec.argv


def test_an_old_override_without_the_file_flag_is_refused_with_its_fix_not_a_traceback():
    b = OC.Binary("kilo", "/x/kilo", "7.8.27", True)
    kilo = HR.get("kilo")
    bare = dataclasses.replace(kilo, headless=dataclasses.replace(kilo.headless, file_flag=""))
    got = OC.lane_argv(b, descriptor=bare)
    assert isinstance(got, LD.Result) and got.status == "unavailable"
    assert "file_flag" in got.detail and ".ddflow/harnesses.d/kilo.toml" in got.detail
    assert OC.lane_argv(b) == OC.argv_for(b)
