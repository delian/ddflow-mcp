"""A new test file may not install its own ddflow project (TS-project-builder-ratchet).

`init`, `adopt` and `setup` are the slowest steps most tests take, and almost none of them is
about installing. `_templates.installed_project` builds such a project once per xdist worker
and copies it per test. The files that still do it themselves are the baseline in
`project_builder_baseline.toml`, which only shrinks. A new file ABOUT installing, which has to
run the verb itself, lists itself there under `[about_installing]` with the reason.

The count reads the source: a literal verb given to a CLI runner (`run_cli(repo, "init")`),
to `run_setup`/`run_cli_each`, or in a literal ddflow command line (a list, or the string a
command-running call is given). What a comparison or an `assert*` call holds is data. A verb that arrives through
a variable, or a call of the Python function behind the verb, is not seen.

GOVERNS: tests/**
"""

from __future__ import annotations

import ast
import re
import tomllib
import unittest
import unittest.mock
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
#: The calls, besides the runner helpers, that run a command line given as one string (or split
#: it into one). Any other call's string is just text.
_COMMANDS = frozenset(
    {
        "system", "popen", "Popen", "call", "check_call", "check_output", "getoutput",
        "getstatusoutput", "split",
    }
)  # fmt: skip
#: `unittest`'s and `mock`'s own assertion methods, by their exact names: any other name that
#: starts with "assert" runs what it is given.
_ASSERTS = frozenset(
    name
    for held in (unittest.TestCase, unittest.mock.AsyncMock)
    for name in dir(held)
    if name.startswith("assert")
)
#: The keywords that name a command line (`subprocess.run(args=...)`, `getoutput(cmd=...)`).
_COMMAND_KEYWORDS = frozenset({"args", "cmd", "command"})


def _text(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


#: The words in a helper's name that say it runs the CLI (`run_cli`, `_ddflow`, `_cli_ok`).
_RUNNERS = frozenset({"run", "cli", "ddflow"})
#: ddflow's global options that take a value, which therefore is not the verb.
_VALUED = frozenset({"--repo", "--agent"})


def _word(node: ast.AST) -> str | None:
    """A command line's word as the source gives it: `bin / "ddflow"`, also inside `str()`,
    names ddflow."""
    if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "str" and node.args:
        node = node.args[0]
    if isinstance(node, ast.BinOp):
        node = node.right
    return _text(node)


def _runs_ddflow(name: str) -> bool:
    words = set(name.split("_"))
    return "git" not in words and (bool(words & _RUNNERS) or name == "_ok")


def _is_mock_call(call: ast.Call) -> bool:
    """`mock.call(...)` records an expected call; only `subprocess.call` runs one."""
    f = call.func
    return (
        isinstance(f, ast.Attribute) and f.attr == "call" and getattr(f.value, "id", "") == "mock"
    )


def _verb(words: list[str | None]) -> str | None:
    """The command word of a ddflow command line (`ddflow` first or after `-m`), or of
    `main`'s argv (`--repo X ...`); None for any other list. A word not known from the
    source is None."""
    for at, word in enumerate(words):
        program = (word or "").rsplit("/", 1)[-1] == "ddflow"
        if (program and (at == 0 or words[at - 1] == "-m")) or (at == 0 and word == "--repo"):
            break
    else:
        return None
    rest = iter(words[at if word == "--repo" else at + 1 :])
    for word in rest:
        if word in _VALUED:
            next(rest, None)
        elif word is None or not word.startswith("-"):
            return word
    return None


class _Shell:
    """Splits a shell text into commands of words, as a POSIX shell reads it: quotes removed,
    a redirection and its target left out, a comment dropped. Nothing is expanded."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = [[]]
        self.word: str | None = None
        self.redirected = False  #: the next word is where output goes, not a word of the command

    def add(self, text: str) -> None:
        self.word = (self.word or "") + text

    def end_word(self) -> None:
        if self.word is not None and not self.redirected:
            self.commands[-1].append(self.word)
        if self.word is not None:
            self.redirected = False
        self.word = None

    def end_command(self) -> None:
        self.end_word()
        self.redirected = False
        self.commands.append([])

    def redirect(self) -> None:
        if self.word is not None and self.word.isdigit():
            self.word = None  # `2>`: the number names the stream
        self.end_word()
        self.redirected = True


#: One piece of shell text: a quoted run, an escaped character, a comment at a word's start, a
#: redirection, a command separator, blank space, an unterminated quote, or plain characters.
_PIECE = re.compile(
    r"""'(?P<single>[^']*)'|"(?P<double>(?:\\.|[^"\\])*)"|\\(?P<escaped>.)"""
    r"""|(?<![^\s;|&()])(?P<comment>#[^\n]*)|(?P<redirect>[<>]+[&|]?)|(?P<end>[\n;|&()])"""
    r"""|(?P<blank>[ \t\r]+)|(?P<open>["'])|(?P<plain>[^\s'"\\;|&()<>]+|.)""",
    re.S,
)


def _commands(text: str) -> list[list[str]]:
    """The commands of a shell text; none when a quote is left open (the shell runs nothing)."""
    shell = _Shell()
    for piece in _PIECE.finditer(text):
        kind = piece.lastgroup
        value = piece[kind or 0]
        if kind == "open":
            return []
        if kind == "double":
            shell.add(re.sub(r'\\([\\"$`])', r"\1", value))
        elif kind in ("single", "escaped", "plain"):
            shell.add(value)
        elif kind == "redirect":
            shell.redirect()
        elif kind == "end":
            shell.end_command()
        elif kind == "blank":
            shell.end_word()
    shell.end_word()
    return shell.commands


def _call_installs(call: ast.Call, name: str) -> bool:
    if name in _EACH:
        return any(
            isinstance(n, ast.List | ast.Tuple) and n.elts and _text(n.elts[0]) in _VERBS
            for arg in call.args
            for n in ast.walk(arg)
        )
    # A whole command line as one string: the first argument of a call that runs or splits one,
    # or what is split. Later arguments are values, not command lines.
    lines = []
    if name in _COMMANDS or _runs_ddflow(name):
        lines = [*call.args[:1], *(k.value for k in call.keywords if k.arg in _COMMAND_KEYWORDS)]
    if name == "split" and isinstance(call.func, ast.Attribute):
        lines.append(call.func.value)
    texts = [t for line in lines if (t := _text(line)) and "ddflow" in t]  # else not ours
    if any(_verb(c) in _VERBS for t in texts for c in _commands(t)):
        return True
    # The verb follows the repository: `run_cli(repo, "init")`.
    return _runs_ddflow(name) and len(call.args) > 1 and _text(call.args[1]) in _VERBS


def installs(source: str) -> bool:
    """Does this source install a ddflow project itself?"""
    # Each node with whether it is compared data: a literal there is what a test expects,
    # not a command it runs. A call there still runs.
    pending: list[tuple[ast.AST, bool]] = [(ast.parse(source), False)]
    while pending:
        node, data = pending.pop()
        if isinstance(node, ast.Compare):
            data = True
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            asserting = name in _ASSERTS
            split_as_data = data and name == "split"
            if not (asserting or split_as_data or _is_mock_call(node)) and _call_installs(
                node, name
            ):
                return True
            # A call inside compared data (`sorted`) leaves it data; a command's words run.
            runs = _runs_ddflow(name) or (name in _COMMANDS and not _is_mock_call(node))
            data = asserting or _is_mock_call(node) or (data and not runs)
        elif isinstance(node, ast.List | ast.Tuple) and not data:
            if _verb([_word(e) for e in node.elts]) in _VERBS:
                return True
        pending.extend((child, data) for child in ast.iter_child_nodes(node))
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
        'subprocess.run([bin / "ddflow", "init"], cwd=repo)',
        'subprocess.run(shlex.split("ddflow init"), cwd=repo)',
        'subprocess.call("ddflow init", shell=True)',
        'subprocess.run("python -m ddflow init", shell=True)',
        'subprocess.run("/usr/bin/ddflow init", shell=True)',
        'os.system("./ddflow init")',
        'assert run_cli(repo, "init")[0] == 0',
        'assert subprocess.run(["ddflow", "init"]).returncode == 0',
        'self.assertEqual(run_cli(repo, "adopt")[0], 0)',
        'self.assertEqual(subprocess.call(["ddflow", "init"]), 0)',
        'subprocess.run(args="ddflow init", shell=True)',
        'subprocess.getstatusoutput(cmd="ddflow init")',
        'os.system("echo ok\\nddflow init")',
        'os.system("dd" "flow in" "it")',
        "os.system('ddflow \"in\"it')",
        "os.system('ddflow in\"it\"')",
        'os.system(">log ddflow init")',
        'os.system("2>err ddflow init")',
        'os.system("ddflow init >&2")',
        'assert_called_run = subprocess.run\nassert_called_run(["ddflow", "init"])',
        'assertRun = subprocess.run\nassertRun(["ddflow", "init"])',
        'subprocess.getstatusoutput("ddflow init")',
        'subprocess.run("cd project && ddflow init", shell=True)',
        'subprocess.run("true; ddflow adopt | tee log", shell=True)',
        "subprocess.run('ddflow \"init\"', shell=True)",
        'subprocess.run(["ddflow", "in" "it"])',
        'assert_run = subprocess.run\nassert_run(["ddflow", "init"])',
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
        'say(repo, "ddflow init")',
        're.compile("ddflow init")',
        'subprocess.run("echo ddflow init", shell=True)',
        "subprocess.run('git commit -m \"x && ddflow init\"', shell=True)",
        'runner.assert_called_with(["ddflow", "init"])',
        'os.system("echo > ddflow init")',
        "os.system(\"echo 'ok\\nddflow init'\")",
        'os.system("echo \' ; ddflow init")',
        'os.system("true  # ; ddflow init")',
        "subprocess.run('echo \"|\" ddflow init', shell=True)",
        'subprocess.run(["echo", ";", "ddflow", "init"])',
        'runner.assert_has_calls([mock.call("ddflow init")])',
        'expected = [mock.call(["ddflow", "init"], cwd=repo)]',
        'path.write_text("ddflow init")',
        'self.assertEqual("ddflow init", output)',
        'self.assertEqual(sorted(SEEN), sorted([("ddflow", "init")]))',
        'expect("run ddflow init first")',
        'subprocess.run(["echo", "ddflow", "init"])',
        'self.assertIn(("ddflow", "init"), COMMANDS)',
        'assert [("ddflow", "init")] == COMMANDS',
        'assert "ddflow init".split() == ["ddflow", "init"]',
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
