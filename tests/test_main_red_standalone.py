"""`[merge].when_main_red = promiscuous`: a standalone run of the change's own tests.

D-promiscuous-standalone-proof-2026-12-01. While the working branch is red a merge lands only
when the tests the change adds or modifies, and the tests covering the files it changes, pass
on the exact content that would land (the fixed source SHA merged with the target) in a clean
detached worktree. Anything that could not be run, or could not be determined, holds.

Real git, real pytest, temporary repositories; no network.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import pass_pipeline, run_cli
from fakeforge import STATE_ENV, Forge, install
from helpers import git as _git
from helpers import state as _state

from ddflow import api
from ddflow.config import Config
from ddflow.services import baseline_store as BS
from ddflow.services import mainwatch as MW
from ddflow.services import red_proof as RP

PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"
#: The failing id the red record names. It is a record only: the file itself passes unless a
#: test case says otherwise, so a hold can only come from what the standalone run saw.
RED_ID = "tests/test_red.py::test_red"

FILES = {
    "pytest.ini": "[pytest]\n",
    "pkg/__init__.py": "",
    "pkg/calc.py": "def double(x):\n    return 2 * x\n",
    "pkg/shared.py": "VALUE = 1\n",
    "pkg/lonely.py": "VALUE = 1\n",
    "tests/test_calc.py": (
        "from pkg.calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n"
    ),
    "tests/test_red.py": ("from pkg import shared\n\n\ndef test_red():\n    assert shared.VALUE\n"),
}


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _commit_files(root: Path, files: dict[str, str], message: str) -> str:
    _write(root, files)
    _git(root, "add", *files)
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _record(repo: Path, sha: str, failing: dict[str, str]) -> None:
    command = MW.suite_command(repo, Config.load(repo))
    BS.baseline_for(repo, sha, command, lambda: BS.Measured(dict(failing)), keep_days=14)


def _red_text(repo: Path, command: str) -> str:
    """The failure text of the red id as a real run gives it ("" when it passes), which is what
    the target's suite record is made from."""
    from ddflow.services.gates import runner as G
    from ddflow.services.gates.defs import GateDef

    ran = G.run_command_gate(
        GateDef(id="measure", command=f"{command} tests/test_red.py"), repo, cfg=Config.load(repo)
    )
    return str((ran[1].get("failed_reasons") or {}).get(RED_ID, ""))


def _project(repo: Path, files: dict[str, str] | None = None, command: str = PYTEST) -> None:
    """A project whose working branch is RED (one new failing id at its head)."""
    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", command)
    # these cases are about the synchronous whole suite; the deferred one is its own test below
    run_cli(repo, "config", "ci.full_suite_interval_s", "0")
    first = _commit_files(repo, {**FILES, **(files or {})}, "sources")
    _record(repo, first, {})
    second = _commit_files(repo, {"base.md": "base\n"}, "base")
    _record(repo, second, {RED_ID: _red_text(repo, command)})
    assert MW.current(repo, Config.load(repo), _state(repo)).red


def _claim(repo: Path, item: str, *globs: str) -> Path:
    run_cli(repo, "task", "add", item, "--title", "t", "--globs", ",".join(globs))
    code, out, err = run_cli(repo, "claim", item)
    assert code == 0, out + err
    return repo / ".ddflow" / "worktrees" / item


def _change(repo: Path, item: str, files: dict[str, str]) -> Path:
    tree = _claim(repo, item, *files)
    _commit_files(tree, files, f"{item}: change")
    return tree


def _merge(repo: Path, item: str, files: dict[str, str]) -> tuple[int, str]:
    _change(repo, item, files)
    code, out, err = run_cli(repo, "merge", item)
    return code, out + err


def _held(repo: Path, code: int, said: str, *needles: str) -> None:
    assert code == 3, said
    low = said.lower()
    assert "when_main_red = promiscuous" in low, said
    for needle in needles:
        assert needle.lower() in low, said


CALC_OK = {"pkg/calc.py": "def double(x):\n    return x + x\n"}


def test_promiscuous_is_the_default() -> None:
    assert Config().merge.when_main_red == "promiscuous"


def test_a_change_whose_tests_pass_standalone_lands_and_records_the_run(repo: Path) -> None:
    _project(repo)
    tree = _change(repo, "T1", CALC_OK)
    source = _git(tree, "rev-parse", "HEAD")
    holder = _state(repo).items["T1"].lease.holder
    said: list[str] = []
    result = api.merge_item(repo, "T1", agent=holder, on_progress=said.append)
    assert result.exit == 0, getattr(result, "reason", "")
    proof = result.data["red_proof"]
    assert proof["result"] == "passed" and proof["source_sha"] == source
    assert proof["tests"] == ["tests/test_calc.py"]
    assert proof["target_sha"] and proof["tree"] and proof["command"]
    lines = "\n".join(said)
    assert source[:12] in lines and "tests/test_calc.py" in lines and "passed" in lines
    assert (repo / "pkg/calc.py").read_text() == CALC_OK["pkg/calc.py"]


def test_a_failing_test_of_the_change_holds(repo: Path) -> None:
    _project(repo)
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    _held(repo, code, said, "failed", "tests/test_calc.py::test_double")
    assert "already red" not in said
    assert (repo / "pkg/calc.py").read_text() == FILES["pkg/calc.py"]


def test_a_failing_test_the_change_adds_holds(repo: Path) -> None:
    _project(repo)
    files = {**CALC_OK, "tests/test_new.py": "def test_new():\n    assert False\n"}
    code, said = _merge(repo, "T1", files)
    _held(repo, code, said, "tests/test_new.py::test_new")


def test_a_covering_test_already_red_on_the_branch_holds_and_says_so(repo: Path) -> None:
    _project(
        repo,
        {"tests/test_red.py": "from pkg import shared\n\n\ndef test_red():\n    assert 0\n"},
    )
    code, said = _merge(repo, "T1", {"pkg/shared.py": "VALUE = 2\n"})
    _held(repo, code, said, "already red", RED_ID)


def test_overlap_with_a_red_tests_files_alone_does_not_hold(repo: Path) -> None:
    _project(repo)
    code, said = _merge(repo, "T1", {"pkg/shared.py": "VALUE = 2\n"})
    assert code == 0, said
    assert "tests/test_red.py" in said and "passed" in said


def test_a_code_file_no_test_covers_holds(repo: Path) -> None:
    _project(repo)
    code, said = _merge(repo, "T1", {**CALC_OK, "pkg/lonely.py": "VALUE = 2\n"})
    _held(repo, code, said, "no test", "pkg/lonely.py")


def test_a_docs_only_change_with_no_covering_test_lands_as_documents_only(repo: Path) -> None:
    """Operator 2026-12-01: merge it, recorded as documents only, nothing to run."""
    _project(repo)
    _change(repo, "T1", {"notes.md": "words\n", "docs/picture.png": "not really\n"})
    holder = _state(repo).items["T1"].lease.holder
    said: list[str] = []
    result = api.merge_item(repo, "T1", agent=holder, on_progress=said.append)
    assert result.exit == 0, getattr(result, "reason", "")
    proof = result.data["red_proof"]
    assert proof["result"] == "documents-only" and proof["tests"] == []
    assert "documents only, nothing to run" in "\n".join(said)


def test_a_document_a_failing_test_reads_is_not_documents_only(repo: Path) -> None:
    _project(
        repo,
        {
            "notes.md": "words\n",
            "tests/test_notes.py": (
                "from pathlib import Path\n\n\ndef test_notes():\n"
                "    assert Path('notes.md').read_text() == 'words\\n'\n"
            ),
        },
    )
    code, said = _merge(repo, "T1", {"notes.md": "other words\n"})
    _held(repo, code, said, "tests/test_notes.py::test_notes")


def test_a_program_file_under_docs_is_not_a_document(repo: Path) -> None:
    _project(repo)
    code, said = _merge(repo, "T1", {"docs/conf.py": "X = 1\n"})
    _held(repo, code, said, "no test", "docs/conf.py")


def test_documents_beside_covered_code_need_no_test_of_their_own(repo: Path) -> None:
    _project(repo)
    code, said = _merge(repo, "T1", {**CALC_OK, "notes.md": "words\n"})
    assert code == 0, said


# ---- covering tests that cannot be narrowed: the whole suite (operator 2026-12-01) -----------

#: test_red really fails here, and covers only `pkg/shared.py`.
REALLY_RED = {"tests/test_red.py": "from pkg import shared\n\n\ndef test_red():\n    assert 0\n"}
HUB_USER = {"pkg/uses_a.py": "from pkg import calc\n"}


def _hub_project(repo: Path, extra: dict[str, str] | None = None, command: str = PYTEST) -> None:
    """`pkg/calc.py` is a hub: the selector cannot name its covering tests."""
    _project(repo, {**HUB_USER, **REALLY_RED, **(extra or {})}, command=command)
    run_cli(repo, "config", "gates.unit_tests_hub_importers", "1")


def test_a_hub_change_runs_the_whole_suite_and_tolerates_a_known_red(repo: Path) -> None:
    _hub_project(repo)
    _change(repo, "T1", CALC_OK)
    holder = _state(repo).items["T1"].lease.holder
    said: list[str] = []
    result = api.merge_item(repo, "T1", agent=holder, on_progress=said.append)
    assert result.exit == 0, getattr(result, "reason", "")
    proof = result.data["red_proof"]
    assert proof["result"] == "passed" and "hub" in proof["whole_suite"]
    assert proof["tolerated"] == [RED_ID]
    text = "\n".join(said)
    assert "whole suite" in text and RED_ID in text


def test_a_new_failure_in_the_whole_suite_holds(repo: Path) -> None:
    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"})
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "whole suite", "tests/test_far.py::test_far")


def test_a_failing_test_of_the_change_holds_before_the_whole_suite(repo: Path) -> None:
    _hub_project(repo)
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    _held(repo, code, said, "tests/test_calc.py::test_double")


def test_a_known_red_test_that_covers_the_change_is_ambiguous_and_holds(repo: Path) -> None:
    _project(repo, REALLY_RED)
    code, said = _merge(repo, "T1", {**CALC_OK, "tests/conftest.py": "X = 1\n"})
    _held(repo, code, said, "already red", RED_ID, "cannot be told")


def test_a_conftest_change_runs_the_whole_suite(repo: Path) -> None:
    _project(repo)
    code, said = _merge(repo, "T1", {**CALC_OK, "tests/conftest.py": "X = 1\n"})
    assert code == 0, said
    assert "whole suite" in said and "tests/conftest.py" in said


def test_a_suite_that_stops_at_the_first_failure_is_partial(repo: Path) -> None:
    _hub_project(repo, command=f"{PYTEST} -x")
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "partial")


def test_a_whole_suite_that_times_out_holds(repo: Path) -> None:
    slow = "import time\n\n\ndef test_far():\n    time.sleep(60)\n"
    _hub_project(repo, {"tests/test_far.py": slow})
    run_cli(repo, "config", "--set", "gate.unit_tests.timeout_s", "5")
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "unavailable")


def test_the_whole_suite_queues_for_the_suite_slot_like_unit_tests() -> None:
    from ddflow.services.gates.suite_shape import _runs_whole_suite

    gate = RP.GateDef(id=RP.GATE_ID, title="t", command="uv run pytest tests/ -n {workers}")
    assert _runs_whole_suite(gate)


@pytest.mark.parametrize(
    ("command", "needle"),
    [("no-such-test-runner-xyz run pytest -q", "unavailable"), ("", "not set")],
    ids=["missing-runner", "unset"],
)
def test_a_run_that_cannot_happen_is_unavailable(repo: Path, command: str, needle: str) -> None:
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "good", CALC_OK)
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    gates["unit_tests"] = replace(gates["unit_tests"], command=command)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)
        proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
    assert not proof.ok and proof.result == "unavailable", proof.text()
    assert needle in proof.text().lower(), proof.text()


def test_a_run_that_times_out_holds(repo: Path) -> None:
    _project(repo)
    run_cli(repo, "config", "--set", "gate.unit_tests.timeout_s", "3")
    slow = "import time\nfrom pkg.calc import double\n\n\ndef test_double():\n    time.sleep(60)\n"
    code, said = _merge(repo, "T1", {**CALC_OK, "tests/test_calc.py": slow})
    _held(repo, code, said, "unavailable")


def test_a_run_in_which_no_test_passed_holds(repo: Path) -> None:
    _project(repo)
    skipped = (
        "import pytest\nfrom pkg.calc import double\n\n"
        "pytestmark = pytest.mark.skip(reason='no')\n\n\ndef test_double():\n    assert double\n"
    )
    code, said = _merge(repo, "T1", {**CALC_OK, "tests/test_calc.py": skipped})
    _held(repo, code, said, "no test passed")


def test_the_tests_run_on_the_source_merged_with_the_target(repo: Path) -> None:
    _project(repo)
    _change(repo, "T1", CALC_OK)  # passes on its own branch
    head = _commit_files(
        repo,
        {
            "tests/test_calc.py": (
                "from pkg import calc\n\n\ndef test_double():\n"
                "    assert 'x + x' not in open(calc.__file__).read()\n"
            )
        },
        "the target moves on",
    )
    _record(repo, head, {RED_ID: "", "tests/test_other.py::test_o": "new"})
    code, out, err = run_cli(repo, "merge", "T1")
    _held(repo, code, out + err, "tests/test_calc.py::test_double")


def test_only_the_proved_source_sha_lands(repo: Path, monkeypatch) -> None:
    _project(repo)
    tree = _change(repo, "T1", CALC_OK)
    original = RP.TS.select
    advanced = []

    def advance(*args, **kwargs):
        if not advanced:
            advanced.append(True)
            _commit_files(tree, {"pkg/lonely.py": "VALUE = 3\n"}, "unproven later commit")
        return original(*args, **kwargs)

    monkeypatch.setattr(RP.TS, "select", advance)
    holder = _state(repo).items["T1"].lease.holder
    result = api.merge_item(repo, "T1", agent=holder)
    assert result.exit == 0, getattr(result, "reason", "")
    assert advanced
    assert _git(repo, "show", "main:pkg/lonely.py") == "VALUE = 1"
    assert _git(repo, "show", "main:pkg/calc.py").endswith("return x + x")


def test_a_target_that_moves_during_the_run_holds(repo: Path, monkeypatch) -> None:
    _project(repo)
    _change(repo, "T1", CALC_OK)
    original = RP.TS.select
    moved = []

    def move_target(*args, **kwargs):
        if not moved:
            moved.append(_commit_files(repo, {"pkg/lonely.py": "VALUE = 9\n"}, "someone else"))
        return original(*args, **kwargs)

    monkeypatch.setattr(RP.TS, "select", move_target)
    holder = _state(repo).items["T1"].lease.holder
    result = api.merge_item(repo, "T1", agent=holder)
    assert moved
    _held(repo, result.exit, result.reason, "moved")
    assert _git(repo, "show", "main:pkg/calc.py").endswith("return 2 * x")


def test_the_fix_task_of_the_red_runs_no_proof(repo: Path, monkeypatch) -> None:
    state = MW.MainState(MW.RED, head="a" * 40, branch="main", new=(RED_ID,), fix_tasks=("T9",))
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: state)

    def unexpected(*a, **k):
        raise AssertionError("the red's fix task is not proved")

    monkeypatch.setattr(RP, "prove", unexpected)
    got = RP.judge(repo, Config(), object(), "T9", branch="main", source_sha="b" * 40)
    assert not got.refusal and got.proof is None


def test_a_green_branch_runs_no_proof(repo: Path, monkeypatch) -> None:
    run_cli(repo, "init")

    def unexpected(*a, **k):
        raise AssertionError("green needs no proof")

    monkeypatch.setattr(RP, "prove", unexpected)
    code, said = _merge(repo, "T1", {"new.md": "x\n"})
    assert code == 0, said


# ---- a merge the forge does for ddflow ------------------------------------------------------


def _branch(repo: Path, name: str, files: dict[str, str]) -> str:
    _git(repo, "checkout", "-qb", name)
    sha = _commit_files(repo, files, name)
    _git(repo, "checkout", "-q", "main")
    return sha


def test_a_forge_merge_is_proved_for_the_head_it_would_land(repo: Path) -> None:
    _project(repo)
    cfg = Config.load(repo)
    base = _git(repo, "rev-parse", "main")
    good = _branch(repo, "good", CALC_OK)
    bad = _branch(repo, "bad", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})

    def ask(head: str, tips=(base, base)):
        seen = iter(tips)
        return RP.forge_merge_hold(
            repo,
            cfg,
            _state(repo),
            "T1",
            base="main",
            head_sha=head,
            tip=lambda: next(seen),
            queued=lambda: False,
        )

    held, proof = ask(good)
    assert not held and proof.ok and proof.source_sha == good
    held, proof = ask(bad)  # a newer head is judged by its own run
    assert "tests/test_calc.py::test_double" in held and not proof.ok
    held, _ = ask(good, tips=(base, "c" * 40))
    assert "moved" in held
    held, _ = ask(good, tips=("", ""))
    assert "cannot be read" in held
    held, _ = ask("d" * 40)
    assert "unavailable" in held


def test_a_forge_merge_is_not_gated_by_the_other_modes(repo: Path) -> None:
    _project(repo)
    for mode in ("warn", "allow"):
        cfg = Config.load(repo)
        cfg.merge.when_main_red = mode
        held, proof = RP.forge_merge_hold(
            repo,
            cfg,
            _state(repo),
            "T1",
            base="main",
            head_sha="d" * 40,
            tip=lambda: "",
            queued=lambda: False,
        )
        assert not held and proof is None


@pytest.fixture
def pr_red(repo: Path, tmp_path: Path, monkeypatch):
    """A PR-flow project on a fake forge, with a red working branch."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    _project(repo)
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('\n[flow]\nintegration = "pr"\nforge = "github"\n')
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: adopt ddflow")
    _record(repo, _git(repo, "rev-parse", "HEAD"), {RED_ID: "", "tests/x.py::t": "new"})
    _git(repo, "push", "-q", "origin", "main")
    bindir, state = install(tmp_path, remote)
    monkeypatch.setenv("PATH", f"{bindir}:{Path('/usr/bin')}:{Path('/bin')}")
    monkeypatch.setenv(STATE_ENV, str(state))
    forge = Forge(state)
    forge.set(viewer="operator")
    return repo, forge


def test_pr_sync_asks_the_forge_to_merge_only_a_head_that_passed(pr_red) -> None:
    repo, forge = pr_red
    tree = _change(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--model", "claude-opus-5")
    assert code == 0, out + err  # opening a request lands nothing
    assert "waits for a standalone run" in out + err

    def approve_and_sync() -> dict:
        forge.edit(1, checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}], author="operator")
        forge.approve(1, login="alice")
        code, out, err = run_cli(repo, "--json", "pr", "sync")
        assert code == 0, out + err
        return json.loads(out)

    body = approve_and_sync()
    assert not forge.calls("pr", "merge"), "merged a head whose test fails"
    assert "tests/test_calc.py::test_double" in body["waiting"][0]["note"]
    assert list((repo / ".ddflow" / "runs" / "T1").glob("merge_standalone-*.log"))

    _commit_files(tree, CALC_OK, "T1: fix")
    _git(tree, "push", "-q", "origin", "HEAD")
    approve_and_sync()
    assert forge.calls("pr", "merge"), "the newer head passed and is merged"


def test_auto_merge_is_not_requested_for_a_head_that_fails(pr_red) -> None:
    repo, forge = pr_red
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('pr_merge = "auto"\n')
    _change(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--model", "claude-opus-5")
    assert code == 0, out + err
    assert not forge.calls("pr", "merge")
    assert "auto-merge not requested" in out + err


def test_a_marker_excluded_covering_test_still_runs(repo: Path) -> None:
    """The project's own marker filter must not make a covering test pass by not running."""
    _project(
        repo,
        {
            "pytest.ini": "[pytest]\nmarkers =\n    slow: slow\naddopts = -m 'not slow'\n",
            "tests/test_calc.py": (
                "import pytest\nfrom pkg.calc import double\n\n\n"
                "def test_double():\n    assert double\n\n\n"
                "@pytest.mark.slow\ndef test_double_slow():\n    assert double(2) == 4\n"
            ),
        },
    )
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    _held(repo, code, said, "tests/test_calc.py::test_double_slow")


def test_an_unreadable_forge_tip_holds_even_when_the_local_base_looks_green(repo: Path) -> None:
    run_cli(repo, "init")
    held, proof = RP.forge_merge_hold(
        repo,
        Config.load(repo),
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: "",
        queued=lambda: False,
    )
    assert "cannot be read" in held and proof is None


def test_auto_merge_is_not_armed_on_a_red_base(pr_red) -> None:
    """The forge would merge later, onto a base no run has seen."""
    repo, forge = pr_red
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('pr_merge = "auto"\n')
    _change(repo, "T1", CALC_OK)
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--model", "claude-opus-5")
    assert code == 0, out + err
    assert not forge.calls("pr", "merge")
    assert "auto-merge not requested" in out + err and "later" in out + err


def test_a_forge_tip_that_does_not_resolve_here_holds(repo: Path) -> None:
    run_cli(repo, "init")  # the local base is green: it must not stand in for an unknown tip
    held, proof = RP.forge_merge_hold(
        repo,
        Config.load(repo),
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: "c" * 40,
        queued=lambda: False,
    )
    assert "cannot be read" in held and proof is None


def test_an_unreadable_forge_tip_holds_the_reds_fix_too(repo: Path, monkeypatch) -> None:
    state = MW.MainState(MW.RED, head="a" * 40, branch="main", new=(RED_ID,), fix_tasks=("T9",))
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: state)
    held, proof = RP.forge_merge_hold(
        repo,
        Config(),
        object(),
        "T9",
        base="main",
        head_sha="d" * 40,
        tip=lambda: "",
        queued=lambda: False,
    )
    assert "cannot be read" in held and proof is None


def test_documents_with_an_unreadable_graph_are_not_documents_only(repo: Path) -> None:
    """An incomplete selection is not "no covering test": the whole suite decides."""
    _project(
        repo, {"pkg/broken.py": "def (:\n", "tests/test_far.py": "def test_far():\n    assert 0\n"}
    )
    code, said = _merge(repo, "T1", {"notes.md": "words\n"})
    _held(repo, code, said, "whole suite", "tests/test_far.py::test_far")


def test_a_known_red_of_a_named_test_file_is_never_tolerated(repo: Path) -> None:
    """It passed alone and failed in the suite: whether the change causes it cannot be told."""
    flaky = (
        "import os\nfrom pkg.calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n\n\n"
        "def test_order():\n    assert 'ORDER_MARK' not in os.environ\n"
    )
    first = "import os\n\n\ndef test_a():\n    os.environ['ORDER_MARK'] = '1'\n"
    _project(
        repo,
        {**HUB_USER, "tests/test_calc.py": flaky, "tests/test_aaa.py": first},
    )
    run_cli(repo, "config", "gates.unit_tests_hub_importers", "1")
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {RED_ID: "", "tests/test_calc.py::test_order": "order"})
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "already red", "tests/test_calc.py::test_order", "cannot be told")


def test_a_suite_command_that_is_not_pytest_is_unavailable(repo: Path) -> None:
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "infra", {"pytest.ini": "[pytest]\nxfail_strict = true\n"})
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    gates["unit_tests"] = replace(gates["unit_tests"], command="echo '1 passed'")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)

        proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
    assert not proof.ok and proof.result == "unavailable", proof.text()
    assert "test runner" in proof.why


def test_only_reds_of_the_remote_tip_are_tolerated_for_a_forge_merge(
    monkeypatch, tmp_path: Path
) -> None:
    """A stale red local base decides that a run is needed, not what may fail in it."""
    tip = "c" * 40
    states = {
        tip: MW.MainState(MW.UNKNOWN, head=tip, branch=tip),
        "main": MW.MainState(
            MW.RED, head="a" * 40, branch="main", new=(RED_ID,), failing=(RED_ID,)
        ),
    }
    monkeypatch.setattr(RP.MW, "current", lambda repo, cfg, st, branch="": states[branch])
    asked: list = []

    def prove(repo, cfg, **kwargs):
        asked.append(tuple(kwargs["red_ids"]))
        return RP.Proof(kwargs["source_sha"], kwargs["target_sha"], "failed")

    monkeypatch.setattr(RP, "prove", prove)
    held, _ = RP.forge_merge_hold(
        tmp_path, Config(), object(), "T1", base="main", head_sha="d" * 40, tip=lambda: tip, queued=lambda: False,
    )  # fmt: skip
    assert held and asked == [()]


def test_an_always_run_guard_does_not_stop_a_documents_only_change(repo: Path) -> None:
    """Operator 2026-12-01: nothing to run, even where an always-run guard is declared."""
    guard = (
        "from pathlib import Path\n\nALWAYS = True\n\n\ndef test_guard():\n"
        "    assert not list(Path('do' + 'cs').glob('q*'))\n"
    )
    _project(repo, {"tests/test_guard.py": guard})
    code, said = _merge(repo, "T1", {"docs/qzx.txt": "words\n"})
    assert code == 0, said
    assert "documents only, nothing to run" in said


def test_fail_fast_from_pytest_config_does_not_cut_the_suite_short(repo: Path) -> None:
    """`-x` in pytest.ini would stop at the known red and never run the new failure."""
    _hub_project(
        repo,
        {
            "pytest.ini": "[pytest]\naddopts = -x\n",
            "tests/test_aaa.py": "def test_a():\n    pass\n",
            "tests/test_zzz.py": "def test_z():\n    assert 0\n",
        },
    )
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "tests/test_zzz.py::test_z")


def _hold_for(repo: Path, queued, **kw):
    return RP.forge_merge_hold(
        repo,
        Config.load(repo),
        _state(repo),
        "T1",
        base="main",
        head_sha=kw.get("head", "d" * 40),
        tip=lambda: _git(repo, "rev-parse", "main"),
        queued=queued,
    )


def test_a_queue_on_a_red_base_holds_before_any_run(repo: Path, monkeypatch) -> None:
    """The queue would land the proved head later, on a base no run has seen."""
    _project(repo)

    def unexpected(*a, **k):
        raise AssertionError("no run for a merge the queue would defer")

    monkeypatch.setattr(RP, "prove", unexpected)
    held, proof = _hold_for(repo, lambda: True)
    assert "merge queue" in held and proof is None
    held, proof = _hold_for(repo, lambda: None)
    assert "cannot be asked" in held and proof is None


def test_no_queue_on_a_red_base_proves_the_head(repo: Path) -> None:
    _project(repo)
    good = _branch(repo, "good", CALC_OK)
    held, proof = _hold_for(repo, lambda: False, head=good)
    assert not held and proof.ok


def test_the_reds_fix_needs_no_queue_answer(repo: Path, monkeypatch) -> None:
    state = MW.MainState(MW.RED, head="a" * 40, branch="main", new=(RED_ID,), fix_tasks=("T1",))
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: state)
    held, proof = RP.forge_merge_hold(
        Path(), Config(), object(), "T1", base="main", head_sha="d" * 40, tip=lambda: "c" * 40,
        queued=lambda: True,
    )  # fmt: skip
    assert not held and proof is None


def test_pr_sync_does_not_enqueue_on_a_red_queue_protected_base(pr_red) -> None:
    repo, forge = pr_red
    forge.set(merge_queue=True)
    _change(repo, "T1", CALC_OK)
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--model", "claude-opus-5")
    assert code == 0, out + err
    forge.edit(1, checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}], author="operator")
    forge.approve(1, login="alice")
    code, out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, out + err
    assert not forge.calls("pr", "merge"), "enqueued a head the queue would land later"
    assert "merge queue" in json.loads(out)["waiting"][0]["note"]


def test_a_deselected_test_of_the_change_makes_the_run_partial(repo: Path) -> None:
    """`--deselect` in the project's config would leave a changed test unrun but the run green."""
    two = (
        "from pkg.calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n\n\n"
        "def test_double_b():\n    assert 0\n"
    )
    _project(
        repo, {"pytest.ini": "[pytest]\naddopts = --deselect=tests/test_calc.py::test_double_b\n"}
    )
    code, said = _merge(repo, "T1", {**CALC_OK, "tests/test_calc.py": two})
    _held(repo, code, said, "partial", "deselected")


def test_a_refusal_does_not_claim_a_whole_suite_that_never_ran(repo: Path) -> None:
    _hub_project(repo)
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    _held(repo, code, said, "tests/test_calc.py::test_double")
    assert "whole suite run" not in said


def test_a_command_narrowed_to_files_is_not_a_whole_suite(repo: Path) -> None:
    _hub_project(repo, command=f"{PYTEST} tests/test_calc.py")
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "whole suite", "narrowed")


def test_a_deselected_test_in_the_whole_suite_is_partial(repo: Path) -> None:
    """The deselected new failure must not be hidden behind a tolerated known red."""
    _hub_project(
        repo,
        {
            "pytest.ini": "[pytest]\naddopts = --deselect=tests/test_far.py::test_far\n",
            "tests/test_far.py": "def test_far():\n    assert 0\n",
        },
    )
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "partial", "deselected")


def test_the_environment_cannot_narrow_the_proof(repo: Path, monkeypatch) -> None:
    """An ambient PYTEST_ADDOPTS belongs to whoever runs ddflow, not to the project's suite."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "--ignore=tests/test_far.py")
    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"})
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "tests/test_far.py::test_far")


def test_documents_only_needs_no_test_command(repo: Path) -> None:
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "docs", {"notes.md": "words\n"})
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    gates["unit_tests"] = replace(gates["unit_tests"], command="")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)
        docs = RP.prove(repo, cfg, source_sha=source, target_sha=target)
        code = RP.prove(repo, cfg, source_sha=_branch(repo, "code", CALC_OK), target_sha=target)
    assert docs.ok and docs.result == "documents-only"
    assert not code.ok and code.result == "unavailable"


def test_a_command_without_pytest_is_never_replaced_by_a_guess(repo: Path) -> None:
    """pytest.ini is present: ddflow must still not run its own pytest in place of `make test`."""
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "code", CALC_OK)
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    for command in ("make test", "npm test", "uv run python -m unittest"):
        gates["unit_tests"] = replace(gates["unit_tests"], command=command)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(RP, "load_gates", lambda *a, **k: gates)
            proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
        assert not proof.ok and proof.result == "unavailable", (command, proof.text())
        assert "test runner" in proof.why


def test_a_skipped_test_of_the_change_is_not_verified(repo: Path) -> None:
    """One own test passes, another is skipped: the skipped one has not run."""
    _project(repo)
    skipped = (
        "import pytest\n\n\ndef test_ran():\n    pass\n\n\n"
        "@pytest.mark.skip(reason='later')\ndef test_never():\n    assert 0\n"
    )
    code, said = _merge(
        repo,
        "T1",
        {
            **CALC_OK,
            "tests/test_calc.py": FILES["tests/test_calc.py"],
            "tests/test_skip.py": skipped,
        },
    )
    _held(repo, code, said, "partial", "skipped", "tests/test_skip.py")


def test_a_skipped_covering_test_is_not_verified(repo: Path) -> None:
    """A covering test file has one passing test and one skipped test: the skipped one has not run."""
    covering = (
        "import pytest\nfrom pkg.calc import double\n\n\n"
        "def test_double():\n    assert double(2) == 4\n\n\n"
        "@pytest.mark.skip(reason='later')\ndef test_edge():\n    assert 0\n"
    )
    _project(repo, {"tests/test_calc.py": covering})
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "partial", "skipped", "tests/test_calc.py")


def test_a_suite_that_never_started_is_not_said_to_have_run(repo: Path) -> None:
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "infra", {"pyproject.toml": "[project]\nname = 'x'\n"})
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    gates["unit_tests"] = replace(gates["unit_tests"], command="make test")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)
        proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
    assert proof.result == "unavailable" and "whole suite run" not in proof.text()


def test_a_masked_exit_status_cannot_hide_failures(repo: Path) -> None:
    """`|| true` makes pytest's failures exit 0 and makes the command two commands: it holds
    (no run of it can be shown complete), whatever the summary says."""
    _project(
        repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"}, command=f"{PYTEST} || true"
    )
    code, said = _merge(repo, "T1", {"pyproject.toml": "[project]\nname = 'x'\n"})
    _held(repo, code, said, "unavailable", "several commands")


def test_a_command_that_ignores_paths_is_not_a_whole_suite(repo: Path) -> None:
    _hub_project(
        repo,
        {"tests/test_far.py": "def test_far():\n    assert 0\n"},
        command=f"{PYTEST} --ignore=tests/test_far.py",
    )
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "narrowed")


def test_ignored_paths_from_the_gates_environment_are_not_a_whole_suite(repo: Path) -> None:
    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"})
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "infra", {"pyproject.toml": "[project]\nname = 'x'\n"})
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    env = {"PYTEST_ADDOPTS": "--ignore=tests/test_far.py"}
    gates["unit_tests"] = replace(gates["unit_tests"], env=env)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)
        proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
    assert not proof.ok and "narrowed" in proof.why, proof.text()


def test_an_ignored_test_file_of_the_change_is_not_verified(repo: Path) -> None:
    """The named run needs the same narrowing check as the suite."""
    _project(repo, {"pytest.ini": "[pytest]\naddopts = --ignore=tests/test_skip.py\n"})
    code, said = _merge(
        repo,
        "T1",
        {**CALC_OK, "tests/test_skip.py": "def test_never():\n    assert 0\n"},
    )
    _held(repo, code, said, "narrowed", "tests/test_skip.py")


def test_one_test_says_whether_a_command_runs_pytest() -> None:
    assert RP.TS.runs_pytest("uv run pytest tests/ -q")
    assert RP.TS.runs_pytest("python -m pytest")
    assert RP.TS.runs_pytest("/venv/bin/py.test -x")
    assert not RP.TS.runs_pytest("make test")
    assert not RP.TS.runs_pytest("echo 'unterminated")
    assert RP.TS.pytest_at(["uv", "run", "pytest", "-q"]) == 2


def test_hold_stops_pr_sync_after_base_turns_red(repo: Path, tmp_path: Path, monkeypatch) -> None:
    """B-redhold-pr-sync: a request opened while green must not be merged by pr sync after the
    base turns red under [merge].when_main_red = hold."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", PYTEST)
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write(
            '\n[flow]\nintegration = "pr"\nforge = "github"\n[merge]\nwhen_main_red = "hold"\n'
        )
    first = _commit_files(repo, FILES, "sources")
    _record(repo, first, {})
    _git(repo, "push", "-q", "origin", "main")
    bindir, state = install(tmp_path, remote)
    monkeypatch.setenv("PATH", f"{bindir}:{Path('/usr/bin')}:{Path('/bin')}")
    monkeypatch.setenv(STATE_ENV, str(state))
    forge = Forge(state)
    forge.set(viewer="operator")

    # Open the PR while main is green.
    _change(repo, "T1", CALC_OK)
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--model", "claude-opus-5")
    assert code == 0, out + err

    # Now main turns red and is pushed to origin.
    second = _commit_files(repo, {"base.md": "red\n"}, "base turns red")
    _record(repo, second, {RED_ID: ""})
    _git(repo, "push", "-q", "origin", "main")

    # Approve the PR and run pr sync: hold must stop the forge merge.
    forge.edit(1, checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}], author="operator")
    forge.approve(1, login="alice")
    code, out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, out + err
    body = json.loads(out)
    assert not forge.calls("pr", "merge"), "pr sync merged despite when_main_red = hold"
    assert "when_main_red = hold" in body["waiting"][0]["note"]

    # Also verify an approved PR on a green base DOES merge under hold.
    green_head = _commit_files(repo, {"base.md": "green\n"}, "base green again")
    _record(repo, green_head, {})
    _git(repo, "push", "-q", "origin", "main")
    code, out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, out + err
    assert forge.calls("pr", "merge"), "pr sync did not merge on green base under hold"


def test_hold_stops_auto_merge_on_red_base(pr_red) -> None:
    """B-redhold-pr-sync: pr_merge = auto must not arm auto-merge when base is red under hold."""
    from ddflow.infra.log import EventLog
    from ddflow.services.flow import open_request

    repo, forge = pr_red
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('pr_merge = "auto"\n[merge]\nwhen_main_red = "hold"\n')
    _change(repo, "T1", CALC_OK)
    pass_pipeline(repo, "T1", omit=("merge",))
    opened = open_request(repo, Config.load(repo), EventLog(repo), "T1", model="claude-opus-5")
    assert opened.ok
    assert not forge.calls("pr", "merge"), (
        "open_request armed auto-merge despite when_main_red = hold"
    )
    assert any(
        "auto-merge not requested" in w and "when_main_red = hold" in w for w in opened.warnings
    )


def test_hold_gates_forge_merge_hold_unless_green_or_fix(repo: Path, monkeypatch) -> None:
    """Under hold, forge_merge_hold holds on red or unreadable tip, and allows green or fix."""
    _project(repo)
    cfg = Config.load(repo)
    cfg.merge.when_main_red = "hold"
    head = _git(repo, "rev-parse", "HEAD")

    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: "",
        queued=lambda: False,
    )
    assert "cannot be read" in held and proof is None

    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: head,
        queued=lambda: False,
    )
    assert "when_main_red = hold" in held and proof is None

    green_state = MW.MainState(MW.GREEN, head=head, branch="main")
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: green_state)
    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: head,
        queued=lambda: False,
    )
    assert not held and proof is None

    fix_state = MW.MainState(MW.RED, head=head, branch="main", new=(RED_ID,), fix_tasks=("T9",))
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: fix_state)
    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T9",
        base="main",
        head_sha="d" * 40,
        tip=lambda: head,
        queued=lambda: False,
    )
    assert not held and proof is None


# ---- the whole suite left to the scheduled run (D-deferred-full-suite-2026-12-01, item 3) -----


def test_an_unnarrowable_change_lands_awaiting_the_scheduled_run_not_a_suite_run(
    repo: Path,
) -> None:
    from ddflow.services import deferred as D

    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"})
    run_cli(repo, "config", "ci.full_suite_interval_s", "14400")
    _change(repo, "T1", CALC_OK)
    holder = _state(repo).items["T1"].lease.holder
    from ddflow.api.gates import Evidence, record
    from ddflow.services.gates.handrecord import CI_RUN

    record(  # a ci that ran: the deferral the proof adds is then made durable on it
        repo,
        "T1",
        "ci",
        outcome="passed",
        evidence=Evidence(note="n", ran_by=CI_RUN, ci_scope={"scope": "selected"}),
        agent=holder,
    )
    result = api.merge_item(repo, "T1", agent=holder)
    assert result.exit == 0, getattr(result, "reason", "")
    proof = result.data["red_proof"]
    # the named tests passed; test_far (a new failure the suite would hold on) never ran
    assert proof["result"] == "deferred" and proof["tests"] == ["tests/test_calc.py"]
    assert "whole_suite" not in proof or not proof["whole_suite"]
    assert "scheduled run" in proof["why"]
    assert [r.item for r in D.Store(repo / ".ddflow" / "local" / "deferred.json").requests()] == [
        "T1"
    ]  # and the merge left the request the scheduled run settles
    # durable: the item's ci gate is a deferred partial, so a lost store is rebuilt from it
    from ddflow.services.gates import deferred_outcome as DO

    assert DO.awaits_deferred_run(_state(repo).items["T1"])
    (repo / ".ddflow" / "local" / "deferred.json").unlink()
    from ddflow.services.ci import deferred_run as DR

    store = DR.store_for(repo)
    assert DR.rebuild_from_gates(store, _state(repo).items, now=1.0) == 1
    assert [r.item for r in store.requests()] == ["T1"]


def test_a_command_narrowed_to_files_never_defers_the_whole_suite(repo: Path) -> None:
    narrowed = f"{PYTEST} tests/test_calc.py"
    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"}, command=narrowed)
    run_cli(repo, "config", "ci.full_suite_interval_s", "14400")
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "narrowed")  # unavailable, never a deferral that nothing could settle


def test_a_forge_merge_is_held_when_the_proof_defers_the_whole_suite(repo: Path) -> None:
    _hub_project(repo)
    run_cli(repo, "config", "ci.full_suite_interval_s", "14400")
    cfg = Config.load(repo)
    base = _git(repo, "rev-parse", "main")
    head = _branch(repo, "hubby", CALC_OK)
    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha=head,
        tip=lambda: base,
        queued=lambda: False,
    )
    assert proof.result == "deferred" and "scheduled run" in held  # no bookkeeping on the forge
