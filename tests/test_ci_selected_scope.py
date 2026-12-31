"""An item's ci run takes the non-test hooks plus the tests its change reaches; the whole
suite stays for --full, the merge queue's batch and every change the selector cannot map
(DX-ci-selected-scope, D-test-economy-r2)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import ci_marker as CM

HOOKS = """\
repos:
  - repo: local
    hooks:
      - id: tests
        name: tests
        entry: >-
          pytest tests/ -m "not slow"
          -q
        language: system
"""


@pytest.fixture
def stubs(tmp_path, monkeypatch):
    """`pre-commit` and `pytest` on PATH that log how they were called."""
    bin_dir, log = tmp_path / "bin", tmp_path / "log"
    bin_dir.mkdir()
    log.mkdir()
    for name, body in (
        (
            "pre-commit",
            f"echo \"SKIP=$SKIP\" >> {log}/precommit\necho 'ruff check....Passed'\n"
            # a full run must report its test hook (a hook skipped for want of a test file is
            # unavailable, B717b798547): the stub reports it unless SKIP names it
            "case \",$SKIP,\" in *,tests,*) ;; *) printf 'tests....Passed\\n- hook id: tests\\n\\n1 passed in 0.01s\\n' ;; esac\n",
        ),
        ("pytest", f'echo "$@" >> {log}/pytest\necho 1 passed in 0.01s\n'),
    ):
        f = bin_dir / name
        f.write_text("#!/bin/sh\n" + body)
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv(A.IN_GATE_ENV, raising=False)
    return log


def _write(repo, files):
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")


@pytest.fixture
def project(repo):
    run_cli(repo, "init")
    _write(
        repo,
        {
            ".pre-commit-config.yaml": HOOKS,
            "pkg/__init__.py": "",
            "pkg/mod.py": "A = 1\n",
            "pkg/other.py": "B = 1\n",
            "tests/conftest.py": "",
            "tests/test_mod.py": "from pkg import mod\n\ndef test_a():\n    assert mod.A\n",
            "tests/test_other.py": "from pkg import other\n\ndef test_b():\n    assert other.B\n",
        },
    )
    return repo


def _branch(repo, files):
    _git(repo, "switch", "-q", "-c", "work")
    _write(repo, files)


def _calls(log: Path, name: str) -> list[str]:
    f = log / name
    return f.read_text().splitlines() if f.exists() else []


def test_an_item_runs_only_the_selected_test_files_and_records_the_scope(project, stubs):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.ok, res.reason
    assert _calls(stubs, "precommit") == ["SKIP=tests,scenarios"]
    (call,) = _calls(stubs, "pytest")
    assert "tests/test_mod.py" in call and "test_other" not in call and "tests/ " not in call
    assert "-m not slow" in call and "-q" in call  # the hook's own options are kept
    assert res.scope["scope"] == "selected" and res.scope["selected"] == 1
    assert res.scope["tests"] == ["tests/test_mod.py"] and res.scope["cut"] == 0
    assert len(json.dumps(res.scope)) < 600  # small evidence


def test_full_runs_the_whole_suite_through_the_unmodified_hook(project, stubs):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True, full=True)
    assert res.ok and res.scope["scope"] == "full"
    assert _calls(stubs, "precommit") == ["SKIP="] and not _calls(stubs, "pytest")


def test_b38f45faabc_lane_full_run_also_runs_the_manual_slow_tier(project, stubs):
    _branch(
        project,
        {
            ".pre-commit-config.yaml": HOOKS
            + "      - id: compat-slow\n"
            + "        name: compat slow\n"
            + "        entry: pytest tests/compat -m slow\n"
            + "        language: system\n"
            + "        stages: [manual]\n",
            "pkg/mod.py": "A = 2\n",
        },
    )
    res = CI.run(project, Config.load(project), base="main", for_item=True, full=True)
    assert res.ok and res.scope["scope"] == "full"
    assert res.command.count("--hook-stage manual --all-files") == 1
    assert "pre-commit run compat-slow --hook-stage manual --all-files" in res.command
    assert len(_calls(stubs, "precommit")) == 2


def test_b38f45faabc_selector_escalated_full_run_also_runs_the_slow_tier(project, stubs):
    _branch(
        project,
        {
            ".pre-commit-config.yaml": HOOKS
            + "      - id: compat-slow\n"
            + "        name: compat slow\n"
            + "        entry: pytest tests/compat -m slow\n"
            + "        language: system\n"
            + "        stages: [manual]\n",
            "pkg/mod.py": "A = 2\n",
        },
    )
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.scope["scope"] == "full"  # The shared CI config itself forces whole-suite recall.
    assert "pre-commit run compat-slow --hook-stage manual --all-files" in res.command


def test_b38f45faabc_full_explicit_default_command_is_not_expanded(project, stubs):
    _branch(
        project,
        {
            ".pre-commit-config.yaml": HOOKS
            + "      - id: compat-slow\n"
            + "        name: compat slow\n"
            + "        entry: pytest tests/compat -m slow\n"
            + "        language: system\n"
            + "        stages: [manual]\n",
            "pkg/mod.py": "A = 2\n",
        },
    )
    res = CI.run(
        project,
        Config.load(project),
        base="main",
        for_item=True,
        full=True,
        command=CI.DEFAULT_COMMAND,
    )
    assert res.command == CI.DEFAULT_COMMAND
    assert "--hook-stage manual" not in res.command


def test_the_knob_full_and_a_call_not_for_an_item_run_the_whole_suite(project, stubs):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    cfg = Config.load(project)
    cfg.ci.tests_scope = "full"
    assert CI.run(project, cfg, base="main", for_item=True).scope["scope"] == "full"
    assert CI.run(project, Config.load(project), base="main").scope == {}
    assert not _calls(stubs, "pytest")


def test_full_on_the_base_itself_runs_the_whole_suite_not_the_last_commit(project, stubs):
    """B-ci-full-skips-tests-on-events-head: `ci run --full --ref main` narrowed the default
    pre-push command to ``sha^..sha`` when the ref was the base itself, so the sole (events:)
    commit's diff skipped the `tests` hook and --full ran no test yet exited 0. ``full`` means
    the whole suite: the default command keeps ``--all-files``."""

    res = CI.run(project, Config.load(project), ref="HEAD", base="main", for_item=True, full=True)
    assert res.ok, res.reason
    assert res.scope["scope"] == "full"
    assert "--all-files" in res.command and "--from-ref" not in res.command, res.command
    assert _calls(stubs, "precommit") == ["SKIP="]


def test_an_explicit_default_command_is_run_as_written_not_narrowed(project, stubs):
    """B-ci-full-skips-tests-on-events-head: `--command` written as the default phrase was
    silently rewritten to ``--from-ref ... --to-ref HEAD`` with no notice. A named command is
    the operator's own: it runs as written, ``--all-files`` intact."""

    res = CI.run(project, Config.load(project), ref="HEAD", base="main", command=CI.DEFAULT_COMMAND)
    assert res.ok, res.reason
    assert "--all-files" in res.command and "--from-ref" not in res.command, res.command


def test_a_configured_full_scope_on_the_base_runs_the_whole_suite(project, stubs):
    """B-ci-full-skips-tests-on-events-head: `[ci].tests_scope = "full"` is a whole-suite run too,
    so on a ref equal to its base the default command keeps ``--all-files`` instead of narrowing to
    the last commit -- otherwise an events-only head skips the tests hook and 'full' runs nothing."""

    cfg = Config.load(project)
    cfg.ci.tests_scope = "full"
    res = CI.run(project, cfg, ref="HEAD", base="main", for_item=True)
    assert res.ok, res.reason
    assert res.scope["scope"] == "full"
    assert "--all-files" in res.command and "--from-ref" not in res.command, res.command


def test_a_comment_only_change_to_a_hub_is_scoped_selected_not_the_whole_suite(project, stubs):
    """Bug B0bdd3b9a39: a format/comment-only change to a hub scoped the whole suite, so a
    trivial fix cleared its ci gate only after a ~12-minute run over a red main. The change
    cannot affect a test's outcome, so the affected tests and the non-test hooks are the whole
    truth. An import REORDER is NOT neutral (imports run in order); a whitespace-only change is."""
    _write(
        project,
        {
            "pkg/hub.py": "from pkg import mod\nfrom pkg import other\n",
            "tests/test_h1.py": "import pkg.hub\n\ndef test_h1():\n    pass\n",
            "tests/test_h2.py": "import pkg.hub\n\ndef test_h2():\n    pass\n",
        },
    )
    _branch(project, {"pkg/hub.py": "from pkg import mod\nfrom pkg import other  # touched\n"})
    cfg = Config.load(project)
    cfg.gates.unit_tests_hub_importers = 1
    res = CI.run(project, cfg, base="main", for_item=True)
    assert res.scope["scope"] == "selected", res.scope
    assert "behaviour-neutral" in res.scope["why"], res.scope["why"]
    (call,) = _calls(stubs, "pytest")
    ran = sorted(t for t in call.split() if t.startswith("tests/"))
    assert ran == ["tests/test_h1.py", "tests/test_h2.py"], (
        call
    )  # the worked files, never the whole `tests/` dir
    assert _calls(stubs, "precommit") == ["SKIP=tests,scenarios"]


def test_a_real_code_change_to_a_hub_still_runs_the_whole_suite(project, stubs):
    _write(
        project,
        {
            "pkg/hub.py": "from pkg import mod\nV = mod.A\n",
            "tests/test_h1.py": "import pkg.hub\n\ndef test_h1():\n    assert pkg.hub.V\n",
            "tests/test_h2.py": "import pkg.hub\n\ndef test_h2():\n    pass\n",
        },
    )
    _branch(project, {"pkg/hub.py": "from pkg import mod\nV = mod.A + 1\n"})
    cfg = Config.load(project)
    cfg.gates.unit_tests_hub_importers = 1
    res = CI.run(project, cfg, base="main", for_item=True)
    assert res.scope["scope"] == "full" and "hub" in res.scope["why"]
    assert not _calls(stubs, "pytest")


def test_a_hub_or_suite_configuration_change_falls_back_to_the_whole_suite(project, stubs):
    cfg = Config.load(project)
    cfg.gates.unit_tests_hub_importers = 2
    _write(
        project,
        {
            f"tests/test_u{i}.py": "from pkg import other\n\ndef test_u():\n    assert other.B\n"
            for i in range(2)
        },
    )
    _branch(project, {"pkg/other.py": "B = 2\n"})
    hub = CI.run(project, cfg, base="main", for_item=True)
    assert hub.scope["scope"] == "full" and "hub" in hub.scope["why"]
    _git(project, "switch", "-q", "main")
    _git(project, "branch", "-q", "-D", "work")
    _branch(project, {"pyproject.toml": "[project]\nname='x'\n"})
    cfgd = CI.run(project, Config.load(project), base="main", for_item=True)
    assert cfgd.scope["scope"] == "full" and "pyproject.toml" in cfgd.scope["why"]
    assert not _calls(stubs, "pytest")


def test_an_unknown_file_type_and_no_reaching_test_run_the_whole_suite(project, stubs):
    _branch(project, {"data/blob.bin": "x"})
    assert (
        "file type"
        in CI.run(project, Config.load(project), base="main", for_item=True).scope["why"]
    )
    _git(project, "switch", "-q", "main")
    _git(project, "branch", "-q", "-D", "work")
    _branch(project, {"notes/readme.md": "hi\n"})
    none = CI.run(project, Config.load(project), base="main", for_item=True)
    assert none.scope["scope"] == "full" and "no test reaches" in none.scope["why"]


def test_the_merge_queue_integrator_asks_for_the_whole_suite(monkeypatch):
    from ddflow.api import mergequeue_run as MR

    seen = {}

    def fake(repo, **kw):
        seen.update(kw)
        raise RuntimeError("stop")

    monkeypatch.setattr(MR, "ci_run", fake)
    monkeypatch.setattr(MR, "effective_pipeline", lambda repo, cfg, it: ["ci"])
    monkeypatch.setattr(MR.MQ, "log_path", lambda repo, e: Path("log"))
    with pytest.raises(RuntimeError):
        MR._run_checks(
            Path("."), _Cfg(), _It(), MR.MQ.Entry(item="T1", seq=1), {},
            unit_tests=False, timeout_s=0, agent="",
        )  # fmt: skip
    assert seen["full"] is True


class _Cfg:
    pass


class _It:
    id = "T1"


def test_the_marker_line_carries_the_scope_and_the_gate_reads_it_back():
    ev = {"scope": "selected", "selected": 2, "tests": ["tests/a.py"], "cut": 0}
    out = "noise\n" + CM.marker_line(ev) + "\nci: passed\n"
    assert CM.parse_marker(out) == ev and CM.parse_marker("nothing") == {}


def _after(project, ran, summary=()):
    from types import SimpleNamespace as NS

    from ddflow.services import testscope as TSC

    cfg = Config.load(project)
    it = NS(fixes=[], gates={"ci": NS(evidence={"summary": list(summary)})})
    return TSC._after_ci(cfg, NS(bugs={}), it, "pytest -q", project, "main", 3, ran)


def test_unit_tests_is_covered_by_a_ci_run_of_equal_or_wider_scope(project, stubs):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    ran = CI.run(project, Config.load(project), base="main", for_item=True).scope
    sc = _after(project, ran)
    assert sc.scope == "covered" and sc.covered_by.startswith("ci selected run ")
    assert sc.evidence()["covered_by"] == sc.covered_by
    wide = _after(project, {"scope": "full", "sha": "abc"}, summary=["1 passed"])
    assert wide.scope == "covered" and "ci full run" in wide.covered_by
    no_summary = _after(project, {"scope": "full", "sha": "abc"})
    assert no_summary.scope == "full" and "no pytest summary" in no_summary.why


def test_unit_tests_runs_only_the_difference_ci_did_not_take(project, stubs):
    _branch(project, {"pkg/mod.py": "A = 2\n", "pkg/other.py": "B = 2\n"})
    ran = {"scope": "selected", "sha": "abc", "selected": 1, "tests": ["tests/test_mod.py"]}
    sc = _after(project, ran)
    assert sc.scope == "selected"
    assert [t.path for t in sc.tests] == ["tests/test_other.py"]
    assert "tests/test_other.py" in sc.command and "test_mod" not in sc.command


def test_the_item_ci_gate_records_scope_selected_count_and_cut_set(project, stubs):
    (project / ".ddflow" / "config.toml").write_text(
        '[gates]\ntask_pipeline = ["implement", "ci", "merge"]\n'
    )
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "cfg")
    run_cli(project, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "pkg/**")
    run_cli(
        project,
        "task",
        "add",
        "T1",
        "--title",
        "T1 fixture",
        "--phase",
        "P1",
        "--globs",
        "pkg/mod.py",
    )
    assert run_cli(project, "claim", "T1")[0] == 0
    _, out, _ = run_cli(project, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else project / tree
    _write(tree, {"pkg/mod.py": "A = 3\n"})
    res = A.run(project, ref="T1")
    assert res.exit == 0, res.data
    _, out, _ = run_cli(project, "--json", "show", "T1")
    ev = json.loads(out)["gates"]["ci"]["evidence"]["ci_scope"]
    assert ev["scope"] == "selected" and ev["selected"] == 1 and ev["cut"] == 0
    full = A.run(project, ref="T1", full=True)
    _, out, _ = run_cli(project, "--json", "show", "T1")
    assert json.loads(out)["gates"]["ci"]["evidence"]["ci_scope"]["scope"] == "full", full.data


def test_a_conftest_or_test_helper_change_runs_the_whole_suite(project, stubs):
    _branch(project, {"tests/helpers.py": "X = 1\n"})
    helper = CI.run(project, Config.load(project), base="main", for_item=True)
    assert helper.scope["scope"] == "full" and "test infrastructure" in helper.scope["why"]
    _git(project, "switch", "-q", "main")
    _git(project, "branch", "-q", "-D", "work")
    _branch(project, {"tests/conftest.py": "Y = 1\n"})
    conf = CI.run(project, Config.load(project), base="main", for_item=True)
    assert conf.scope["scope"] == "full" and not _calls(stubs, "pytest")


def test_a_forced_unit_tests_gate_runs_instead_of_being_covered(monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.api import gates as AG

    covered = NS(scope="covered", command="", covered_by="ci selected run abc", needs_ci=False)
    monkeypatch.setattr(AG.TSC, "unit_tests_scope", lambda *a: covered)
    monkeypatch.setattr(AG._run, "_covered_by_ci", lambda *a: "RECORDED")
    gdef = NS(id="unit_tests", command="pytest")
    args = (None, None, None, None, None, gdef, None, None)
    assert AG._scoped(*args, False)[2] == "RECORDED"
    assert AG._scoped(*args, True)[2] is None


def test_a_missing_test_runner_is_unavailable_not_a_failed_run(project, stubs):
    _write(
        project,
        {".pre-commit-config.yaml": HOOKS.replace("pytest tests/", "no-such-runner pytest tests/")},
    )
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.status == "unavailable", res.reason
    assert res.scope["scope"] == "selected"


def test_a_bare_sha_ref_runs_the_selected_tests_not_the_whole_suite(project, stubs):
    """B-ci-selected-runs-full-suite: `ci run --ref <sha>` named no item, so it ran the whole
    suite (14064 tests) for a one-file change; the selection needs only the diff against base."""
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    sha = _git(project, "rev-parse", "HEAD").strip()
    res = A.run(project, ref=sha, base="main")
    assert res.data["scope"]["scope"] == "selected", res.data["scope"]
    (call,) = _calls(stubs, "pytest")
    assert "tests/test_mod.py" in call and "test_other" not in call
    assert _calls(stubs, "precommit") == ["SKIP=tests,scenarios"]
    assert "recorded" not in res.data  # no item: nothing to record, scope only
    full = A.run(project, ref=sha, base="main", full=True)
    assert full.data["scope"]["scope"] == "full"
