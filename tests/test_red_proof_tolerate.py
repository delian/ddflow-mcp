"""D-promiscuous-tolerate-main-red-2026-12-02 (Bc084e96b8d): a failing named test in the
standalone proof does not hold a merge when it is red on the target with the same failure text
and is neither one of the change's own tests nor an import-reach covering test. An always-run
guard and a weak-rank pick are named tests, but they do not cover the change by reach."""

from __future__ import annotations

from pathlib import Path

from conftest import run_cli
from helpers import git as _git
from test_main_red_standalone import (
    CALC_OK,
    PYTEST,
    _commit_files,
    _merge,
    _project,
    _record,
)

from ddflow.services import baseline_store as BS
from ddflow.services import red_proof as RP
from ddflow.services.testrunner import PYTEST as PYTEST_RUNNER
from ddflow.services.testrunner import reader_for as _reader_for


def _compound(command: str) -> bool:
    """Whether an option appended to ``command`` may not reach its runner."""
    return not _reader_for(command).appendable(command)


GUARD_ID = "tests/test_guard.py::test_guard"
NOTES_ID = "tests/test_lonely_notes.py::test_notes"
CLUSTERED = PYTEST.replace(" -q ", " -qx ")
GUARD = "ALWAYS = True\n\n\ndef test_guard():\n    assert 0, 'the repo-wide scan is red'\n"
OTHER = "ALWAYS = True\n\n\ndef test_guard():\n    assert 0, 'a different red'\n"


def _text_of(repo: Path, name: str, test_id: str, command: str = PYTEST) -> str:
    """The failure text of ``test_id`` from a real run of its file, as the record is made."""
    from ddflow.config import Config
    from ddflow.services.gates import runner as G
    from ddflow.services.gates.defs import GateDef

    _out, ev = G.run_command_gate(
        GateDef(id="measure", command=f"{command} tests/{name}"), repo, cfg=Config.load(repo)
    )
    return str((ev.get("failed_reasons") or {})[test_id])


def _text_of_the_guard(repo: Path) -> str:
    """The failure text the target's record is made from: that of a real run of the guard, as
    `baseline_measure` takes it from the gate evidence (the store keeps its digest)."""
    from ddflow.config import Config
    from ddflow.services.gates import runner as G
    from ddflow.services.gates.defs import GateDef

    _out, ev = G.run_command_gate(
        GateDef(id="measure", command=f"{PYTEST} tests/test_guard.py"), repo, cfg=Config.load(repo)
    )
    return str((ev.get("failed_reasons") or {})[GUARD_ID])


def _red_guard(repo: Path, text: str = GUARD, failure: str | None = None) -> None:
    """A project whose always-run guard is red on the target, the record naming it with the
    failure text a real run gives (``failure`` overrides it)."""
    _project(repo, {"tests/test_guard.py": text})
    failure = _text_of_the_guard(repo) if failure is None else failure
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {"tests/test_red.py::test_red": "", GUARD_ID: failure})


def test_an_always_run_guard_red_on_the_target_does_not_hold_a_covered_change(repo: Path) -> None:
    _red_guard(repo)
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 0, said
    assert "tolerated" in said and GUARD_ID in said


def test_the_tolerated_guard_is_recorded_in_the_proof(repo: Path) -> None:
    _red_guard(repo)
    from ddflow import api

    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "pkg/calc.py")
    run_cli(repo, "claim", "T2")
    tree = repo / ".ddflow" / "worktrees" / "T2"
    _commit_files(tree, CALC_OK, "T2: change")
    from helpers import state as _state

    holder = _state(repo).items["T2"].lease.holder
    result = api.merge_item(repo, "T2", agent=holder)
    assert result.exit == 0, getattr(result, "reason", "")
    proof = result.data["red_proof"]
    assert proof["result"] == "passed"
    assert GUARD_ID in proof["tolerated"]


def test_a_guard_that_is_not_red_on_the_target_still_holds(repo: Path) -> None:
    _project(repo, {"tests/test_guard.py": GUARD})  # the record does not name it
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert GUARD_ID in said


def test_a_guard_red_on_the_target_with_another_failure_holds(repo: Path) -> None:
    _red_guard(repo, GUARD, failure="not what the guard says now")
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert GUARD_ID in said


def test_a_test_of_the_change_red_on_the_target_still_holds(repo: Path) -> None:
    broken = {"tests/test_calc.py": "def test_double():\n    assert 0\n"}
    _project(repo, broken)
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {"tests/test_calc.py::test_double": "boom"})
    code, said = _merge(repo, "T1", {**CALC_OK, **broken})
    assert code == 3, said
    assert "tests/test_calc.py::test_double" in said


def test_an_import_reach_test_red_on_the_target_still_holds(repo: Path) -> None:
    _project(
        repo, {"tests/test_red.py": "from pkg import shared\n\n\ndef test_red():\n    assert 0\n"}
    )
    code, said = _merge(repo, "T1", {"pkg/shared.py": "VALUE = 2\n"})
    assert code == 3, said
    assert "already red" in said


def _ev(reasons: dict[str, str]) -> dict:
    return {"failed_reasons": reasons}


def test_the_same_failure_text_is_judged_by_digest() -> None:
    red = {"a::t"}
    same = {"a::t": BS.digest_of("boom")}
    tolerated, held = RP._tolerated(("a::t",), _ev({"a::t": "boom"}), red, same, set())
    assert (tolerated, held) == (("a::t",), ())
    other = {"a::t": BS.digest_of("another")}
    tolerated, held = RP._tolerated(("a::t",), _ev({"a::t": "boom"}), red, other, set())
    assert (tolerated, held) == ((), ("a::t",))


def test_a_record_or_a_run_with_no_text_cannot_show_the_same_failure() -> None:
    red = {"a::t"}
    tolerated, held = RP._tolerated(("a::t",), _ev({"a::t": "boom"}), red, {"a::t": ""}, set())
    assert (tolerated, held) == ((), ("a::t",))
    tolerated, held = RP._tolerated(("a::t",), _ev({}), red, {"a::t": BS.digest_of("boom")}, set())
    assert (tolerated, held) == ((), ("a::t",))


def test_a_file_the_change_reaches_is_never_tolerated() -> None:
    tolerated, held = RP._tolerated(
        ("a.py::t",),
        _ev({"a.py::t": "boom"}),
        {"a.py::t"},
        {"a.py::t": BS.digest_of("boom")},
        {"a.py"},
    )
    assert (tolerated, held) == ((), ("a.py::t",))


def test_an_id_that_is_not_red_on_the_target_is_held() -> None:
    tolerated, held = RP._tolerated(("a::new",), _ev({}), {"a::t"}, {}, set())
    assert (tolerated, held) == ((), ("a::new",))


def test_a_test_picked_only_by_its_name_red_on_the_target_does_not_hold(repo: Path) -> None:
    """`test_lonely_notes.py` shares a word with `pkg/lonely.py` and imports nothing."""
    notes = "def test_notes():\n    assert 0, 'a red that has nothing to do with it'\n"
    _project(repo, {"tests/test_lonely_notes.py": notes})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(
        repo,
        head,
        {
            "tests/test_red.py::test_red": "",
            NOTES_ID: _text_of(repo, "test_lonely_notes.py", NOTES_ID),
        },
    )
    ok = "from pkg import lonely\n\n\ndef test_ok():\n    assert lonely.VALUE == 2\n"
    code, said = _merge(repo, "T1", {"pkg/lonely.py": "VALUE = 2\n", "tests/test_ok.py": ok})
    assert code == 0, said
    assert "tolerated" in said and NOTES_ID in said


def test_an_importer_red_on_the_target_with_the_same_text_still_holds(repo: Path) -> None:
    importer = "from pkg import lonely\n\n\ndef test_uses():\n    assert 0, 'red'\n"
    _project(repo, {"tests/test_zzz_uses.py": importer})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    uses = "tests/test_zzz_uses.py::test_uses"
    _record(
        repo,
        head,
        {"tests/test_red.py::test_red": "", uses: _text_of(repo, "test_zzz_uses.py", uses)},
    )
    code, said = _merge(repo, "T1", {"pkg/lonely.py": "VALUE = 2\n"})
    assert code == 3, said
    assert "already red" in said and uses in said


def test_the_tolerated_proof_does_not_also_call_the_guard_covering(repo: Path) -> None:
    _red_guard(repo)
    from helpers import state as _state

    from ddflow import api

    run_cli(repo, "task", "add", "T3", "--title", "t", "--globs", "pkg/calc.py")
    run_cli(repo, "claim", "T3")
    _commit_files(repo / ".ddflow" / "worktrees" / "T3", CALC_OK, "T3: change")
    holder = _state(repo).items["T3"].lease.holder
    result = api.merge_item(repo, "T3", agent=holder)
    assert result.exit == 0
    assert result.data["red_proof"]["already_red"] == []


def test_a_command_that_stops_at_the_first_failure_does_not_forgive(repo: Path) -> None:
    _project(repo, {"tests/test_guard.py": GUARD}, command=f"{PYTEST} -x")
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {GUARD_ID: _text_of(repo, "test_guard.py", GUARD_ID, f"{PYTEST} -x")})
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert "stops at its first failure" in said
    assert "covering this change" not in said  # the guard does not reach it


def test_a_tolerated_red_that_is_all_there_is_to_run_verifies_nothing_and_holds(repo: Path) -> None:
    notes = "def test_notes():\n    assert 0, 'a red that has nothing to do with it'\n"
    _project(repo, {"tests/test_lonely_notes.py": notes})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    text = _text_of(repo, "test_lonely_notes.py", NOTES_ID)
    _record(repo, head, {"tests/test_red.py::test_red": "", NOTES_ID: text})
    code, said = _merge(repo, "T1", {"pkg/lonely.py": "VALUE = 2\n"})
    assert code == 3, said
    assert "no test passed" in said


def test_a_fail_fast_in_the_pytest_config_cannot_hide_a_covering_test(repo: Path) -> None:
    """`addopts = -x` stops pytest at the tolerated guard, before `test_calc` could fail: the
    proof lifts it (`--maxfail=0` after the config's options), so the change's test runs."""
    first = "ALWAYS = True\n\n\ndef test_first():\n    assert 0, 'the repo-wide scan is red'\n"
    first_id = "tests/test_aaa_guard.py::test_first"
    _project(repo, {"pytest.ini": "[pytest]\naddopts = -x\n", "tests/test_aaa_guard.py": first})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(
        repo,
        head,
        {
            "tests/test_red.py::test_red": "",
            first_id: _text_of(repo, "test_aaa_guard.py", first_id),
        },
    )
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    assert code == 3, said
    assert "tests/test_calc.py::test_double" in said  # it ran, and it failed


def test_a_suite_only_proof_with_passing_tests_is_a_pass(repo: Path) -> None:
    """A conftest change names no own or covering file: the whole suite is the only step."""
    _project(repo)
    code, said = _merge(repo, "T1", {"tests/conftest.py": "X = 1\n"})
    assert code == 0, said
    assert "whole suite" in said and "no test passed" not in said


def test_a_reader_of_the_changed_file_red_on_the_target_still_holds(repo: Path) -> None:
    """A test that reads `pkg/lonely.py` by its path is selected for it by the reads index: a
    route to the change, unlike a name or a phrase."""
    reader = (
        "from pathlib import Path\n\n\ndef test_reads():\n"
        "    assert Path('pkg/lonely.py').read_text() == 'nope', 'red'\n"
    )
    _project(repo, {"tests/test_zzz_reader.py": reader})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    rid = "tests/test_zzz_reader.py::test_reads"
    _record(
        repo,
        head,
        {"tests/test_red.py::test_red": "", rid: _text_of(repo, "test_zzz_reader.py", rid)},
    )
    ok = "from pkg import lonely\n\n\ndef test_ok():\n    assert lonely.VALUE == 2\n"
    code, said = _merge(repo, "T1", {"pkg/lonely.py": "VALUE = 2\n", "tests/test_ok.py": ok})
    assert code == 3, said
    assert rid in said and "already red" in said


def test_a_known_red_that_also_errors_at_teardown_is_held(repo: Path) -> None:
    """The target's record shows the failure text only: a second row, the teardown error, is a
    failure it cannot show to be the same."""
    both = (
        "import pytest\n\nALWAYS = True\n\n\n@pytest.fixture\ndef boom():\n    yield\n"
        "    raise RuntimeError('teardown')\n\n\ndef test_both(boom):\n    assert 0, 'red'\n"
    )
    _project(repo, {"tests/test_both.py": both})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    rid = "tests/test_both.py::test_both"
    _record(
        repo, head, {"tests/test_red.py::test_red": "", rid: _text_of(repo, "test_both.py", rid)}
    )
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert rid in said


def test_fail_fast_is_read_from_clusters_and_a_zero_maxfail() -> None:
    from ddflow.services import testselect as TS

    for stops in (
        "pytest -qx",
        "pytest -xq",
        "pytest -x",
        "pytest --exitfirst",
        "pytest --maxfail=1",
        "pytest --maxfail 2",
        "pytest --maxfail",
    ):
        assert TS.fail_fast(stops), stops
    assert TS.fail_fast("pytest --maxfail=0 -x") and TS.fail_fast("pytest --maxfail=1")
    for compound in (
        "pytest -x && pytest --maxfail=0",
        "pytest -x; pytest",
        "pytest --maxfail=0 || pytest -x",
    ):
        assert TS.fail_fast(compound), compound
    assert TS.fail_fast("pytest --maxfail=1\npytest --maxfail=0")
    assert not TS.fail_fast("pytest -q\npytest --maxfail=0")
    assert not TS.fail_fast("pytest -k 'test_a or\ntest_b' --maxfail=0")  # a quoted newline
    assert not TS.fail_fast("PYTEST_ADDOPTS=-q pytest")  # an inline option that does not stop
    assert not TS.fail_fast("PYTEST_ADDOPTS= pytest")
    assert not TS.fail_fast("PYTEST_ADDOPTS=--maxfail=0 pytest")
    for zero in ("--maxfail 0", "--maxfail=+0", "--maxfail=-0", "--maxfail=00"):
        assert not TS.fail_fast(f"PYTEST_ADDOPTS=-q pytest {zero}"), zero
    assert not TS.fail_fast("pytest -k 'a$b' --maxfail=0")  # single quotes keep a $ literal
    assert not TS.fail_fast("pytest -k 'a#b' --maxfail=0")  # a # inside quotes is plain text
    # syntax this reading does not model is "cannot tell", and so may stop early
    for unmodelled in (
        "pytest -q # unit\npytest -x",
        "pytest tests/a\\ #b.py -x",
        "pytest \\\n  --maxfail=1",
        "(pytest -q)# don't stop\npytest --maxfail=0",
        "pytest $((0))#literal; pytest -x",
        "pytest --basetemp=$(:)#tmp -x",
        "pytest `echo -q`",
        "PYTEST_ADDOPTS=-x pytest -q",
        "env PYTEST_ADDOPTS='-q -x' pytest",
        "PYTEST_ADDOPTS=--exitfirst pytest",
        'pytest "--maxfa$(printf il)=1"',
        'pytest "$(printf %s -x)"',
        "pytest $FLAGS",
        'pytest "$FLAGS"',
        'pytest "-k a\\" -x"',
    ):
        assert TS.fail_fast(unmodelled), unmodelled
    assert not TS.fail_fast("pytest -q && pytest --maxfail=0")
    assert TS.fail_fast("pytest --maxfail=abc") and TS.fail_fast("pytest --maxfail=")
    for runs_on in (
        "pytest -x --maxfail=0",
        "pytest --maxfail=1 --maxfail=0",
        "pytest --maxfail=00",
        "pytest --maxfail=+0",
        "pytest --maxfail=-0",
        "pytest -q",
        "pytest -rx",
        "pytest -rA",
        "pytest --maxfail=0",
        "pytest --maxfail 0",
        "pytest -k expr -n 4",
    ):
        assert not TS.fail_fast(runs_on), runs_on


def test_a_clustered_fail_fast_does_not_forgive(repo: Path) -> None:
    _project(repo, {"tests/test_guard.py": GUARD}, command=CLUSTERED)
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {GUARD_ID: _text_of(repo, "test_guard.py", GUARD_ID, CLUSTERED)})
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert "stops at its first failure" in said


def test_a_guard_held_for_a_different_failure_is_not_said_to_cover_the_change(repo: Path) -> None:
    _red_guard(repo, GUARD, failure="not what the guard says now")
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert GUARD_ID in said and "covering this change" not in said


def test_a_failed_run_without_a_readable_count_summary_is_not_forgiven(
    monkeypatch, tmp_path
) -> None:
    from ddflow.services.gates.defs import GateDef

    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    boom = "the repo-wide scan is red"
    ev = {
        "exit": 1,
        "failed_tests": [GUARD_ID],
        "failed_reasons": {GUARD_ID: boom},
        "tail": "done",
    }
    monkeypatch.setattr(
        RP, "_execute", lambda *a, **k: ("failed", ev, f"FAILED {GUARD_ID} - {boom}\n")
    )
    run = {"cfg": None, "runner": PYTEST_RUNNER, "red_digests": {GUARD_ID: BS.digest_of(boom)}}
    got = RP._run_named(
        tmp_path,
        GateDef(id="unit_tests", command=PYTEST),
        ["tests/test_guard.py"],
        {GUARD_ID},
        run,
        (),
    )
    assert got["result"] == RP.FAILED  # nothing accounts for the failures: not forgiven


def test_a_test_that_only_spells_a_changed_identifier_does_not_reach_it(repo: Path) -> None:
    """The spelling route is a text match: a known red of such a test does not hold."""
    spells = "def test_spells():\n    assert 0, 'a red naming lonely_marker only in text'\n"
    only = {"pkg/lonely.py": "lonely_marker = 2\n"}
    _project(repo, {"tests/test_unrelated_text.py": spells, "pkg/lonely.py": "lonely_marker = 1\n"})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    sid = "tests/test_unrelated_text.py::test_spells"
    _record(
        repo,
        head,
        {"tests/test_red.py::test_red": "", sid: _text_of(repo, "test_unrelated_text.py", sid)},
    )
    ok = "from pkg import lonely\n\n\ndef test_ok():\n    assert lonely.lonely_marker == 2\n"
    code, said = _merge(repo, "T1", {**only, "tests/test_ok.py": ok})
    assert code == 0, said


def test_the_tolerated_failures_of_every_step_stay_in_the_evidence(monkeypatch, tmp_path) -> None:
    from ddflow.services.gates.defs import GateDef

    ok = {"result": RP.PASSED, "command": "c", "counts": "1 passed"}
    monkeypatch.setattr(RP, "_run_named", lambda *a, **k: {**ok, "tolerated": ("a::covering",)})
    monkeypatch.setattr(
        RP, "_run_suite", lambda *a, **k: {**ok, "tolerated": ("b::suite", "a::covering")}
    )
    chosen = RP._Chosen(own=(), covering=("tests/x.py",), unnarrowed="a hub")
    said = RP._run(tmp_path, GateDef(id="unit_tests", command=PYTEST), chosen, set(), {})
    assert said["result"] == RP.PASSED
    assert said["tolerated"] == ("a::covering", "b::suite")


def test_a_cached_or_shared_result_with_no_output_is_not_forgiven(monkeypatch, tmp_path) -> None:
    """A result-cache hit or a shared in-flight run carries evidence but no output: the failure
    rows cannot be counted, so nothing is forgiven."""
    from ddflow.services.gates.defs import GateDef

    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    boom = "the repo-wide scan is red"
    ev = {
        "exit": 1,
        "failed_tests": [GUARD_ID],
        "failed_reasons": {GUARD_ID: boom},
        "tail": "1 failed, 1 passed in 0.1s",
    }
    monkeypatch.setattr(RP, "_execute", lambda *a, **k: ("failed", ev, ""))  # no output
    run = {"cfg": None, "runner": PYTEST_RUNNER, "red_digests": {GUARD_ID: BS.digest_of(boom)}}
    gdef = GateDef(id="unit_tests", command=PYTEST)
    got = RP._run_named(tmp_path, gdef, ["tests/test_guard.py"], {GUARD_ID}, run, ())
    assert got["result"] == RP.FAILED and not got.get("tolerated")


def test_an_env_wrapper_cannot_be_shown_to_forward_the_limit_so_the_proof_holds_unrun(
    repo: Path,
) -> None:
    """`env -u PYTEST_ADDOPTS` may keep an appended option for itself (and drops the protective
    environment): the proof holds without running the suite. The run that does lift an
    `addopts = -x` is `test_a_fail_fast_in_the_pytest_config_cannot_hide_a_covering_test`."""
    first = "ALWAYS = True\n\n\ndef test_first():\n    assert 0, 'the repo-wide scan is red'\n"
    first_id = "tests/test_aaa_guard.py::test_first"
    command = f"env -u PYTEST_ADDOPTS {PYTEST}"
    _project(
        repo,
        {"pytest.ini": "[pytest]\naddopts = -x\n", "tests/test_aaa_guard.py": first},
        command=command,
    )
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {"tests/test_red.py::test_red": "", first_id: "boom"})
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    assert code == 3, said
    assert "several commands" in said  # `env` may take the limit for itself: not provable


def test_a_compound_test_command_cannot_be_proved_complete_and_holds(repo: Path) -> None:
    first = "ALWAYS = True\n\n\ndef test_first():\n    assert 0, 'the repo-wide scan is red'\n"
    first_id = "tests/test_aaa_guard.py::test_first"
    command = f"env -u PYTEST_ADDOPTS {PYTEST} && {PYTEST}"
    _project(
        repo,
        {"pytest.ini": "[pytest]\naddopts = -x\n", "tests/test_aaa_guard.py": first},
        command=command,
    )
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {"tests/test_red.py::test_red": "", first_id: "boom"})
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    assert code == 3, said
    assert "several commands" in said


def test_one_invocation_is_not_compound() -> None:
    assert not _compound("uv run pytest tests/ -q --timeout=420 -n 4")
    assert _compound("pytest && pytest") and _compound("pytest -q\npytest")
    assert _compound("pytest `x`")  # unreadable: cannot tell
    for single in (
        "pytest -q < /dev/null",
        "pytest -q 2>&1",
        "pytest -q > out.txt",
        "pytest -q >> log 2>&1",
    ):
        assert not _compound(single), single  # a redirection is not a second command
    assert _compound("pytest;") and _compound("pytest -q &") and _compound("pytest\n")
    for unappendable in (
        "env -u PYTEST_ADDOPTS sh -c 'pytest'",
        "env -u PYTEST_ADDOPTS /bin/ash -c 'exec pytest'",
        "env -S 'sh -c pytest'",
        "bash -c 'pytest -q'",
        "ls | xargs pytest",
        "(pytest) >cover.out",
        "tox -e py311",
        "./run-tests.sh",
        "pytest --",
        "run pytest",
        "python run pytest",
        "uv pytest",
        "uv run ./wrapper pytest",
        "poetry exec pytest",
        "uvx pytest",
        "uv run --env-file pytest sh -c 'exec pytest -x'",
        "uv run --some-new-option pytest",
        "uvx run pytest",
        "uv run csh -c 'exec pytest -x'",
        "uv run tcsh -c 'pytest'",
        "uv run ./wrapper.sh pytest",
        "uv run sh -c 'exec pytest -x'",
        "uv run bash -c 'pytest -x'",
        "uv run env -u PYTEST_ADDOPTS pytest",
        "pytest -x # nightly",  # the limit would land inside the comment
        "pytest -x # unit tests",
        "python -m pytest -q -- tests/",
    ):
        assert _compound(unappendable), unappendable
    for appendable in (
        "uv run pytest tests/ -q",
        "python -m pytest",
        "python3.11 -m pytest",
        "FOO=1 pytest -q",
        "poetry run pytest",
        "uv run python -m pytest -q",
        "uv run --python 3.12 python -W error -m pytest",
        "uv run --with pytest-xdist pytest -q",
        "uv run --python 3.12 pytest",
        "/usr/bin/pytest",
    ):
        assert not _compound(appendable), appendable


def test_a_known_red_that_also_errors_holds_in_the_whole_suite_too(repo: Path) -> None:
    both = (
        "import pytest\n\n\n@pytest.fixture\ndef boom():\n    yield\n"
        "    raise RuntimeError('teardown')\n\n\ndef test_both(boom):\n    assert 0, 'red'\n"
    )
    _project(repo, {"tests/test_both.py": both, "pkg/uses_a.py": "from pkg import calc\n"})
    run_cli(repo, "config", "gates.unit_tests_hub_importers", "1")  # pkg/calc.py is a hub
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    rid = "tests/test_both.py::test_both"
    _record(
        repo, head, {"tests/test_red.py::test_red": "", rid: _text_of(repo, "test_both.py", rid)}
    )
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert rid in said and "whole suite" in said


def test_a_test_the_import_graph_cannot_read_is_not_taken_for_one_that_does_not_reach(
    repo: Path,
) -> None:
    """Latin-1 source with a coding line: pytest runs it, the selector cannot read it, and it
    imports the changed module. Its known red must hold, not be tolerated as unrelated."""
    body = (
        b"# -*- coding: latin-1 -*-\n# caf\xe9\nfrom pkg import lonely\n\n\n"
        b"def test_unreadable():\n    assert 0, 'red'\n"
    )
    _project(repo, {})
    (repo / "tests" / "test_lonely_latin.py").write_bytes(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "an unreadable test")
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    uid = "tests/test_lonely_latin.py::test_unreadable"
    _record(
        repo,
        head,
        {"tests/test_red.py::test_red": "", uid: _text_of(repo, "test_lonely_latin.py", uid)},
    )
    ok = "from pkg import lonely\n\n\ndef test_ok():\n    assert lonely.VALUE == 2\n"
    code, said = _merge(repo, "T1", {"pkg/lonely.py": "VALUE = 2\n", "tests/test_ok.py": ok})
    assert code == 3, said
    assert uid in said


def test_an_unreadable_test_with_no_other_route_is_held_too(repo: Path) -> None:
    body = (
        b"# -*- coding: latin-1 -*-\n# caf\xe9\nfrom pkg import lonely\n\n\n"
        b"def test_unreadable():\n    assert 0, 'red'\n"
    )
    _project(repo, {})
    (repo / "tests" / "test_zzq_unrelated_name.py").write_bytes(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "an unreadable test")
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    uid = "tests/test_zzq_unrelated_name.py::test_unreadable"
    text = _text_of(repo, "test_zzq_unrelated_name.py", uid)
    _record(repo, head, {"tests/test_red.py::test_red": "", uid: text})
    ok = "from pkg import lonely\n\n\ndef test_ok():\n    assert lonely.VALUE == 2\n"
    code, said = _merge(repo, "T1", {"pkg/lonely.py": "VALUE = 2\n", "tests/test_ok.py": ok})
    assert code == 3, said
    assert uid in said
