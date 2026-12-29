"""Nothing starts the scheduled whole-suite run without being asked or without saying so: the listing
and the reads never do (B-ci-deferred-list-starts-whole-suite, B-read-starts-whole-suite-via-tick), a merge
or a completion does only in the checkout whose merges await it and says it, and one run at a time
holds by hand too."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from _cli_helpers import run_cli_here
from _templates import installed_project
from conftest import run_cli
from test_main_deferred_full_ci import _suite_repo

from ddflow.adapters import proc
from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.adapters.env import DEFAULT as ENV
from ddflow.adapters.fs import DEFAULT as FS
from ddflow.api import cirun
from ddflow.api import schedule_tick as TICK
from ddflow.config import Config
from ddflow.services import deferred as D
from ddflow.services.ci import deferred_run as DR


@pytest.fixture
def due(repo, monkeypatch):
    """A project one of whose merges awaits a run that is due; what was launched."""
    installed_project(repo)
    sha = _suite_repo(repo, "echo 'ok 1 - a'\necho '1..1'\n")
    launched: list[str] = []
    monkeypatch.setattr(DR, "suite_idle", lambda cfg: True)
    monkeypatch.setattr(
        DR.jobs, "launch", lambda c, cwd, log: launched.append(c) or proc.current_pid()
    )
    left = DR.request_after_merge(repo, Config.load(repo), "T1", sha, 1.0, awaiting=True)
    assert left, "the merge left no request"
    return launched


def _suite_never_runs(monkeypatch):
    monkeypatch.setattr(cirun.SuiteRun, "execute", lambda *a: pytest.fail("the suite was started"))


def test_the_listing_of_a_due_run_starts_nothing(repo, due, monkeypatch):
    _suite_never_runs(monkeypatch)
    out = cirun.deferred(repo)
    assert out.ok and out.data["ran"] is False and out.data["pending"] == ["T1"], out
    assert out.data["why"].startswith("due"), out.data
    code, said, _err = run_cli(repo, "ci", "deferred")
    assert code == 0 and "ddflow ci deferred --run" in said, said
    assert due == [] and DR.store_for(repo).last_start() == 0.0


def test_a_listing_that_cannot_say_whether_a_run_is_due_could_not_run(repo, due, monkeypatch):
    monkeypatch.setattr(DR, "suite_idle", lambda cfg: (_ for _ in ()).throw(OSError("gone")))
    out = cirun.deferred(repo)
    assert out.exit == 2 and "cannot be read now (gone)" in out.reason, out
    assert due == [] and not (repo / ".ddflow" / "local" / DR.RUN_MARKER).exists()


@pytest.mark.parametrize("via", ["brief", "session_start"])
def test_a_read_starts_no_due_run_however_overdue(repo, due, capsys, via):
    """The request is from 1970: past every wait."""
    TICK.lazy(repo, via=via)
    assert due == []
    assert "whole-suite" not in capsys.readouterr().err


@pytest.mark.parametrize("argv", [("brief",), ("session", "start")])
def test_the_read_commands_start_none(repo, due, monkeypatch, argv):
    code, _out, err = run_cli_here(repo, *argv)  # in this process: `due` sees what it launches
    assert code == 0 and due == [] and "whole-suite" not in err, err
    monkeypatch.setattr(TICK, "STARTERS", ("brief", "session_start"))
    run_cli_here(repo, *argv)
    assert len(due) == 1, "this test would not see a start"


def test_a_command_that_starts_the_run_says_so(repo, due, capsys):
    TICK.lazy(repo, via="complete")
    assert len(due) == 1
    said = capsys.readouterr().err
    assert "whole-suite run" in said and str(proc.current_pid()) in said, said
    assert DR.RUN_LOG in said and "DDFLOW_SCHEDULER_TICK=off" in said


def test_the_switch_it_names_keeps_one_command_from_starting_anything(repo, due, monkeypatch):
    monkeypatch.setenv("DDFLOW_SCHEDULER_TICK", "off")
    TICK.lazy(repo, via="complete")
    assert due == []


def test_a_copy_of_the_checkout_starts_nothing(repo, due, tmp_path, capsys):
    copy = tmp_path / "scratch copy"
    FS.copy_tree(repo, copy)
    TICK.lazy(copy, via="complete")
    assert due == [] and "whole-suite" not in capsys.readouterr().err
    TICK.lazy(repo, via="complete")
    assert len(due) == 1, "the checkout itself still does"


def test_a_clone_that_rebuilt_the_request_starts_nothing(repo, due):
    """Its store is made from the gates in the log: no merge of its own awaits the run."""
    (repo / ".ddflow" / "local" / DR.HOME).unlink()
    TICK.lazy(repo, via="complete")
    assert due == []


def test_a_merge_whose_home_cannot_be_noted_leaves_no_request_and_says_so(repo, due):
    """Its message is that the request was not recorded: so it is not."""
    home = repo / ".ddflow" / "local" / DR.HOME
    home.unlink()
    home.mkdir()
    said: list[str] = []
    DR.tick_after_merge(repo, Config.load(repo), "T2", "b" * 40, 2.0, said.append)
    assert "NOT recorded" in said[0] and due == [], said
    assert [r.item for r in DR.store_for(repo).requests()] == ["T1"]


def test_a_checkout_whose_name_begins_with_a_space_knows_itself(tmp_path):
    repo = tmp_path / " work"
    (repo / ".ddflow" / "local").mkdir(parents=True)
    DR.mark_home(repo)
    assert DR.own_checkout(repo)


def test_the_explicit_tick_starts_it_wherever_it_is_called(repo, due):
    """An external cron on a machine that only tests asked for it."""
    (repo / ".ddflow" / "local" / DR.HOME).unlink()
    out = TICK.schedule_tick(repo)
    assert out.ok and len(due) == 1, out


def _asked_elsewhere(repo) -> str:
    """What another process, which knows only the files, is told of a run going on."""
    say = (
        "import sys; from pathlib import Path\n"
        "from ddflow.adapters.clock import DEFAULT as CLOCK\n"
        "from ddflow.config import Config; from ddflow.services.ci import deferred_run as DR\n"
        "repo = Path(sys.argv[1]); cfg = Config.load(repo); cfg.ci.suite_queue_grace_s = 0\n"
        "with DR.claimed(repo, cfg, now=CLOCK.wall()) as other: print(other)\n"
    )
    env = {**ENV.snapshot(), "PYTHONPATH": str(Path(DR.__file__).resolve().parents[3])}
    got = proc.capture([sys.executable, "-c", say, str(repo)], timeout=120, cwd=repo, env=env)
    assert got.unwrap().returncode == 0, got.stderr
    return got.stdout.strip()


def test_another_process_is_told_of_a_run_by_hand_while_it_runs(repo, due):
    with DR.claimed(repo, Config.load(repo), now=CLOCK.wall()) as other:
        assert other == "" and f"running (pid {proc.current_pid()}" in _asked_elsewhere(repo)
    assert _asked_elsewhere(repo) == ""


def _claim(repo, pid: int, at: float, **more) -> None:
    marker = repo / ".ddflow" / "local" / DR.RUN_MARKER
    marker.write_text(
        json.dumps({"pid": pid, "at": at, "start": proc.proc_start(pid), **more}), encoding="utf-8"
    )


def test_a_run_by_hand_waits_for_none_and_doubles_none(repo, due, monkeypatch):
    _suite_never_runs(monkeypatch)
    _claim(repo, proc.parent_pid(), CLOCK.wall())
    out = cirun.deferred(repo, run=True)
    assert out.exit == 2 and "running" in out.reason and str(proc.parent_pid()) in out.reason, out


def test_a_run_by_hand_holds_the_claim_while_it_runs_and_gives_it_back(repo, due, monkeypatch):
    marker = repo / ".ddflow" / "local" / DR.RUN_MARKER
    seen = []

    def execute(self, gate, tree):
        seen.append(json.loads(marker.read_text(encoding="utf-8"))["pid"])
        TICK.lazy(repo, via="complete")
        return "passed", {}, "ok 1 - a\n1..1\n"

    monkeypatch.setattr(cirun.SuiteRun, "execute", execute)
    cirun.deferred(repo, run=True)
    assert seen == [proc.current_pid()] and due == [], "a tick started a second run beside it"
    assert not marker.exists()


def test_the_detached_run_knows_the_claim_that_was_made_for_it(repo, due, monkeypatch):
    """The claim names the shell that started it, not itself."""
    TICK.lazy(repo, via="complete")
    held = json.loads((repo / ".ddflow" / "local" / DR.RUN_MARKER).read_text(encoding="utf-8"))
    assert f"{DR.CLAIM_ENV}={held['token']} " in due[0], due
    ran = []

    def execute(*_a):
        ran.append(cirun.deferred(repo, run=True, agent=DR.RUN_AGENT))  # what the suite may call
        return "passed", {}, "ok 1 - a\n1..1\n"

    monkeypatch.setattr(cirun.SuiteRun, "execute", execute)
    monkeypatch.setenv(DR.CLAIM_ENV, held["token"])
    cirun.deferred(repo, run=True, agent=DR.RUN_AGENT)
    assert [o.exit for o in ran] == [2] and "running" in ran[0].reason, "the word is good once"
    assert (repo / ".ddflow" / "local" / DR.RUN_MARKER).exists()


def test_the_detached_run_waits_for_its_launcher_whatever_the_queue_setting(repo, due, monkeypatch):
    """The launcher holds the lock until the claim names the run; a run that gave up there would leave
    its caller told of a start that never was."""
    TICK.lazy(repo, via="complete")
    marker = repo / ".ddflow" / "local" / DR.RUN_MARKER
    monkeypatch.setenv(DR.CLAIM_ENV, json.loads(marker.read_text(encoding="utf-8"))["token"])
    cfg = Config.load(repo)
    cfg.ci.suite_queue_grace_s = 0
    waits: list[float] = []
    real = DR.file_lock

    def lock(at, wait):
        waits.extend([wait] if Path(at).name != DR.RUN_HELD else [])
        return real(at, wait)

    monkeypatch.setattr(DR, "file_lock", lock)
    with DR.claimed(repo, cfg, now=CLOCK.wall()) as other:
        assert other == "" and waits == [Config().ci.suite_queue_grace_s] != [0]
    monkeypatch.delenv(DR.CLAIM_ENV)
    with DR.claimed(repo, cfg, now=CLOCK.wall()):
        assert waits[1] == 0, "a run by hand keeps the project's setting"


@pytest.mark.parametrize("token", ["", "of an earlier run"])
def test_the_name_of_the_detached_run_opens_nothing(repo, due, monkeypatch, token):
    _suite_never_runs(monkeypatch)
    _claim(repo, proc.parent_pid(), CLOCK.wall(), token="another")
    monkeypatch.setenv(DR.CLAIM_ENV, token)
    out = cirun.deferred(repo, run=True, agent=DR.RUN_AGENT)
    assert out.exit == 2 and "running" in out.reason, out


@pytest.mark.parametrize(
    "err", [DR.LockTimeout("deferred.run.lock", 30.0), PermissionError("no")], ids=["busy", "io"]
)
def test_a_claim_that_cannot_be_taken_starts_nothing_and_says_so(repo, due, monkeypatch, err):
    _suite_never_runs(monkeypatch)
    monkeypatch.setattr(DR, "_take", lambda *a: (_ for _ in ()).throw(err))
    out = cirun.deferred(repo, run=True)
    assert out.exit == 2 and "could not be taken" in out.reason, out
    assert out.data["pending"] == ["T1"], "it still awaits a run"


def test_a_claim_that_cannot_be_given_back_hides_no_result(repo, due, monkeypatch):
    def execute(*_a):
        monkeypatch.setattr(DR, "file_lock", lambda *a: (_ for _ in ()).throw(OSError("gone")))
        return "passed", {}, "ok 1 - a\n1..1\n"

    monkeypatch.setattr(cirun.SuiteRun, "execute", execute)
    out = cirun.deferred(repo, run=True)
    assert out.data["ran"] and out.data["state"] == "passed", out
    monkeypatch.undo()
    assert (repo / ".ddflow" / "local" / DR.RUN_MARKER).exists(), "the claim is still there"
    assert _asked_elsewhere(repo) == "", "and holds up no later run, whoever asks"


def test_a_claim_that_cannot_be_read_when_the_run_ends_holds_up_no_later_one(
    repo, due, monkeypatch
):
    """The marker stays, and is readable again afterwards."""
    cfg = Config.load(repo)
    with DR.claimed(repo, cfg, now=CLOCK.wall()) as other:
        assert other == ""
        monkeypatch.setattr(DR, "read_claim", lambda _marker: None)
    monkeypatch.undo()
    assert (repo / ".ddflow" / "local" / DR.RUN_MARKER).exists()
    assert _asked_elsewhere(repo) == ""


def test_the_request_store_is_what_it_was(repo, due):
    assert [r.item for r in DR.store_for(repo).requests()] == ["T1"]
    assert isinstance(DR.store_for(repo), D.Store)
