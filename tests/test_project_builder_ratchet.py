"""A new test file may not install its own ddflow project (TS-project-builder-ratchet).

`init`, `adopt` and `setup` are the slowest steps most tests take, and almost none of them is
about installing. `_templates.installed_project` builds such a project once per xdist worker
and copies it per test. The files that still do it themselves are the baseline in
`project_builder_baseline.toml`, which only shrinks. A new file ABOUT installing, which has to
run the verb itself, lists itself there under `[about_installing]` with the reason.

The count reads the source: a literal verb given to a CLI runner (`run_cli(repo, "init")`),
to `run_setup`/`run_cli_each`, or in a ddflow command line. A verb that arrives through a
variable, or a call of the Python function behind the verb, is not seen.

GOVERNS: tests/**
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import pytest

GOVERNS = ("tests/**",)
TESTS = Path(__file__).resolve().parent
BASELINE = TESTS / "project_builder_baseline.toml"
#: The shared helper itself: the one place that is meant to install.
HELPER = "tests/_templates.py"


_VERBS = frozenset({"init", "adopt", "setup"})
#: Runs several commands, each a list: a verb opens one of them.
_EACH = frozenset({"run_setup", "run_cli_each"})


def _text(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


#: The words in a helper's name that say it runs the CLI (`run_cli`, `_ddflow`, `_cli_ok`).
_RUNNERS = frozenset({"run", "cli", "ddflow"})
#: ddflow's global options that take a value, which therefore is not the verb.
_VALUED = frozenset({"--repo", "--agent"})


def _word(node: ast.AST) -> str | None:
    """A command line's word as the source gives it: `str(bin / "ddflow")` is "ddflow"."""
    if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "str" and node.args:
        inner = node.args[0]
        if isinstance(inner, ast.BinOp) and _text(inner.right) == "ddflow":
            return "ddflow"
    return _text(node)


def _runs_ddflow(name: str) -> bool:
    words = set(name.split("_"))
    return "git" not in words and (bool(words & _RUNNERS) or name == "_ok")


def _verb(words: list[str | None]) -> str | None:
    """The command word of a ddflow command line, or of `main`'s argv (`--repo X ...`); None
    for any other list. A word not known from the source is None."""
    starts = (
        i for i, w in enumerate(words) if w == "--repo" or (w or "").rsplit("/", 1)[-1] == "ddflow"
    )
    if (at := next(starts, None)) is None:
        return None
    rest = iter(words[at if words[at] == "--repo" else at + 1 :])
    for word in rest:
        if word in _VALUED:
            next(rest, None)
        elif word is None or not word.startswith("-"):
            return word
    return None


def _call_installs(call: ast.Call) -> bool:
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
    if name in _EACH:
        return any(
            isinstance(n, ast.List | ast.Tuple) and n.elts and _text(n.elts[0]) in _VERBS
            for arg in call.args
            for n in ast.walk(arg)
        )
    # A whole command line as one string: a shell command, or one that is split.
    line = _text(f.value) if name == "split" and isinstance(f, ast.Attribute) else None
    if name in ("run", "Popen", "check_call", "check_output", "system") and call.args:
        line = _text(call.args[0])
    words = (line or "").split()
    if words[:1] == ["ddflow"] and _verb(words) in _VERBS:
        return True
    # The verb follows the repository: `run_cli(repo, "init")`.
    return _runs_ddflow(name) and len(call.args) > 1 and _text(call.args[1]) in _VERBS


def installs(source: str) -> bool:
    """Does this source install a ddflow project itself?"""
    if not any(verb in source for verb in _VERBS):
        return False  # most files: not worth parsing
    compared: set[ast.AST] = set()  # data a test compares, not a command it runs
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Compare):
            compared.update((node.left, *node.comparators))
        elif isinstance(node, ast.Call) and _call_installs(node):
            return True
        elif isinstance(node, ast.List | ast.Tuple) and node not in compared:
            if _verb([_word(e) for e in node.elts]) in _VERBS:
                return True
    return False


@pytest.mark.parametrize(
    "source",
    [
        'run_cli(repo, "init")',
        'run_cli(repo, "adopt", "--agent", "claude")',
        '_ddflow(repo, "setup")',
        '_ok(repo, "init")',
        'helpers.run_cli(repo, "init")',
        'run_setup(repo, ["init"], ["task", "add", "T1"])',
        'run_cli_each(repo, [["task", "add", "T1"], ["adopt"]])',
        'subprocess.run([sys.executable, "-m", "ddflow", "init"], cwd=repo)',
        'main(["--repo", str(repo), "init"])',
        "def proj(repo):\n    run_cli(repo, 'init')\n    return repo",
        'subprocess.run("ddflow init", shell=True, cwd=repo)',
        'subprocess.run("ddflow init".split(), cwd=repo)',
        'subprocess.run([str(bin / "ddflow"), "--agent", "a", "adopt"])',
        'argv = ["ddflow", "init"]',
        '_cli_ok(repo, "init")',
    ],
)
def test_installing_is_counted(source):
    assert installs(source)


@pytest.mark.parametrize(
    "source",
    [
        'installed_project(repo, ["adopt"], ["task", "add", "T1"])',
        'subprocess.run(["git", "init", "-q", str(path)], check=True)',
        '_git(repo, "init")',
        'run_git(repo, "init", "-q")',
        'run_cli(repo, "task", "add", "T1", "--title", "init")',
        'VERBS = ("init", "adopt", "setup")',
        'gate(repo, "setup")',
        'client(repo, "setup")',
        'subprocess.run(["ddflow", "task", "add", "T1", "--title", "init"], cwd=repo)',
        'main(["--repo", str(r), "bug", "found", "--summary", "setup"])',
        'assert ("ddflow", "init") in COMMANDS',
        'run_cli(repo, "task", "add", "T1", "--title", "ddflow init")',
        'expect("run ddflow init first")',
        "\"run_cli(repo, 'init')\"",
    ],
)
def test_other_calls_are_not_counted(source):
    assert not installs(source)


def _measured() -> set[str]:
    found = set()
    for path in TESTS.rglob("*.py"):
        name = path.relative_to(TESTS.parent).as_posix()
        if name != HELPER and installs(path.read_text(encoding="utf-8")):
            found.add(name)
    return found


def _problems(measured: set[str], files: list[str], about: dict[str, str]) -> list[str]:
    """Why the tree and the baseline disagree, one line each."""
    listed = set(files) | set(about)
    return (
        [
            f"{name}: installs its own project. Use `_templates.installed_project`; a test "
            f"ABOUT installing lists itself under [about_installing] in {BASELINE.name}."
            for name in sorted(measured - listed)
        ]
        + [f"{name}: no longer installs: delete its line." for name in sorted(listed - measured)]
        + [f"{name}: give the reason." for name, why in sorted(about.items()) if not why.strip()]
    )


@pytest.mark.parametrize(
    ("measured", "files", "about", "said"),
    [
        ({"tests/test_new.py"}, [], {}, "installed_project"),
        (set(), ["tests/test_old.py"], {}, "delete its line"),
        (set(), [], {"tests/test_old.py": "why"}, "delete its line"),
        ({"tests/test_new.py"}, [], {"tests/test_new.py": " "}, "give the reason"),
    ],
)
def test_a_disagreement_is_named(measured, files, about, said):
    (line,) = _problems(measured, files, about)
    assert said in line and ("test_new" in line or "test_old" in line)


def test_agreement_has_nothing_to_say():
    assert not _problems({"tests/a.py", "tests/b.py"}, ["tests/a.py"], {"tests/b.py": "why"})


def test_no_new_test_file_installs_its_own_project():
    held = tomllib.loads(BASELINE.read_text(encoding="utf-8"))
    problems = _problems(_measured(), held["files"], held.get("about_installing", {}))
    assert not problems, "\n".join(problems)
