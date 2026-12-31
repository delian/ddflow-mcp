"""A test that scans the source tree runs when a file it scans changes (B0653773d7c).

`tests/test_remedy_texts.py` reads every package file by a glob, so no import reaches it; a test of
it is over the guard tier's per-test cap and it is no tree guard. Every selected ci passed without
it and two merges turned main red. A scanner is in one of three places now: a tier that always
runs, the scan stage when a file it scans changed, or the evidence, named with why it did not run.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import ci_scope as CS
from ddflow.services.ci import guards as GD
from ddflow.services.ci import runner as RN
from ddflow.services.ci import testscope_reads as TR
from ddflow.services.testselect import Selection

ROOT = Path(__file__).resolve().parents[1]
HOOK = "repos:\n- repo: local\n  hooks:\n  - id: tests\n    entry: pytest -q tests/\n"
#: Spelt apart: `test_ci_always_guards` looks for a package scan in this file's text too.
EVERY = 'rglob("*' + '.py")'
HEAD = "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
SCAN = HEAD + 'def test_a():\n    assert list((ROOT / "pkg").EVERY)\n'


def _write(tmp: Path, rel: str, text: str) -> str:
    text = text.replace("EVERY", EVERY)
    path = tmp / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return rel


def _times(tmp: Path, per_file: dict[str, float]) -> None:
    tests = {
        p.removesuffix(".py").replace("/", ".") + ".test_a": {"s": [s], "at": 1}
        for p, s in per_file.items()
    }
    files = {p: {"s": [s], "at": 1} for p, s in per_file.items()}
    _write(
        tmp,
        ".ddflow/local/durations.json",
        json.dumps({"schema": "durations@1", "run": 1, "tests": tests, "files": files}),
    )


def _planned(monkeypatch, tree: Path, changed: list[str], cfg: Config | None = None):
    """The scope of an item's selected run whose diff is ``changed`` and reaches no test."""
    monkeypatch.setattr(CS, "changed_files", lambda tree, base: list(changed))
    monkeypatch.setattr(CS, "select", lambda tree, base, **kw: Selection(base, list(changed)))
    monkeypatch.setattr(RN, "_default_on_the_diff", lambda repo, cfg, cmd, *a, **kw: cmd)
    cfg = cfg or Config()
    _cmd, scope = RN._plan(
        cfg, tree, "pre-commit run", tree, "HEAD", "main", "", full=False, override=False,
        for_item=True,
    )  # fmt: skip
    return scope


# ---- the incident ---------------------------------------------------------------------------


def test_a_source_change_runs_the_printed_advice_scan(monkeypatch):
    scope = _planned(monkeypatch, ROOT, ["ddflow/services/swarm/projectplugin.py"])
    assert scope.scope == "selected"
    assert "tests/test_remedy_texts.py" in scope.always
    # the unit_tests gate reads what ran from here: "covered" now stands for the scan too
    assert "tests/test_remedy_texts.py" in scope.evidence()["always_tests"]


def test_the_record_names_every_guard_that_ran():
    """B-ci-evidence-guard-list-cut-at-120: unit_tests reads from it what ran already, so the guards
    past the 120th were taken as not run. How many there are hangs on the measured test times, which
    only the main checkout has: a worktree without them never reached 120."""
    guards = [f"tests/test_g{n}.py" for n in range(CS.EVIDENCE_PATHS + 33)]
    ev = CS.Plan("selected", "why", always=guards, cut=guards).evidence()
    assert ev["always_tests"] == guards and ev["always"] == len(guards)
    assert len(ev["cut_tests"]) == CS.EVIDENCE_PATHS and ev["cut"] == len(guards)


# ---- when a scanner runs --------------------------------------------------------------------


@pytest.fixture
def project(tmp_path):
    _write(tmp_path, ".pre-commit-config.yaml", HOOK)
    _write(tmp_path, "tests/test_guard.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    _write(tmp_path, "tests/test_scan.py", SCAN)
    _times(tmp_path, {"tests/test_scan.py": 30.0, "tests/test_guard.py": 0.1})
    return tmp_path


def test_a_slow_scanner_runs_for_a_change_it_scans_and_only_then(monkeypatch, project):
    hit = _planned(monkeypatch, project, ["pkg/deep/mod.py"])
    assert hit.always == ["tests/test_guard.py", "tests/test_scan.py"]
    tier = hit.evidence()["guard_tier"]
    assert tier["scans"] == ["tests/test_scan.py"] and tier["scans_s"] == 30.0
    assert "scans_left_out" not in tier
    miss = _planned(monkeypatch, project, ["docs/x.md"])
    assert miss.always == ["tests/test_guard.py"]
    assert "scans" not in miss.evidence()["guard_tier"]


def test_the_scans_and_the_selection_read_the_diff_since_one_commit(monkeypatch, project):
    """A base that moves between the two readings would leave a scanner woken by neither."""
    since: list[str] = []
    _planned(monkeypatch, project, [])  # sets the stand-ins; the ones that matter are replaced
    monkeypatch.setattr(RN.W, "rev", lambda repo, ref: "c0ffee" if ref == "main" else "")
    monkeypatch.setattr(
        CS, "changed_files", lambda tree, base: since.append(base) or ["pkg/mod.py"]
    )
    monkeypatch.setattr(
        CS, "select", lambda tree, base, **kw: since.append(base) or Selection(base, kw["changed"])
    )
    args = (Config(), project, "pre-commit run", project, "HEAD", "main", "")
    _cmd, scope = RN._plan(*args, full=False, override=False, for_item=True)
    assert "tests/test_scan.py" in scope.always and set(since) == {"c0ffee"}


def test_a_diff_git_cannot_read_once_is_the_whole_suite(monkeypatch, project):
    answers = [None, ["pkg/mod.py"]]
    _planned(monkeypatch, project, [])
    monkeypatch.setattr(CS, "changed_files", lambda tree, base: answers.pop(0))
    args = (Config(), project, "pre-commit run", project, "HEAD", "main", "")
    _cmd, scope = RN._plan(*args, full=False, override=False, for_item=True)
    assert scope.scope == "full"


def test_a_scanner_that_was_woken_runs_whatever_it_costs(monkeypatch, project):
    """Left out for its time it would be a hole again, and the time moves with the host's load."""
    cfg = Config()
    cfg.ci.guard_budget_s = 20
    scope = _planned(monkeypatch, project, ["pkg/mod.py"], cfg)
    assert "tests/test_scan.py" in scope.always


def test_the_reads_index_switch_turns_the_scans_off_and_the_evidence_says_so(monkeypatch, project):
    cfg = Config()
    cfg.gates.unit_tests_reads_index = "off"
    scope = _planned(monkeypatch, project, ["pkg/mod.py"], cfg)
    assert scope.always == ["tests/test_guard.py"]
    [(path, why)] = scope.evidence()["guard_tier"]["scans_left_out"]
    assert path == "tests/test_scan.py" and "unit_tests_reads_index" in why


def test_a_scanner_that_declares_itself_slow_is_named_with_its_reason(monkeypatch, project):
    _write(
        project, "tests/test_scan.py", SCAN + 'SLOW_SCAN = (\n    "it\'s an hour "\n    "long"\n)\n'
    )
    scope = _planned(monkeypatch, project, ["pkg/mod.py"])
    assert scope.always == ["tests/test_guard.py"]
    [(path, why)] = scope.evidence()["guard_tier"]["scans_left_out"]
    assert path == "tests/test_scan.py" and "it's an hour long (scans" in why


def test_the_whole_slow_scan_reason_reaches_the_evidence_past_an_apostrophe(monkeypatch, project):
    """Bceda447ba5: the reason was cut at the first quote of either kind."""
    reason = "it's an hour; the hook holds each item's diff"
    _write(project, "tests/test_scan.py", SCAN + f'SLOW_SCAN = "{reason}"\n')
    scope = _planned(monkeypatch, project, ["pkg/mod.py"])
    [(_path, why)] = scope.evidence()["guard_tier"]["scans_left_out"]
    assert why == f"declares SLOW_SCAN: {reason} (scans pkg/mod.py)"


def test_an_unmeasured_scanner_runs_a_missing_time_is_no_reason_to_drop_it(monkeypatch, project):
    _times(project, {"tests/test_guard.py": 0.1})
    scope = _planned(monkeypatch, project, ["pkg/mod.py"])
    assert "tests/test_scan.py" in scope.always
    assert scope.evidence()["guard_tier"]["scans_unmeasured"] == ["tests/test_scan.py"]


def test_a_scan_is_not_charged_to_the_tier_budget_and_an_always_guard_runs_once(project):
    _write(project, "tests/test_both.py", "ALWAYS = True\n" + SCAN)
    got = GD.tier(Config(), project, changed=["pkg/mod.py"])
    assert got.serial_s == 0.1
    assert sorted(got.paths) == ["tests/test_both.py", "tests/test_guard.py", "tests/test_scan.py"]


def test_the_listing_names_every_scanner_and_what_wakes_it(project):
    text = "\n".join(GD.listing(GD.tier(Config(), project)))
    assert "tests/test_scan.py" in text and "pkg/**/*.py" in text


# ---- what is seen as a scan -----------------------------------------------------------------

FORMS = {
    "a variable root": 'PKG = ROOT / "pkg"\ndef test_a():\n    list(PKG.EVERY)\n',
    "a root handed to a helper": (
        "def _all(root):\n    return list(root.EVERY)\n"
        'def test_a():\n    assert _all(ROOT / "pkg")\n'
    ),
    "a keyword root": (
        "def _all(*, root):\n    return list(root.EVERY)\n"
        'def test_a():\n    assert _all(root=ROOT / "pkg")\n'
    ),
    "a default root": (
        'def _all(root=ROOT / "pkg"):\n    return list(root.EVERY)\n'
        "def test_a():\n    assert _all()\n"
    ),
    "os.walk": 'import os\ndef test_a():\n    list(os.walk(str(ROOT / "pkg")))\n',
    "the glob module": 'import glob\ndef test_a():\n    glob.glob("pkg/**/*.py", recursive=True)\n',
    "the glob module by another name": (
        'import glob as g\ndef test_a():\n    g.iglob("pkg/**/*.py", recursive=True)\n'
    ),
    "the glob function by itself": (
        'from glob import glob\ndef test_a():\n    glob("pkg/**/*.py", recursive=True)\n'
    ),
    "a computed pattern for the glob module": (
        'import glob\ndef test_a():\n    glob.glob(str(ROOT / "pkg" / "**" / "*.py"))\n'
    ),
    "the glob module with a root_dir": (
        'import glob\ndef test_a():\n    glob.glob("**/" "*.py", root_dir=ROOT / "pkg")\n'
    ),
    "a git module by another name": (
        "from project.adapters import git as G\n"
        'def test_a():\n    G.run(ROOT / "pkg", "ls-files")\n'
    ),
    "git grep over a directory wildcard": (
        'def test_a():\n    git(ROOT, "grep", "needle", "--", "pkg/*.py")\n'
    ),
    "os by another name": 'import os as o\ndef test_a():\n    list(o.walk(ROOT / "pkg"))\n',
    "git ls-files": (
        "import subprocess\ndef _all(repo):\n"
        '    return subprocess.run(["git", "-C", str(repo), "ls-files", "-z"])\n'
        "def test_a():\n    assert _all(ROOT / 'pkg')\n"
    ),
    "git grep over a pathspec": (
        "import subprocess\ndef test_a():\n"
        '    subprocess.run(["git", "grep", "-l", "x", "--", "pkg"], cwd=ROOT)\n'
    ),
    "a git helper": 'def test_a():\n    git(ROOT / "pkg", "ls-files")\n',
    "a comprehension over roots": (
        'def test_a():\n    [p for d in (ROOT / "pkg", ROOT / "lib") for p in d.EVERY]\n'
    ),
    "a root handed to a method": (
        "class A:\n    def bare(self=None, *, x=1):\n        pass\n"
        "    def _all(self, root):\n        return list(root.EVERY)\n"
        '    def go(self):\n        self._all(ROOT / "pkg")\n'
    ),
    "a git helper given a literal directory": 'def test_a():\n    git("pkg", "grep", "x")\n',
    "two methods of one name": (
        "class A:\n    def _all(self, root):\n        return list(root.EVERY)\n"
        "class B:\n    def _all(self, base):\n        return base\n"
        'def test_a():\n    A()._all(ROOT / "pkg")\n'
    ),
    "the package's own file": (
        "import pkg\ndef test_a():\n    list(Path(pkg.__file__).parent.EVERY)\n"
    ),
}


@pytest.mark.parametrize("form", FORMS)
def test_each_way_to_scan_a_package_is_seen(form):
    got = TR.reads_of((HEAD + FORMS[form]).replace("EVERY", EVERY), "tests/test_x.py")
    assert TR.scanned(got.scans, ["pkg/deep/mod.py"]) == "pkg/deep/mod.py", got
    assert TR.scanned(got.scans, ["other/mod.py"]) == "", got


def test_a_git_wildcard_without_a_slash_matches_at_any_depth():
    text = HEAD + 'def test_a():\n    git(ROOT, "grep", "needle", "--", "*.py")\n'
    scans = TR.reads_of(text, "tests/test_x.py").scans
    assert TR.scanned(scans, ["pkg/deep/mod.py"]) and TR.scanned(scans, ["top.py"])
    assert not TR.scanned(scans, ["pkg/data.toml"])


@pytest.mark.parametrize(
    "call",
    [
        'run(["git", "grep", "-C", "2", "needle"], cwd=ROOT / "pkg")',
        'git(ROOT / "pkg", "grep", "-C", "2", "needle")',
        'run(["git", "-C", ROOT / "pkg", "grep", "-C", "2", "needle"])',
    ],
)
def test_the_context_option_of_grep_is_no_directory(call):
    scans = TR.reads_of(HEAD + f"def test_a():\n    {call}\n", "tests/test_x.py").scans
    assert scans == ("pkg/**/*",)


def test_a_call_that_only_names_grep_is_no_git_command():
    text = HEAD + (
        "import os\ndef test_a(tmp_path):\n"
        '    os.path.join(ROOT, "grep")\n    subprocess.run(["rg", "grep"], cwd=ROOT)\n'
        "    import glob\n    glob.glob('*.py', root_dir=tmp_path)\n"
    )
    got = TR.reads_of(text, "tests/test_x.py")
    assert got.scans == () and "grep" in got.paths


def test_a_plain_pathspec_is_the_file_and_everything_below_it():
    text = HEAD + 'def test_a():\n    git(ROOT, "grep", "x", "--", "Makefile", "dir.with.dot")\n'
    got = TR.reads_of(text, "tests/test_x.py")
    # not a whole top directory by its name, so the reads index selects the test
    assert TR.matches(got, "Makefile") == "Makefile"
    assert TR.matches(got, "dir.with.dot/deep/file.py")
    assert not TR.matches(got, "other/file.py")


def test_a_scan_of_a_temporary_tree_is_no_scan_of_the_repository():
    text = HEAD + (
        "def _all(root):\n    return list(root.EVERY)\n"
        "def test_a(tmp_path):\n    _all(tmp_path)\n    list(tmp_path.rglob('*'))\n"
        "    git(tmp_path, 'ls-files')\n"
    )
    assert TR.reads_of(text.replace("EVERY", EVERY), "tests/test_x.py").scans == ()


def test_a_scan_made_by_a_shared_helper_belongs_to_the_test_that_calls_it(project):
    helper = HEAD + (
        'def _files():\n    return list((ROOT / "pkg").EVERY)\n'
        "def count():\n    return len(_files())\n"
        "def unrelated():\n    return 1\n"
    )
    _write(project, "tests/scan_support.py", helper)
    _write(
        project,
        "tests/test_calls.py",
        "from scan_support import count\ndef test_a():\n    assert count()\n",
    )
    _write(
        project,
        "tests/test_module.py",
        "import scan_support as S\ndef test_a():\n    assert S.count()\n",
    )
    _write(
        project,
        "tests/test_other.py",
        "from scan_support import unrelated\ndef test_a():\n    assert unrelated()\n",
    )
    got = GD.tier(Config(), project, changed=["pkg/mod.py"]).paths
    assert "tests/test_calls.py" in got and "tests/test_module.py" in got
    assert "tests/test_other.py" not in got


def test_a_shared_helper_that_lists_the_tree_with_git_is_seen_too(project):
    _write(
        project,
        "tests/git_support.py",
        HEAD + "import subprocess\nimport glob as g\n"
        'def tracked():\n    return subprocess.run(["git", "ls-files", "--", "pkg"], cwd=ROOT)\n'
        'def globbed():\n    return list(g.iglob("lib/**/*.py", recursive=True))\n',
    )
    for name in ("tracked", "globbed"):
        text = f"from git_support import {name}\ndef test_a():\n    assert {name}()\n"
        _write(project, f"tests/test_{name}.py", text)
    pkg = GD.tier(Config(), project, changed=["pkg/mod.py"]).paths
    lib = GD.tier(Config(), project, changed=["lib/mod.py"]).paths
    assert "tests/test_tracked.py" in pkg and "tests/test_globbed.py" not in pkg
    assert "tests/test_globbed.py" in lib and "tests/test_tracked.py" not in lib


CALLERS = {
    "by name": "from root_support import files\ndef test_a():\n    files({root})\n",
    "by keyword": "from root_support import files\ndef test_a():\n    files(root={root})\n",
    "through another helper": "from root_support import count\ndef test_a():\n    count({root})\n",
    "a dotted import": (
        "import tests.root_support\ndef test_a():\n    tests.root_support.files({root})\n"
    ),
}


@pytest.mark.parametrize("form", CALLERS)
def test_a_root_handed_to_a_shared_helper_wakes_the_test_that_hands_it(project, form):
    _write(
        project,
        "tests/root_support.py",
        'ROOT = "elsewhere"\ndef files(root):\n    return list(root.EVERY)\n'
        "def count(where):\n    return len(files(where))\n",
    )
    for name, root in (("pkg", 'ROOT / "pkg"'), ("lib", 'ROOT / "lib"'), ("tmp", "tmp_path")):
        _write(project, f"tests/test_of_{name}.py", HEAD + CALLERS[form].format(root=root))
    got = GD.tier(Config(), project, changed=["pkg/mod.py"]).paths
    assert "tests/test_of_pkg.py" in got
    assert "tests/test_of_lib.py" not in got and "tests/test_of_tmp.py" not in got


def test_a_dotted_import_of_a_scanning_helper_is_followed(project):
    _write(project, "tests/dot_support.py", HEAD + 'def f():\n    (ROOT / "pkg").EVERY\n')
    text = "import tests.dot_support\ndef test_a():\n    tests.dot_support.f()\n"
    _write(project, "tests/test_dotted.py", text)
    assert "tests/test_dotted.py" in GD.tier(Config(), project, changed=["pkg/mod.py"]).paths


def test_two_helpers_of_one_name_keep_their_own_scans(project):
    for home, top in (("a", "pkg"), ("b", "lib")):
        _write(
            project,
            f"tests/{home}/common.py",
            "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n"
            f'def files_{home}():\n    return list((ROOT / "{top}").EVERY)\n',
        )
        text = f"from common import files_{home}\ndef test_a():\n    assert files_{home}()\n"
        _write(project, f"tests/{home}/test_{home}.py", text)
    pkg = GD.tier(Config(), project, changed=["pkg/mod.py"]).paths
    lib = GD.tier(Config(), project, changed=["lib/mod.py"]).paths
    assert "tests/a/test_a.py" in pkg and "tests/b/test_b.py" not in pkg
    assert "tests/b/test_b.py" in lib and "tests/a/test_a.py" not in lib


def test_a_single_file_module_at_the_root_is_no_package(project):
    _write(project, "rootmod.py", "")
    for name in ("rootmod", "pkg"):
        text = f"from pathlib import Path\nimport {name}\ndef test_a():\n"
        text += f"    list(Path({name}.__file__).parent.EVERY)\n"
        _write(project, f"tests/test_of_{name}.py", text)
    got = GD.tier(Config(), project, changed=["other/mod.py"]).paths
    assert "tests/test_of_rootmod.py" in got and "tests/test_of_pkg.py" not in got


@pytest.mark.parametrize("home", ["tests", "tests/support"])
def test_a_helper_outside_the_directories_of_the_tests_is_found(project, home):
    """B0653773d7c: only the directories holding a candidate test were read for helpers."""
    (project / "tests" / "test_scan.py").unlink()  # the one other test is a guard, no candidate
    depth = home.count("/") + 1
    _write(
        project,
        f"{home}/shared_scan.py",
        f"from pathlib import Path\nROOT = Path(__file__).resolve().parents[{depth}]\n"
        'def files():\n    return list((ROOT / "pkg").EVERY)\n',
    )
    text = f"from {home.replace('/', '.')}.shared_scan import files\ndef test_a():\n    files()\n"
    _write(project, "tests/integration/test_x.py", text)
    assert "tests/integration/test_x.py" in GD.tier(Config(), project, changed=["pkg/m.py"]).paths


def test_a_guard_left_out_is_named_in_the_evidence_not_only_counted(project):
    _times(project, {"tests/test_guard.py": 5000.0})
    tier = GD.tier(Config(), project, changed=[]).evidence()
    assert tier["left_out"] == 1 and tier["left_out_tests"][0][0] == "tests/test_guard.py"


def test_ddflows_own_files_wake_no_scanner(project):
    _write(project, "tests/test_scan.py", HEAD + 'def test_a():\n    list(ROOT.rglob("*"))\n')
    got = GD.tier(Config(), project, changed=[".ddflow/events/a.jsonl"])
    assert "tests/test_scan.py" not in got.paths
