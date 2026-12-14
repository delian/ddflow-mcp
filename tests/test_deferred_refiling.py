"""A test file that is still red is one bug, however many deferred runs see it (B20cd96b7d1).

Each scheduled run used to file every failing test file as a new bug with its own fix task, even
while an open bug named the same file: two lanes then fixed one failure. A shell suite is driven
here (nothing is Python); its TAP ids are their own "files".
"""

from __future__ import annotations

import subprocess

from ddflow.api import cirun
from ddflow.api._base import _load
from ddflow.api.knowledge import bug_found
from ddflow.services import deferred as D


def _git(repo, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _suite(repo, body: str) -> None:
    """Commit ``body`` as the suite and leave a merge awaiting a run of it."""
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[gate.unit_tests]\ncommand = "sh suite.sh"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = \'suite\\.sh\'\nresult_format = "tap"\n'
        'narrow_command = "{command} {ids}"\nunlimited_failures = "--all"\n\n'
        "[ci]\nfull_suite_interval_s = 60\n",
        "utf-8",
    )
    (repo / "suite.sh").write_text(body, "utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "suite", "--allow-empty")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(
        D.Request("T1", _git(repo, "rev-parse", "HEAD"), 1.0)
    )


def _red(*names: str, note: str = "") -> str:
    lines = "".join(f"echo 'not ok {n} - {name}'\n" for n, name in enumerate(names, 1))
    return f"{lines}echo '# {note}'\nexit 1\n"


def _bugs(repo):
    return sorted(_load(repo, "")[2].bugs.values(), key=lambda b: b.found_at)


def _fix_tasks(repo):
    return [i for i in _load(repo, "")[2].items if i.startswith("fix-")]


def test_a_second_run_of_a_still_red_file_adds_to_the_open_bug(repo):
    _suite(repo, _red("broken", note="first-run-marker"))
    cirun.deferred(repo, run=True)
    (first,) = _bugs(repo)

    _suite(repo, _red("broken", note="second-run-marker"))
    out = cirun.deferred(repo, run=True)

    (bug,) = _bugs(repo)
    assert bug.id == first.id and _fix_tasks(repo) == [first.fix_task]
    assert bug.sightings == 2 and "second-run-marker" in bug.found_evidence
    assert bug.severity == first.severity and bug.title == first.title
    assert out.data["bugs"] == [] and out.data["sighted"] == [first.id]


def test_only_the_newly_red_file_is_filed(repo):
    _suite(repo, _red("broken"))
    cirun.deferred(repo, run=True)
    _suite(repo, _red("broken", "other"))
    out = cirun.deferred(repo, run=True)

    old, new = _bugs(repo)
    assert "other" in new.title and "broken" not in new.summary
    assert out.data["sighted"] == [old.id] and len(out.data["bugs"]) == 1


def test_a_file_red_again_after_its_bug_closed_is_a_new_bug(repo):
    _suite(repo, _red("broken"))
    cirun.deferred(repo, run=True)
    (old,) = _bugs(repo)
    _load(repo, "")[0].append("bug.invalid", old.id, {"reason": "closed for the test"})

    _suite(repo, _red("broken"))
    cirun.deferred(repo, run=True)
    assert len(_bugs(repo)) == 2


def test_a_bug_somebody_else_filed_with_the_failing_id_is_the_one(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    got = bug_found(repo, summary="red on the base", test_ids=["broken"], no_task=True)
    _suite(repo, _red("broken"))
    cirun.deferred(repo, run=True)
    (bug,) = _bugs(repo)
    assert bug.id == got.data["id"] and bug.sightings == 2


def test_the_failures_a_capped_run_only_names_do_not_own_their_files():
    """The first bug of a capped run also names the files left out: they are not "its" files."""
    from ddflow.adapters.fakes.test_runner import FakeTestRunner

    runner = FakeTestRunner()
    (plan,) = D.bug_plans(["a::1", "b::2"], runner, suspects=["x"], cap=1)

    class Bug:
        id, title, test_ids, found_at, open = "B1", plan.title, list(plan.ids), "1", True

    assert D.open_bug_of(runner.file_of("a::1"), [Bug()], runner.file_of) is not None
    assert D.open_bug_of(runner.file_of("b::2"), [Bug()], runner.file_of) is None


def test_the_cap_counts_new_bugs_not_files_that_already_have_one(repo):
    _suite(repo, _red("one"))
    cirun.deferred(repo, run=True)
    (repo / ".ddflow" / "local" / "extra").mkdir(parents=True, exist_ok=True)
    _suite(repo, _red("one", "two"))
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text("utf-8") + "full_suite_bug_max = 1\n", "utf-8")
    _git(repo, "commit", "-qam", "cap")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(
        D.Request("T2", _git(repo, "rev-parse", "HEAD"), 2.0)
    )
    cirun.deferred(repo, run=True)
    titles = [b.title.split(" fails")[0] for b in _bugs(repo)]
    assert titles == ["deferred full run: one", "deferred full run: two"]
