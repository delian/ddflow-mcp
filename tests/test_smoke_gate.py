"""The smoke gate (GM-smoke-gate, D-merge-smoke-gate-accepted-2026-11-11): a seconds-long
pre-gate. A broken import and a bandit finding fail it fast; a tool that is missing is
`unavailable`, never `passed`, and does not stop the other checks."""

from __future__ import annotations

import importlib
import pkgutil
import shlex
import sys
import time
from pathlib import Path

from ddflow.config import Config
from ddflow.config_sections import smoke as SC
from ddflow.config_sections._docs import SECTION_CLASSES
from ddflow.services import smoke as S

ROOT = Path(__file__).resolve().parents[1]
BANDIT = "uv run --no-project --with bandit bandit -q -ll"


def _tree(tmp_path: Path, **modules: str) -> Path:
    """A tiny project: `ddflow/surfaces/declared/<name>.py` per keyword."""
    for pkg in ("ddflow", "ddflow/surfaces", "ddflow/surfaces/declared"):
        (tmp_path / pkg).mkdir(parents=True, exist_ok=True)
        (tmp_path / pkg / "__init__.py").write_text("")
    for name, body in modules.items():
        (tmp_path / "ddflow/surfaces/declared" / f"{name}.py").write_text(body)
    return tmp_path


def _cfg(**over) -> SC.SmokeConfig:
    cfg = Config().smoke
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def _by(report: S.Report) -> dict[str, S.Check]:
    return {c.name: c for c in report.checks}


def test_a_family_module_that_fails_to_import_fails_smoke_within_the_budget(tmp_path):
    root = _tree(
        tmp_path, good="COMMANDS = ()\n", boom='COMMANDS = ()\nraise ImportError("boom")\n'
    )
    t0 = time.monotonic()
    report = S.run(root, [], _cfg(budget_s=30))
    assert time.monotonic() - t0 < 30
    probe = _by(report)["probe"]
    assert probe.outcome == S.FAILED
    assert "ddflow.surfaces.declared.boom" in probe.detail and "boom" in probe.detail
    assert report.outcome == S.FAILED and report.refused


def test_a_clean_tree_passes_the_probe(tmp_path):
    root = _tree(tmp_path, good="COMMANDS = ()\n")
    assert _by(S.run(root, [], _cfg()))["probe"].outcome == S.PASSED


def test_a_file_without_commands_is_not_probed(tmp_path):
    root = _tree(tmp_path, helper='raise ImportError("not a family")\n')
    assert S.probe_modules(root) == []


def test_a_b608_pattern_fails_bandit(tmp_path):
    root = _tree(tmp_path)
    (root / "ddflow/q.py").write_text(
        "def q(cur, name):\n    return cur.execute(f\"SELECT * FROM t WHERE n = '{name}'\")\n"
    )
    report = S.run(root, ["ddflow/q.py"], _cfg(probe=False, bandit_command=BANDIT, budget_s=120))
    bandit = _by(report)["bandit"]
    assert bandit.outcome == S.FAILED, bandit
    assert "B608" in bandit.detail
    assert report.refused


def test_a_missing_bandit_is_unavailable_and_the_other_checks_still_run(tmp_path):
    root = _tree(tmp_path, good="COMMANDS = ()\n")
    (root / "ddflow/ok.py").write_text("X = 1\n")
    report = S.run(
        root,
        ["ddflow/ok.py"],
        _cfg(
            bandit_command="no-such-bandit-binary -q",
            ruff_command=f"{shlex.quote(sys.executable)} -m ruff",
        ),
    )
    checks = _by(report)
    assert checks["bandit"].outcome == S.UNAVAILABLE
    assert checks["probe"].outcome == S.PASSED and checks["ruff"].outcome == S.PASSED
    assert report.outcome == S.UNAVAILABLE and not report.refused


def test_a_missing_ruff_is_unavailable_and_does_not_refuse(tmp_path):
    root = _tree(tmp_path, good="COMMANDS = ()\n")
    (root / "ddflow/ok.py").write_text("X = 1\n")
    report = S.run(root, ["ddflow/ok.py"], _cfg(ruff_command="no-such-ruff-binary"))
    checks = _by(report)
    assert checks["ruff"].outcome == S.UNAVAILABLE
    assert checks["probe"].outcome == S.PASSED  # the other checks ran
    assert not report.refused and report.outcome == S.UNAVAILABLE


def test_on_unavailable_refuse_makes_an_unavailable_check_refuse(tmp_path):
    root = _tree(tmp_path)
    (root / "ddflow/ok.py").write_text("X = 1\n")
    report = S.run(
        root, ["ddflow/ok.py"], _cfg(ruff_command="no-such-ruff-binary", on_unavailable="refuse")
    )
    assert report.refused and "ruff unavailable" in report.summary()


def test_the_default_is_unavailable_not_refuse():
    assert Config().smoke.on_unavailable == "unavailable"
    assert Config().smoke.budget_s == 60
    assert SC.SmokeConfig.__dataclass_fields__["on_unavailable"]


def test_ruff_finding_fails(tmp_path):
    root = _tree(tmp_path)
    (root / "ddflow/bad.py").write_text("import os\n")
    report = S.run(
        root,
        ["ddflow/bad.py"],
        _cfg(
            probe=False,
            ruff_command=f"{shlex.quote(sys.executable)} -m ruff",
            bandit_command="true",
        ),
    )
    assert _by(report)["ruff"].outcome == S.FAILED and report.refused


def test_changed_test_files_run_and_a_failing_one_fails(tmp_path):
    root = _tree(tmp_path)
    (root / "tests").mkdir()
    (root / "tests/test_x.py").write_text("def test_x():\n    assert False\n")
    report = S.run(
        root,
        ["tests/test_x.py"],
        _cfg(
            probe=False,
            ruff_command=f"{shlex.quote(sys.executable)} -m ruff",
            test_command=f"{shlex.quote(sys.executable)} -m pytest -q -x -p no:cacheprovider",
        ),
    )
    assert _by(report)["tests"].outcome == S.FAILED


def test_a_spent_budget_is_unavailable_never_passed(tmp_path):
    root = _tree(tmp_path, good="COMMANDS = ()\n")
    ticks = iter([0.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0])
    report = S.run(root, [], _cfg(budget_s=5), clock=lambda: next(ticks))
    assert _by(report)["probe"].outcome == S.UNAVAILABLE
    assert report.outcome == S.UNAVAILABLE


def test_disabled_runs_nothing(tmp_path):
    report = S.run(_tree(tmp_path), [], _cfg(enabled=False))
    assert report.checks == [] and report.disabled and not report.refused


def test_the_probe_list_equals_the_registry_list():
    from ddflow.surfaces.declared import family_modules

    mods = S.probe_modules(ROOT)
    declared = {m for m in mods if m.startswith("ddflow.surfaces.declared.")}
    assert declared == {m.__name__ for m in family_modules()}
    sections = {m for m in mods if m.startswith("ddflow.config_sections.")}
    registered = {c.__module__ for c in SECTION_CLASSES.values()}
    assert registered <= sections  # every declared section's module is probed
    package = importlib.import_module("ddflow.config_sections")
    assert sections == {
        f"ddflow.config_sections.{i.name}"
        for i in pkgutil.iter_modules(package.__path__)
        if not i.name.startswith("__")
    }
    for pkg in ("core.handlers", "surfaces.tools"):
        found = {m for m in mods if m.startswith(f"ddflow.{pkg}.")}
        package = importlib.import_module(f"ddflow.{pkg}")
        on_disk = {
            f"ddflow.{pkg}.{i.name}"
            for i in pkgutil.iter_modules(package.__path__)
            if not i.name.startswith("__")
        }
        assert found == on_disk, pkg  # every module of the package, none invented
        for m in found:
            importlib.import_module(m)  # each listed name is a real module


def test_the_probe_on_this_repo_is_inside_the_budget():
    t0 = time.monotonic()
    report = S.run(ROOT, [], _cfg())
    took = time.monotonic() - t0
    assert _by(report)["probe"].outcome == S.PASSED, report.summary()
    assert took < Config().smoke.budget_s


def test_run_configured_reads_every_knob_from_the_config_and_names_the_changed_files(tmp_path):
    """The one entry a merge or ci calls: `run_configured(root, base, cfg)`, which reads
    `[smoke]` off the whole config and asks git for the changed paths itself."""
    import subprocess

    root = _tree(tmp_path)
    (root / "ddflow/ok.py").write_text("X = 1\n")
    git = ["git", "-c", "user.email=a@b", "-c", "user.name=n"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run([*git, *args], cwd=root, check=True)
    (root / "ddflow/bad.py").write_text("import os\n")  # F401, new since base
    cfg = Config()
    cfg.smoke.probe = False
    cfg.smoke.bandit_command = "no-such-bandit-binary"
    cfg.smoke.test_command = "no-such-pytest-binary"
    report = S.run_configured(root, "main", cfg)
    got = _by(report)
    assert got["ruff"].outcome == S.FAILED and "bad.py" in got["ruff"].detail
    assert got["bandit"].outcome == S.UNAVAILABLE
    assert S.changed_files(root, "main") == ["ddflow/bad.py"]


def test_changed_files_lists_a_committed_change_and_leaves_out_a_deleted_one(tmp_path):
    import subprocess

    root = _tree(tmp_path)
    (root / "ddflow/gone.py").write_text("X = 1\n")
    git = ["git", "-c", "user.email=a@b", "-c", "user.name=n"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run([*git, *args], cwd=root, check=True)
    (root / "ddflow/gone.py").unlink()
    (root / "ddflow/new.py").write_text("Y = 2\n")
    for args in (["add", "-A"], ["commit", "-qm", "change"]):
        subprocess.run([*git, *args], cwd=root, check=True)
    assert S.changed_files(root, "main~1") == ["ddflow/new.py"]


def test_a_root_with_no_registering_module_is_unavailable_not_passed(tmp_path):
    report = S.run(tmp_path, [], _cfg())
    assert _by(report)["probe"].outcome == S.UNAVAILABLE


def test_a_staged_change_reverted_in_the_work_tree_is_still_listed(tmp_path):
    import subprocess

    root = _tree(tmp_path)
    (root / "ddflow/q.py").write_text("X = 1\n")
    git = ["git", "-c", "user.email=a@b", "-c", "user.name=n"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run([*git, *args], cwd=root, check=True)
    (root / "ddflow/q.py").write_text("X = 'staged'\n")
    subprocess.run([*git, "add", "ddflow/q.py"], cwd=root, check=True)
    (root / "ddflow/q.py").write_text("X = 1\n")
    assert S.changed_files(root, "main") == ["ddflow/q.py"]
