"""fix-B2da8e409cc: a lane leaves no background service of its agent behind.

opencode 2.x keeps one shared background server per HOME (`opencode serve --service`); a command
that starts it leaves it running after the command ends. A lane has a private HOME, so such a
service would be the lane's own, and nothing ended it. Two descriptor facts close that, for any
harness that declares them (no harness is named in the code that reads them):

- ``[headless] standalone_flag`` (with ``standalone_since``): the flag that gives a run a private
  server which ends with the run; passed only to a binary whose READ version has it.
- ``[headless] lane_end_argv`` (with ``lane_end_since``, ``lane_end_when``, ``lane_end_timeout_s``):
  the agent's own command that ends what it left running, run under the lane's HOME at cleanup.

The stub binary below stands for the agent: no real agent, model, network or HOME is touched.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.services import harnessreg as HR
from ddflow.services import harnessv2 as V2
from ddflow.services.harnessv2 import DescriptorError, Headless
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR

ROOT = Path(__file__).resolve().parents[1]
#: Every harness the opencode transport launches, as the registry holds it (never typed here).
FAMILY = tuple(n for n in PR.EXTENSIONS.names() if PR.EXTENSIONS[n].transport == OC.TRANSPORT)
#: Where the stub registers its "service", relative to HOME: the descriptor's own value.
STUB = """\
#!{python}
import os, pathlib, sys
VERSION = {version!r}
MAJOR = int(VERSION.split(".")[0])
home = pathlib.Path(os.environ["HOME"])
reg = home / {registration!r}
args = sys.argv[1:]
if args == ["--version"]:
    print("stub v" + VERSION)
elif args[:2] == ["service", "stop"]:
    if MAJOR < 2:
        sys.exit("unknown command: service")
    (home / "stop-calls").open("a").write(os.environ.get("XDG_STATE_HOME", "-") + "\\n")
    reg.unlink(missing_ok=True)
elif args[:1] == ["run"]:
    if {flag!r} in args:
        if MAJOR < 2:
            sys.exit("Unrecognized flag: " + {flag!r})
    elif MAJOR >= 2:  # what the bug feared: a run without the flag leaves a service
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.write_text("{{}}")
else:
    sys.exit("stub: unexpected " + repr(args))
"""


def _head(harness: str) -> Headless:
    return HR.get(harness).headless


def _declaring() -> str:
    """A family member whose shipped descriptor declares both facts (today: opencode)."""
    found = [n for n in FAMILY if _head(n).standalone_flag and _head(n).lane_end_argv]
    assert found, "no member of the family declares a standalone flag and an end command"
    return found[0]


def _stub(tmp_path: Path, harness: str, version: str) -> Path:
    head = _head(harness)
    exe = tmp_path / f"bin-{version}" / harness
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text(
        STUB.format(
            python=sys.executable,
            version=version,
            registration=head.lane_end_when,
            flag=head.standalone_flag,
        )
    )
    exe.chmod(0o755)
    return exe


def _binary(harness: str, exe: Path) -> OC.Binary:
    got = OC.select((harness,), environ={OC.ENV_PATTERN.format(harness.upper()): str(exe)})
    assert isinstance(got, OC.Binary) and got.read, got
    return got


def _run(argv: tuple[str, ...], home: Path) -> subprocess.CompletedProcess:
    values = {"{model}": "p/m", "{prompt_file}": str(home / "prompt.txt"), "{dir}": str(home)}
    words = [values.get(w, w) for w in argv]
    return subprocess.run(
        words,
        env={"HOME": str(home), "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---- the version predicate: one definition, harness-neutral ---------------------------------


@pytest.mark.parametrize(
    ("version", "since", "want"),
    [
        ("opencode v2.4.1", "2", True),
        ("2.4.1", "2.4", True),
        ("2.3.0", "2.4", False),
        ("1.19.0", "2", False),
        ("10.0.0", "2", True),  # numbers, not text: 10 is after 2
        ("7.8.40", "", True),  # no `since`: every version has it
        ("opencode v2.0.0-rc.1", "2", False),  # a pre-release is before its release
        ("2.4.1+build.7", "2.4.1", True),
        ("", "2", None),  # an unread version decides nothing
        ("nightly", "2", None),
        ("", "", True),
    ],
)
def test_a_version_is_compared_as_numbers_and_an_unread_one_decides_nothing(version, since, want):
    assert V2.version_at_least(version, since) is want


# ---- the descriptor facts -------------------------------------------------------------------


def test_the_reference_member_declares_its_private_server_flag_and_its_end_command():
    harness = _declaring()
    head = _head(harness)
    assert head.standalone_flag.startswith("--") and head.standalone_since
    assert head.lane_end_argv[0] == harness and len(head.lane_end_argv) > 1
    assert head.lane_end_since and head.lane_end_when and head.lane_end_timeout_s > 0
    assert head.lane_end_pid_key, "the stop signals a registered pid: it must be checked first"
    facts = HR.get(harness).facts
    for key in ("headless.standalone_flag", "headless.lane_end_argv"):
        assert facts[key]["s"] == "verified" and facts[key]["ver"] and facts[key]["probe"], key


def test_a_member_without_a_background_service_declares_neither():
    quiet = [n for n in FAMILY if not _head(n).standalone_flag]
    assert quiet, "the family has a member whose runs leave no service (kilo): keep one covered"
    for harness in quiet:
        assert _head(harness).lane_end_argv == ()
        b = OC.Binary(harness, "/x/" + harness, "99.0.0", True)
        assert OC.argv_for(b) == OC.argv_for(dataclasses.replace(b, version="0.0.1"))
        assert OC.end_lane(Path("/nonexistent-home")) == ""


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("standalone_flag", '"standalone"'),
        ("standalone_flag", '"--a b"'),
        ("standalone_since", '"two"'),
        ("lane_end_since", '"v2"'),
        ("lane_end_when", '"/abs/service.json"'),
        ("lane_end_when", '"../service.json"'),
        ("lane_end_argv", '["only-the-binary"]'),
        ("lane_end_timeout_s", "0"),
        ("lane_end_pid_key", "7"),
    ],
)
def test_a_malformed_value_is_refused_by_name(field, bad):
    harness = _declaring()
    raw = (ROOT / f"ddflow/harnesses/{harness}.toml").read_text("utf-8")
    assert re.search(rf"(?m)^{field} = ", raw), f"the shipped descriptor sets {field}"
    raw = re.sub(rf"(?m)^{field} = .*$", f"{field} = {bad}", raw, count=1)
    with pytest.raises(DescriptorError, match=field):
        HR.parse(raw, harness)


@pytest.mark.parametrize(
    ("dependent", "needs"),
    [
        ("standalone_since", "standalone_flag"),
        ("lane_end_since", "lane_end_argv"),
        ("lane_end_when", "lane_end_argv"),
        ("lane_end_pid_key", "lane_end_when"),
    ],
)
def test_a_condition_without_the_fact_it_conditions_is_refused(dependent, needs):
    harness = _declaring()
    raw = (ROOT / f"ddflow/harnesses/{harness}.toml").read_text("utf-8")
    raw = re.sub(rf"(?m)^{needs} = .*\n", "", raw, count=1)
    with pytest.raises(DescriptorError, match=needs):
        HR.parse(raw, harness)
    assert dependent  # each dependent key is present in the shipped file (the test above)


def test_an_orphaned_end_timeout_is_refused_by_its_own_name():
    harness = _declaring()
    raw = (ROOT / f"ddflow/harnesses/{harness}.toml").read_text("utf-8")
    for key in ("lane_end_argv", "lane_end_since", "lane_end_when", "lane_end_pid_key"):
        raw = re.sub(rf"(?m)^{key} = .*\n", "", raw, count=1)
    with pytest.raises(DescriptorError, match="lane_end_timeout_s needs"):
        HR.parse(raw, harness)


# ---- the launch -----------------------------------------------------------------------------


def test_a_version_with_the_flag_gets_it_right_after_the_run_command():
    harness = _declaring()
    head = _head(harness)
    argv = OC.argv_for(OC.Binary(harness, "/x/a", f"{harness} v2.4.1", True))
    at = len(head.argv)  # the binary, the run command words, then the flag
    assert argv[at] == head.standalone_flag and argv[at + 1] == OC.MESSAGE
    assert argv.count(head.standalone_flag) == 1
    assert argv[-2:] == (head.file_flag, "{prompt_file}")


@pytest.mark.parametrize(("version", "read"), [("1.19.0", True), ("", False), ("2.4.1", False)])
def test_a_version_without_the_flag_or_an_unread_one_does_not_get_it(version, read):
    harness = _declaring()
    argv = OC.argv_for(OC.Binary(harness, "/x/a", version, read))
    assert _head(harness).standalone_flag not in argv


def test_an_unread_version_is_reported_and_a_read_one_is_not():
    harness = _declaring()
    flag = _head(harness).standalone_flag
    note = OC.service_note(OC.Binary(harness, "/x/a", "", False))
    assert flag in note and "version" in note
    assert flag in OC.service_note(OC.Binary(harness, "/x/a", "nightly", True))  # read, no number
    assert OC.service_note(OC.Binary(harness, "/x/a", "2.4.1", True)) == ""
    assert OC.service_note(OC.Binary(harness, "/x/a", "1.19.0", True)) == ""


def test_the_flag_and_its_first_version_are_data_for_any_member():
    """No harness branch: the member that declares none today obeys a descriptor that does."""
    quiet = next(n for n in FAMILY if not _head(n).standalone_flag)
    desc = HR.get(quiet)
    moved = dataclasses.replace(
        desc,
        headless=dataclasses.replace(
            desc.headless, standalone_flag="--private", standalone_since="8.1"
        ),
    )
    new = OC.argv_for(OC.Binary(quiet, "/x/a", "8.1.0", True), descriptor=moved)
    old = OC.argv_for(OC.Binary(quiet, "/x/a", "8.0.9", True), descriptor=moved)
    assert "--private" in new and "--private" not in old


def test_a_run_of_a_version_with_the_service_starts_none(tmp_path):
    harness = _declaring()
    home = tmp_path / "home"
    home.mkdir()
    b = _binary(harness, _stub(tmp_path, harness, "2.4.1"))
    done = _run(OC.argv_for(b), home)
    assert done.returncode == 0, done.stderr
    assert not (home / _head(harness).lane_end_when).exists(), "the run left a service"


def test_a_run_of_a_version_without_the_flag_still_starts(tmp_path):
    harness = _declaring()
    home = tmp_path / "home"
    home.mkdir()
    b = _binary(harness, _stub(tmp_path, harness, "1.19.0"))
    done = _run(OC.argv_for(b), home)
    assert done.returncode == 0, done.stderr  # the stub refuses the flag on 1.x, as opencode does


# ---- the end of the lane --------------------------------------------------------------------


@pytest.fixture
def service(tmp_path):
    """A live process that is the lane's own (its cwd is the lane home), standing for the
    registered service; it is ended with the test."""
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], cwd=home)
    yield home, proc.pid
    proc.kill()
    proc.wait()


def _registered(home: Path, harness: str, pid: int) -> Path:
    head = _head(harness)
    reg = home / head.lane_end_when
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({head.lane_end_pid_key: pid, "url": "http://127.0.0.1:1"}))
    return reg


def test_cleanup_runs_the_end_command_under_the_lane_home(tmp_path, monkeypatch, service):
    harness = _declaring()
    home, pid = service
    reg = _registered(home, harness, pid)
    exe = _stub(tmp_path, harness, "2.4.1")
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "the-persons-own-state"))
    out = OC.cleanup(home)
    assert not reg.exists(), out
    # the person's own state directory is not handed over: their service is never the one stopped
    assert (home / "stop-calls").read_text().splitlines() == ["-"]
    assert " ".join(_head(harness).lane_end_argv[1:]) in out
    assert PR.not_ended(out) == ()


def test_cleanup_runs_nothing_when_the_lane_registered_no_service(tmp_path, monkeypatch):
    harness = _declaring()
    home = tmp_path / "home"
    home.mkdir()
    exe = _stub(tmp_path, harness, "2.4.1")
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    assert OC.end_lane(home) == ""
    assert not (home / "stop-calls").exists()


def test_a_registration_naming_a_process_that_is_not_the_lanes_is_never_stopped(
    tmp_path, monkeypatch
):
    """The agent's stop signals the pid its registration names; a stale file can name a process
    that took the number since. This test's own process stands for it: not the lane's."""
    harness = _declaring()
    home = tmp_path / "home"
    reg = _registered(home, harness, os.getpid())
    exe = _stub(tmp_path, harness, "2.4.1")
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    out = OC.end_lane(home)
    assert reg.exists() and not (home / "stop-calls").exists()
    assert PR.not_ended(out) and str(os.getpid()) in out


@pytest.mark.parametrize("content", ["{}", "not json", '{"pid": "x"}', '{"pid": -4}'])
def test_a_registration_that_names_no_process_runs_nothing_and_says_so(
    tmp_path, monkeypatch, content
):
    harness = _declaring()
    home = tmp_path / "home"
    reg = home / _head(harness).lane_end_when
    reg.parent.mkdir(parents=True)
    reg.write_text(content)
    exe = _stub(tmp_path, harness, "2.4.1")
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    out = OC.end_lane(home)
    assert not (home / "stop-calls").exists() and PR.not_ended(out)


def test_a_registration_whose_process_is_gone_has_nothing_to_end(tmp_path, monkeypatch):
    harness = _declaring()
    home = tmp_path / "home"
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    _registered(home, harness, gone.pid)
    exe = _stub(tmp_path, harness, "2.4.1")
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    out = OC.end_lane(home)
    assert not (home / "stop-calls").exists()
    assert PR.not_ended(out) == () and "gone" in out


def test_cleanup_does_not_run_the_end_command_on_a_version_without_it(
    tmp_path, monkeypatch, service
):
    harness = _declaring()
    home, pid = service
    reg = _registered(home, harness, pid)
    exe = _stub(tmp_path, harness, "1.19.0")
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    out = OC.end_lane(home)
    assert reg.exists() and not (home / "stop-calls").exists()
    assert "not run" in out and "1.19.0" in out and PR.not_ended(out)


def test_an_end_command_that_could_not_run_is_said_not_hidden(service):
    harness = _declaring()
    home, pid = service
    _registered(home, harness, pid)
    gone = OC.unavailable(f"none of ['{harness}'] is installed")
    out = OC.end_lane(home, find=lambda names: gone)
    assert "not run" in out and harness in out and PR.not_ended(out)


def test_a_failing_end_command_is_reported_with_its_exit_code(tmp_path, monkeypatch, service):
    harness = _declaring()
    home, pid = service
    _registered(home, harness, pid)
    exe = tmp_path / "bin-bad" / harness
    exe.parent.mkdir()
    exe.write_text(
        "#!/bin/sh\n[ \"$1\" = --version ] && { echo 'x v2.4.1'; exit 0; }\necho boom >&2; exit 7\n"
    )
    exe.chmod(0o755)
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    out = OC.end_lane(home)
    assert "exit 7" in out and "boom" in out and PR.not_ended(out)


def test_a_process_replaced_while_the_binary_was_resolved_is_not_stopped(
    tmp_path, monkeypatch, service
):
    """Resolving the binary can take a version probe. Whose process the registration names is
    read after it, right before the command: a registration that changed meanwhile is seen."""
    harness = _declaring()
    home, pid = service
    reg = _registered(home, harness, pid)
    b = _binary(harness, _stub(tmp_path, harness, "2.4.1"))

    def slow_find(names):
        _registered(home, harness, os.getpid())  # the number now names a process not the lane's
        return b

    out = OC.end_lane(home, find=slow_find)
    assert reg.exists() and not (home / "stop-calls").exists()
    assert PR.not_ended(out) and str(os.getpid()) in out


def test_the_generic_cleanup_says_which_login_copies_it_could_not_remove(tmp_path, monkeypatch):
    from ddflow.api import spawn_supervise as S

    home = tmp_path / "home"
    (home / PR.PRIVATE_DIR).mkdir(parents=True)

    def refuse(*a, **k):
        raise PR.AuthError("the manifest names a file outside the lane home")

    monkeypatch.setattr(PR.AU, "remove", refuse)
    report = PR.cleanup(home)
    (kept,) = PR.not_ended(report)
    assert "login copies not removed" in kept and "outside the lane home" in kept
    assert (home / PR.PRIVATE_DIR).is_dir()  # the record of the copies stays

    class Generic:
        cleanup = staticmethod(PR.cleanup)

    assert "login copies not removed" in S.cleanup_report(Generic, home)
    monkeypatch.undo()
    assert PR.not_ended(PR.cleanup(home)) == ()  # a cleanup that removed everything is quiet


# ---- the supervisor says what cleanup could not end ------------------------------------------


def test_the_supervisor_reports_what_cleanup_left_and_a_cleanup_it_could_not_run(tmp_path):
    from ddflow.api import spawn_supervise as S

    class Ext:
        def __init__(self, report):
            self.report = report

        def cleanup(self, home):
            return self.report

    # the diagnostic holds the separator of the prose: it is kept whole, not split on it
    left = f"{OC.NOT_ENDED}`x service stop` failed (exit 7): dial failed; retry unavailable"
    report = OC.CleanupReport((left, "removed 3 hook file(s)"), (left,))
    assert S.cleanup_report(Ext(report), tmp_path) == left
    assert S.cleanup_report(Ext(OC.CleanupReport(("removed 3 hook file(s)",))), tmp_path) == ""
    assert S.cleanup_report(Ext("a plain line from another extension"), tmp_path) == ""
    assert S.cleanup_report(Ext(""), tmp_path) == ""
    missing = S.cleanup_report(OC.unavailable("no descriptor for harness 'x'"), tmp_path)
    assert "cleanup not run" in missing and "no descriptor" in missing


def test_a_failure_line_holding_the_separator_is_kept_whole(tmp_path, monkeypatch, service):
    harness = _declaring()
    home, pid = service
    _registered(home, harness, pid)
    exe = tmp_path / "bin-bad" / harness
    exe.parent.mkdir()
    exe.write_text(
        "#!/bin/sh\n[ \"$1\" = --version ] && { echo 'x v2.4.1'; exit 0; }\n"
        "echo 'dial failed; retry unavailable' >&2; exit 7\n"
    )
    exe.chmod(0o755)
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    (left,) = PR.not_ended(OC.cleanup(home))
    assert left.endswith("dial failed; retry unavailable") and left.startswith(OC.NOT_ENDED)


# ---- a host without a procfs (macOS) ----------------------------------------------------------

needs_lsof = pytest.mark.skipif(shutil.which("lsof") is None, reason="lsof is not installed")


@needs_lsof
def test_without_a_procfs_the_working_directory_still_says_whose_a_process_is(tmp_path, service):
    home, pid = service
    assert OC.P.home_and_cwd(pid, 30, procfs=tmp_path / "no-procfs") == ("", str(home.resolve()))
    mine = OC.P.home_and_cwd(os.getpid(), 30, procfs=tmp_path / "no-procfs")
    assert mine == ("", os.getcwd())
    assert OC.P.home_and_cwd(0, 30, procfs=tmp_path / "no-procfs") == ("", "")


@needs_lsof
def test_without_a_procfs_the_lanes_service_is_ended_and_a_foreign_process_is_not(
    tmp_path, monkeypatch, service
):
    harness = _declaring()
    home, pid = service
    real = OC.P.home_and_cwd
    monkeypatch.setattr(
        OC.P, "home_and_cwd", lambda p, t: real(p, t, procfs=tmp_path / "no-procfs")
    )
    exe = _stub(tmp_path, harness, "2.4.1")
    monkeypatch.setenv(OC.ENV_PATTERN.format(harness.upper()), str(exe))
    reg = _registered(home, harness, pid)
    assert PR.not_ended(OC.end_lane(home)) == () and not reg.exists()
    reg = _registered(home, harness, os.getpid())
    assert PR.not_ended(OC.end_lane(home)) and reg.exists()
    assert (home / "stop-calls").read_text().splitlines() == ["-"]  # one stop, the lane's
