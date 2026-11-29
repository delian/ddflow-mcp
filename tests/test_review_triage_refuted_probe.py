"""Be259c1167a: `review triage --refuted --probe x` recorded a HIGH finding refuted on a probe that names
no test, no file, no commit and no run, while a full probe naming a test file by its stem was refused. A
refutation can pass a gate (passed on refutation), so its probe must be one that can be checked later: a
test, a file path, a commit sha or a command with its argument between backticks -- with no
word-count allowance for a refutation (B9ce0128a19)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_review_triage_gate import _in_repo, _setup, _triaged  # noqa: F401

import ddflow.api.review as api

FAIL = 1


def _refute(repo, probe):
    return api.triage(repo, "T1", gate="critic", finding=1, verdict="refuted", probe=probe)


@pytest.mark.parametrize(
    "probe",
    [
        "x",
        "`x`",
        "`not true`",
        "`ran no tests`",
        "`the tests pass`",
        "`works for me`",
        "`npm run`",
        "`bun run`",
        "`npm run --silent`",
        "`npm run --prefix 3.11`",
        "`uv run --python 3.11`",
        "`python -m`",
        "`python -m -q`",
        "`python -I -m`",
        "`uv --no-project run`",
        "`uv --python run`",
        "`uv --python=run`",
        "`uv run uv --python run`",
        "`npm --prefix run`",
        "`uv --bogus run`",
        "`uv --python 3.11 --bogus run`",
        "`uv --bogus value run`",
        "`/usr/bin/env pytest -k`",
        "`/usr/bin/env python -m`",
        "`/usr/bin/env -S python -m`",
        "`/usr/bin/env -S pytest -k`",
        "`/usr/bin/env uv run`",
        "`uv run env pytest -k`",
        "`uv run env python -m`",
        "`uv run uv run`",
        "`uv run uv run pytest -k`",
        "`/usr/bin/env -i FOO=bar pytest -k`",
        "`/usr/bin/python3.12 -m`",
        "`/usr/bin/python3.12 -m",
        "`/usr/bin/python3.12 -m\nthis cannot happen",
        "`go run`",
        "`python -c`",
        "`python -c -q`",
        "`python3 -m`",
        "`python3 -m -q`",
        "`python3 -c`",
        "`python3 -c -q`",
        "`/usr/bin/npm run`",
        "`/usr/bin/uv run --python 3.11`",
        "`pytest -k`",
        '`pytest "-k"`',
        '`python "-m"`',
        "`pytest -k -q`",
        "`python -m pytest -k`",
        "`uv run pytest -k`",
        "`uv run --python 3.11 pytest -k`",
        "`uv run python -m pytest -k`",
        "`poetry run python -m pytest -m`",
        "`n/a`",
        "the theory in `review` is wrong",
        "not a defect, e.g. when input is empty",
        "not a defect, i.e. this is prose",
        "read/write",
        "not reproducible on 20261127",
        "ok",
        "p",
        "not true",
        "x y",
        "ran it: x",
        "n/a",
        "yes/no",
        "and/or",
        "true/false",
        "on/off",
        "not reproducible: A/B runs both pass",
        "pass/fail",
        "input/output",
        "1/2",
        "24/7",
        "`yes/no`",
        "`and/or`",
        "`true/false`",
        "`on/off`",
        "`/`",
        "? ?",
        "I read it",
        "make sure the nit is fine",
        "make test passes",
        "not a python 3.11 problem",
        "not a python 3.x problem",
        "did not run pytest -k missing",
        "never ran the tests",
        "ran no tests",
        "the word defaced is not a commit",
        "an empty `` span",
        "a blank `  ` span",
    ],
)
def test_a_refutation_on_an_uncheckable_probe_is_refused_and_records_nothing(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert "refut" in out.reason and "backticks" in out.reason, out.reason
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "tests/test_a.py passes",
        "`pytest -k one` shows it cannot happen",
        "the function is in ddflow/api/review/triaging.py and never reaches that branch",
        "README.md explains why this cannot happen",
        "docs/README explains why this cannot happen",
        "already fixed in 4f2a9c1",
        "`make lint` is clean",
        "`make pytest -k` passed",
        "`git log --grep python -m` passed",
        "`git log --grep uv run` passed",
        "`git log --grep '&&'` passed",
        "`pytest -q '>'` passed",
        "`pytest -q '&'` passed",
        "`pytest -q '(fast)'` passed",
        "`go build` succeeds",
        "`go run ./cmd/app` succeeds",
        "`npm run lint --silent` is clean",
        "`uv run --python 3.11 pytest -q` passes",
        "`uv run python -m pytest -q` passes",
        "`python -I -m pytest -q` passes",
        "`python -W error -m pytest -q` passes",
        "`uv --no-project run pytest -q` passes",
        "`uv --python 3.11 run pytest -q` passes",
        "`/usr/bin/env pytest -q` passes",
        "`/usr/bin/env -S 'pytest -q'` passes",
        "`/usr/bin/env python -m pytest -q` passes",
        "`uv run env pytest -q` passes",
        "`uv run env python -m pytest -q` passes",
        "`uv run uv run pytest -q` passes",
        "`/usr/bin/env -i FOO=bar pytest -q` passes",
        "`/definitely-not-installed/python -m pytest` passes",
        "`/definitely-not-installed/python3 -c pass` succeeds",
        "`/definitely-not-installed/python3.12 -m pytest -q` passes",
        "`/definitely-not-installed/pytest -q` passes",
        "`./scripts/check --all` runs from the target repo, not the process cwd",
        "`./scripts/check` succeeds",
        "`/definitely-not-installed/python` succeeds",
        "`pytest -q -k expression` passes",
        '`pytest -q -k "not slow"` passes',
        "ran `uv sync`: nothing to change",
        "`bun test` passes",
        "`just test` passes",
    ],
)
def test_a_checkable_refutation_is_recorded(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


@pytest.mark.parametrize("probe", ["`pytest -q`", "`bun test`", "`just test`"])
def test_a_command_probe_does_not_depend_on_the_host_path(repo, tmp_path, monkeypatch, probe):
    _setup(repo, tmp_path, gates=("critic",))
    monkeypatch.setenv("PATH", "")
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


@pytest.mark.parametrize(
    "probe", ["not reproducible; last seen 2026/11/27", "not reproducible: 1/2/3"]
)
def test_numeric_slash_chains_are_not_file_evidence(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "`cargo test -q`: fails on main",
        "`go run -race ./cmd/app`: passes",
        "`tox -e py312`: passes",
        "`sort order`: syntactically invokes sort with its operand",
    ],
)
def test_backticked_commands_do_not_use_a_runner_allowlist(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


@pytest.mark.parametrize(
    "probe",
    [
        "ran `CI=1 pytest -q tests/test_review_triage_refuted_probe.py`: green",
        "`sudo -u ci make lint`: clean",
        "`time cargo test`: passes",
        "`sudo -- make lint`: clean",
        "`time -- cargo test`: passes",
    ],
)
def test_environment_assignments_and_wrappers_name_real_commands(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


@pytest.mark.parametrize("probe", ["`CI=1 pytest -k`", "`CI=1 python -m`", "`CI=1 ran no tests`"])
def test_environment_assignments_preserve_required_argument_guards(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe", ["`uv --python`", "`uv --python= run pytest -q`", "`uv run --python= pytest -q`"]
)
def test_runner_options_require_their_values(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe", ["`python -W`", "`python -W -m pytest`", "`python --check-hash-based-pycs=`"]
)
def test_python_options_require_their_values(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "the failure only reproduces in CI/CD",
        "tested on x86/ARM64",
        "PASS/FAIL",
        "TCP/IP",
        "North/SOUTH explains why this cannot happen",
    ],
)
def test_uppercase_prose_pairs_are_not_file_evidence(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe", ["`pytest -q &&`", "`pytest -q |`", "`pytest -q >`", "`pytest -q &`"]
)
def test_only_a_simple_shell_command_is_command_evidence(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "`time pytest -k`",
        "`sudo -u ci python -m`",
        "`time -- pytest -k`",
        "`sudo -- python -m`",
        "`time -l pytest -k`",
        "`sudo -b python -m`",
        "`sudo -k pytest -k`",
    ],
)
def test_wrapped_commands_preserve_required_argument_guards(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize("probe", ["`pytest -q (`", "`(pytest -q)`"])
def test_shell_parentheses_are_not_simple_command_evidence(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize("probe", ["`uv run time pytest -k`", "`uv run sudo python -m`"])
def test_runner_script_wrappers_preserve_required_argument_guards(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


def test_multiline_command_span_does_not_leak_file_evidence(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, "`python -m\n/usr/bin/python`")
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


def test_complete_one_word_span_preserves_outside_test_evidence(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, "`x`; tests/test_a.py proves this")
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


def test_placeholder_shaped_user_text_is_an_ordinary_refusal(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, "\x000\x00")
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize("probe", ["`CI=1 x`", "`env x`", "`time x`", "`sudo x`"])
def test_wrappers_cannot_make_a_one_word_command_refutable(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "ui/README explains why this cannot happen",
        ".github/CODEOWNERS explains why this cannot happen",
        "3rdparty/README explains why this cannot happen",
    ],
)
def test_lowercase_directories_keep_uppercase_file_evidence(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


@pytest.mark.parametrize(
    "probe",
    [
        "`sudo --preserve-env=HOME pytest -q tests/test_x.py`: ran after the env fix",
        "`time -l cargo test`: passes",
        "`sudo -b make lint`: clean",
        "`sudo -k make lint`: clean",
    ],
)
def test_wrapper_options_do_not_require_a_host_specific_allowlist(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]
