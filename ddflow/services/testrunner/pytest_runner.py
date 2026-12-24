"""The pytest adapter of the `TestRunner` port.

Everything ddflow knew about pytest sits here: how a command is recognised through its launcher
(`pytest`, `python -m pytest`, `uv|poetry|pipenv|pdm|hatch|rye run [python -m] pytest`), which
options stop at the first failure (`-x`, `-qx`, `--exitfirst`, the last `--maxfail`, an inline
`PYTEST_ADDOPTS`), how a command is narrowed to node ids, where pytest reads options a command
line does not show, and the exit code of a node id the tree does not have. Behaviour is the one
the proof, the member probe and the gate baseline had when it lived in `services.testselect`
and `red_proof`; `testselect` keeps thin facades over it.
"""

from __future__ import annotations

import itertools
import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from ...adapters.test_runner import NO_RESULTS, Caps
from .counts import counts_of, last_count_line
from .formats import PASSED, junit_cases
from .pyproject import declares_xdist, runs_pytest_serially, uses_pytest
from .pytest_failures import pytest_failures
from .shell import _segments, single_invocation
from .testfiles import is_test_file


def _pytest_id(test_id: str) -> bool:
    """A node id: its path part has a `/` or a `.` (Rust's `crate::mod::test` has neither)."""
    return "::" in test_id and re.search(r"[./]", test_id.split("::", maxsplit=1)[0]) is not None


def is_pytest_word(word: str) -> bool:
    """Whether ``word`` is the pytest executable (`pytest`, `py.test`, by file name)."""
    return PurePosixPath(word).name in ("pytest", "py.test")


def pytest_at(tokens: list[str]) -> int:
    """The index of the token that runs pytest (`pytest`, `py.test`, by file name), else -1."""
    return next((i for i, t in enumerate(tokens) if is_pytest_word(t)), -1)


def runs_pytest(command: str) -> bool:
    """Whether the command ITSELF names pytest (`run_command` would otherwise synthesize
    ``pytest -q`` for a pytest project whose command is ``make test``)."""
    try:
        return pytest_at(shlex.split(command)) >= 0
    except ValueError:
        return False


#: Short pytest options that take the rest of their token (or the next word) as a value:
#: `-rx` is a summary selector, not `-x`.
_VALUE_SHORT = frozenset("rkmnpcoW")


def _short_cluster_exits_first(token: str) -> bool:
    """Whether the short-option cluster ``token`` (`-qx`) holds `x` before a value option."""
    if not token.startswith("-") or token.startswith("--"):
        return False
    for ch in token[1:]:
        if ch == "x":
            return True
        if ch in _VALUE_SHORT:
            return False
    return False


def _inline_addopts(tokens: list[str]) -> list[str]:
    """``tokens`` with the options of an inline `PYTEST_ADDOPTS=...` (also after `env`) spliced in
    where it stands: pytest reads them as if written there."""
    out: list[str] = []
    for token in tokens:
        out.append(token)
        if token.startswith("PYTEST_ADDOPTS="):
            out.extend(shlex.split(token.partition("=")[2]))
    return out


def _maxfail_stops(tokens: list[str], i: int) -> bool:
    """Whether the `--maxfail` at ``tokens[i]`` sets a limit: zero in any spelling is none."""
    token = tokens[i]
    value = (
        token.partition("=")[2] if "=" in token else (tokens[i + 1] if i + 1 < len(tokens) else "")
    )
    try:
        return int(value.strip()) != 0
    except ValueError:
        return True  # a missing or unreadable limit


_REDIRECT = re.compile(
    r"(?:\d*(?:<<?|>>?|<>|>\|)&?|&>>?)"
)  # an operator word; its target is the next
_SELF_CONTAINED = re.compile(r"\d*[<>]&\d+-?")  # `2>&1`: no target word follows
_REDIRECT_AND_TARGET = re.compile(r"\d*(?:<<?|>>?)&?[^<>&\s]+")  # `2>log`, `>&2`


def _without_redirections(tokens: list[str]) -> list[str]:
    """``tokens`` minus the redirections (`> file`, `2>&1`, `< in`): a target is a file name or a
    descriptor, not an option that could take a `-x` back."""
    kept: list[str] = []
    skip = False
    for t in tokens:
        if skip:
            skip = False
        elif _SELF_CONTAINED.fullmatch(t) or _REDIRECT_AND_TARGET.fullmatch(t):
            continue  # `2>&1`, `2>log`: the target is part of the word
        elif _REDIRECT.fullmatch(t):
            skip = True  # the next word is this redirection's target
        else:
            kept.append(t)
    return kept


def _stops_early(tokens: list[str]) -> bool:
    """One invocation's last word on stopping at the first failure; the options of an inline
    `PYTEST_ADDOPTS=...` count as written."""
    stops = False
    tokens = _inline_addopts(_without_redirections(tokens))
    for i, t in enumerate(tokens):
        if t == "--exitfirst" or _short_cluster_exits_first(t):
            stops = True
        elif t.startswith("--maxfail"):
            stops = _maxfail_stops(tokens, i)
    return stops


#: Launcher options that take the next word as their value (`uv run --with pytest-xdist pytest`).
_LAUNCH_VALUES = frozenset(
    {"--with", "--python", "-p", "--extra", "--group", "--directory", "--project", "-C", "-W", "-X"}
)
#: Package-manager launchers whose `run` hands its arguments on, and Python itself.
_RUNNERS = frozenset({"uv", "poetry", "pipenv", "pdm", "hatch", "rye"})  # not uvx: `uvx <tool>`


#: Launcher options known to take no value. Any other option may take the next word as one, which
#: would shift what is read as the program: it is not skipped, and the command is not appendable.
_LAUNCH_FLAGS = frozenset(
    {"-q", "--quiet", "-v", "--verbose", "--no-project", "--frozen", "--locked", "--offline",
     "--no-sync", "--isolated", "--no-dev", "-u", "-B", "-O", "-E", "-s", "-S", "-I", "-P", "-b"}
)  # fmt: skip


def _skip_options(words: list[str], i: int) -> int:
    """The index of the first word from ``i`` that is no option or option value. A ValueError for
    an option this reading does not know (it may take a value)."""
    while i < len(words) and words[i].startswith("-") and words[i] != "-m":
        if words[i] in _LAUNCH_VALUES:
            i += 2
        elif words[i] in _LAUNCH_FLAGS:
            i += 1
        else:
            raise ValueError(f"unknown launcher option {words[i]!r}")
    return i


def _is_python(word: str) -> bool:
    name = PurePosixPath(word).name
    return name in ("python", "python3") or re.fullmatch(r"python3\.\d+", name) is not None


def _after_python(words: list[str], i: int) -> bool:
    """``words[i:]`` is `python [options] -m pytest ...`."""
    i = _skip_options(words, i)
    return i + 1 < len(words) and words[i] == "-m" and is_pytest_word(words[i + 1])


def _passes_arguments(words: list[str]) -> bool:
    """Whether ``words`` run pytest only through programs known to hand arguments on, in an order
    that is known to work: `[VAR=x] pytest`, `[VAR=x] python [options] -m pytest`, or
    `[VAR=x] <runner> [options] run [options] (pytest | python [options] -m pytest)` where the
    runner is uv, poetry, pipenv, pdm, hatch or rye (`uvx <tool>` has no `run` and is not accepted).
    Anything else may take an appended option."""
    try:
        return _walk_launchers(words)
    except ValueError:
        return False


def _walk_launchers(words: list[str]) -> bool:
    i = 0
    while i < len(words) and re.fullmatch(r"[A-Za-z_]\w*=.*", words[i]):
        i += 1
    if i >= len(words):
        return False
    first = words[i]
    if is_pytest_word(first):
        return True
    if _is_python(first):
        return _after_python(words, i + 1)
    if PurePosixPath(first).name not in _RUNNERS:
        return False
    i = _skip_options(words, i + 1)
    if i >= len(words) or words[i] != "run":
        return False
    i = _skip_options(words, i + 1)
    if i >= len(words):
        return False
    if is_pytest_word(words[i]):
        return True
    return _is_python(words[i]) and _after_python(words, i + 1)


def fail_fast(command: str) -> bool:
    """Whether a test command stops at its first failure: `-x`, a cluster holding it (`-qx`) or
    `--exitfirst` turn it on, `--maxfail N` sets the limit (zero is unlimited); as in pytest the
    LAST of these wins within one invocation (`-x --maxfail=0` runs on, `--maxfail=0 -x` stops).
    In a command of several invocations (`a && b`) any one that stops early counts: the others
    may never run."""
    try:
        return any(_stops_early(segment) for segment in _segments(command))
    except ValueError:
        return True  # cannot tell: do not read a missing failure line as a pass


def run_command(configured: str, tests: list[str], root: Path) -> str:
    """A command that runs ``tests`` the way the project runs its suite, in parallel.

    Built from the configured unit_tests command when it runs pytest: its runner prefix
    (`uv run pytest`) and its options (`--timeout=420`, `-n 48`) are kept, the path
    arguments are replaced by the selected files. `-n {workers}` is added when the command
    chose no worker count and the project declares pytest-xdist. "" when the project
    does not run pytest: the files are the answer then.

    An entry may be a test FILE or a pytest NODE ID (`tests/x.py::test_y`), so callers
    that name one test (`bug fixed --regression-test`, B-bugfix-verified) can run it
    through the project's own runner prefix rather than a second command.
    """
    py_tests = [t for t in tests if t.endswith(".py") or _pytest_id(t)]
    if not py_tests:
        return ""
    try:
        tokens = shlex.split(configured) if configured.strip() else []
    except ValueError:
        return ""  # a command that cannot be read is not rebuilt as a default one
    at = pytest_at(tokens)
    if at >= 0:
        cmd = [*tokens[: at + 1], *_without_test_locations(tokens[at + 1 :], root)]
    elif uses_pytest(root):
        cmd = ["pytest", "-q"]
    else:
        return ""
    if runs_pytest_serially(shlex.join(cmd)) and declares_xdist(root):
        cmd += ["-n", "{workers}"]
    if all("::" in t for t in py_tests):
        # A run made only of NAMED tests (node ids): the suite's marker filter (`-m 'not slow'` in
        # addopts) must not deselect it, or a slow regression test runs nothing (Bc332daa185).
        cmd += ["-m", ""]
    # `{workers}` is the run-time worker count (services/workers.py); join would quote it.
    return shlex.join([*cmd, *py_tests]).replace("'{workers}'", "{workers}")


#: pytest options whose value is the NEXT token. A value is never a test location, even
#: when it names a directory (`--rootdir tests`).
_VALUE_FLAGS = frozenset(
    {"-c", "-p", "-k", "-m", "-o", "-W", "-n", "--rootdir", "--confcutdir", "--basetemp",
     "--tb", "--capture", "--import-mode", "--override-ini", "--color", "--html", "--config-file",
     "--junit-prefix", "--cache-dir", "--log-file", "--log-cli-level", "--log-format", "--reruns",
     "--timeout-method", "--durations-min", "--max-worker-restart",
     "--ignore", "--ignore-glob", "--deselect", "--timeout", "--maxfail", "--numprocesses",
     "--dist", "--durations", "--junitxml", "--cov", "--cov-report", "--log-level"}
)  # fmt: skip


def _without_test_locations(args: list[str], root: Path) -> list[str]:
    """``args`` minus the TEST LOCATIONS it names (`tests/`, `tests/test_x.py`,
    `tests/test_x.py::test_y`), so the selected files replace them. Everything else is
    kept -- an option's value above all, even one naming a file (`-c pytest.ini`). A test file
    ``root`` lacks is a location too: a command narrowed on a branch names files the base has
    not, and pytest aborts over one (B-baseline-branch-only-test-no-tests-ran)."""
    out: list[str] = []
    for i, t in enumerate(args):
        value_of_flag = i > 0 and args[i - 1] in _VALUE_FLAGS
        location = "::" in t or (root / t).is_dir() or is_test_file(t)
        if t.startswith("-") or value_of_flag or not location:
            out.append(t)
    return out


_IGNORES = re.compile(r"--ignore(?:-glob)?\b")
#: Where pytest reads options a command line does not show.
_CONFIG_FILES = ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")
#: pytest's exit code for "the command line is wrong": a node id the tree does not have.
#: What `--collect-only -q` prints besides ids: `2 tests collected in 0.01s`, `no tests collected`.
_COLLECT_NOISE = re.compile(r"\s*(?:\d+|no) tests? (?:collected|deselected)")
_USAGE_ERROR = "4"
#: and for "tests ran and some failed".
_TESTS_FAILED = 1


def _without_deselect(command: str) -> str:
    """``command`` minus `--deselect` options: a test named as a victim must run, and a
    deselected one would pass vacuously."""
    kept: list[str] = []
    skip = False
    for word in shlex.split(command):
        if skip:
            skip = False
        elif word == "--deselect":
            skip = True
        elif not word.startswith("--deselect="):
            kept.append(word)
    return shlex.join(kept)


def _junit_name(test_id: str) -> tuple[str, str, str]:
    """``(module, classname, name)`` as pytest's junit report spells a node id: the file's dotted
    path, that plus the test classes, and the function with its parameters."""
    head, bracket, params = test_id.partition("[")
    path, *inner = head.split("::")
    module = path.removesuffix(".py").replace("/", ".")
    name = inner.pop() + bracket + params if inner else ""
    return module, ".".join([module, *inner]), name


class PytestRunner:
    """pytest, read through the project's own command."""

    name = "pytest"
    caps = Caps(
        can_narrow_by_id=True, can_list_ids=True, can_lift_fail_fast=True, reports_per_test=True
    )

    def recognizes(self, command: str) -> bool:
        return runs_pytest(command)

    def narrow(self, command: str, ids: Sequence[str], root: Path) -> str:
        return run_command(command, list(ids), root)

    def stops_early(self, command: str) -> bool:
        return fail_fast(command)

    def stops_explicitly(self, command: str) -> bool:
        return fail_fast(command)  # pytest stops only when asked

    def appendable(self, command: str) -> bool:
        # ONE invocation with an open end nowhere (`single_invocation`: no `a && b`, trailing
        # terminator, bare `--` or unreadable syntax) whose pytest is reached through a known launcher
        words = single_invocation(command)
        return words is not None and _passes_arguments(words)

    def lift_fail_fast(
        self, command: str, env: Mapping[str, str]
    ) -> tuple[str, dict[str, str]] | None:
        # A `-x` in a config file or the environment would leave tests unrun: lifted in the
        # environment, and as an argument too (a wrapper that clears the environment cannot take
        # an argument away, and the last --maxfail wins). The ambient PYTEST_ADDOPTS is whoever
        # runs ddflow's, not the project's suite: left out.
        added = f"{env.get('PYTEST_ADDOPTS', '')} --maxfail=0".strip()
        return f"{command} --maxfail=0", {**env, "PYTEST_ADDOPTS": added}

    def hides_paths(self, command: str, env: Mapping[str, str], root: Path) -> bool:
        texts = [command, env.get("PYTEST_ADDOPTS", "")]
        try:
            words = shlex.split(command)
        except ValueError:
            words = command.split()
        named = [w.split("=", 1)[1] for w in words if w.startswith("--config-file=")]
        named += [b for a, b in itertools.pairwise(words) if a in ("-c", "--config-file")]
        for name in (*named, *_CONFIG_FILES):
            try:
                texts.append((root / name).read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
        return any(_IGNORES.search(t) for t in texts)

    def counts(self, text: str) -> dict[str, int]:
        return counts_of(last_count_line(text))

    def tests_failed(self, evidence: Mapping[str, object]) -> bool:
        return evidence.get("exit") == _TESTS_FAILED

    def failures(self, text: str) -> list[dict[str, str]]:
        return pytest_failures(text)

    def report_env(self, env: Mapping[str, str], path: Path) -> dict[str, str]:
        added = f"{env.get('PYTEST_ADDOPTS', '')} --junitxml={shlex.quote(str(path))}"
        return {"PYTEST_ADDOPTS": added.strip()}

    def unpassed(self, text: str, report: str, ids: Sequence[str]) -> dict[str, str]:
        cases = junit_cases(report)
        cut = bool(self.counts(text).get("deselected"))
        return {i: why for i in ids if (why := self._why_not(cases, cut, i))}

    def _why_not(self, cases: list[tuple[str, str, str]], deselected: bool, test_id: str) -> str:
        if not cases:
            return NO_RESULTS
        module, owner, name = _junit_name(test_id)
        held = [c for c in cases if c[0] == module or c[0].startswith(f"{module}.")]
        # a file that does not load is a case with no class, named by its module
        broken = any(not c and n == module and s == "failed" for c, n, s in cases)
        if broken or any(s == "failed" for _c, _n, s in held):
            return "failed"
        own = [s for c, n, s in held if not name or (c, n) == (owner, name)]
        if not own:
            return "not run"
        # a whole file named: which of its tests failed is not known, so one that was skipped, or
        # deselected (the report does not name those), may be it
        if not name and deselected:
            return "not run"
        return "" if set(own) == {PASSED} else "skipped"

    def ran_nothing(self, text: str) -> bool:
        """True for a summary that says no test ran (`no tests ran`, or counts of zero); pytest
        also exits 5 for it, which the callers read first."""
        text = re.sub(r"\x1b\[[\d;]*m", "", text)  # colour markup of a --color=yes run
        last = next((ln for ln in reversed(text.splitlines()) if ln.strip()), "")
        if re.match(
            r"^\W*no tests ran(?:, \d+ [A-Za-z]+)* in [\d.]+s"
            r"(?:\s+\(\d+:\d{2}:\d{2}\))?\s*=*\s*$",
            last,
        ):  # the whole summary line, not a test's own output
            return True
        found = counts_of(last_count_line(text))
        # deselected and skipped tests did not run: only an executed verdict means pytest ran one
        executed = sum(n for kind, n in found.items() if kind not in ("deselected", "skipped"))
        return bool(found) and executed == 0

    def unfiltered(self, command: str) -> str:
        return f"{command} -m ''"

    def _undeselected(self, command: str, ids: Sequence[str], root: Path) -> str:
        """The command narrowed to ``ids`` with nothing deselected, "" when it cannot be."""
        narrowed = self.narrow(command, ids, root)
        return _without_deselect(narrowed) if narrowed else ""

    def probe_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        undeselected = self._undeselected(command, ids, root)
        if not undeselected:
            return ""
        return f"{undeselected} --rootdir={shlex.quote(str(root))} -m '' -k ''"

    def collect_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        undeselected = self._undeselected(command, ids, root)
        if not undeselected:
            return ""
        # one -q lists the ids; a second turns the list into per-file counts
        words = [
            w for w in shlex.split(undeselected)
            if not re.fullmatch(r"-[qv]+|--quiet|--verbose", w)
        ]  # fmt: skip
        return f"{shlex.join([*words, f'--rootdir={root}'])} --collect-only -q -m '' -k ''"

    def listed_ids(self, output: str) -> set[str]:
        return {
            ln.strip() for ln in output.splitlines() if ln.strip() and not _COLLECT_NOISE.match(ln)
        }

    def file_of(self, test_id: str) -> str:
        return test_id.partition("::")[0]

    def needs_listing(self, test_id: str) -> bool:
        return "[" in test_id  # a parametrised case: only the runner's own listing names it

    def listing_is_exhaustive(self) -> bool:
        return False  # an empty collection may be an import error: it proves nothing

    def locate(self, root: Path, test_id: str) -> str:
        path, _, rest = test_id.partition("::")
        file = root / path
        if not file.is_file():
            return ""
        if not rest:
            return test_id
        name = rest.split("[", 1)[0].rsplit("::", 1)[-1]
        text = file.read_text(encoding="utf-8", errors="replace")
        # a file that no longer loads still fails; one that merely lacks the test must not read
        # as "not found"
        return test_id if re.search(rf"\b{re.escape(name)}\b", text) else path

    def names(self, failed: str, wanted: str) -> bool:
        path = wanted.partition("::")[0]
        if failed == path:
            return True  # the whole file did not load
        if "::" not in wanted:
            return failed.partition("::")[0] == path
        if wanted.startswith(f"{failed}::"):
            return True  # a class-level setup error fails every test below it
        return failed == wanted or failed.startswith((f"{wanted}[", f"{wanted}::"))

    def loosen(self, asked: Sequence[str]) -> list[str]:
        return list(dict.fromkeys(a.split("[", 1)[0] for a in asked))

    def not_found(self, evidence: Mapping[str, object]) -> bool:
        return str(evidence.get("exit")) == _USAGE_ERROR
