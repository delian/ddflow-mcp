"""The declared adapter: a test runner described by data, no code.

The built-in kinds for Go, Cargo, Jest/Vitest and CTest are presets of the same `Spec` an
operator writes into `[test_runner]` for any other runner (a `make check` that prints JUnit XML,
a bespoke harness). A `Spec` says how to recognise the command, narrow it to ids, list ids, lift
its fail-fast and read its failures; what it leaves empty the runner cannot do, and the callers
degrade to partial or unavailable.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...adapters.test_runner import NO_RESULTS, Caps
from .counts import counts_of, last_count_line
from .formats import PASSED_READERS, READERS, Row, json_lines, json_records
from .formats import regex as regex_reader
from .shell import _segments, single_invocation


@dataclass(frozen=True)
class Spec:
    name: str
    match: str = ""
    narrow: str = ""
    collect: str = ""
    unlimited: str = ""
    stops_by_default: bool = False
    stop_pattern: str = ""
    result_format: str = "auto"
    failure_regex: str = ""
    ignore_pattern: str = ""
    pass_regex: str = ""
    failed_exit: int = 1
    id_separator: str = " "
    also_failed: tuple[int, ...] = ()
    json_test: str = "Test"
    json_status: str = "Action"
    json_fail: str = "fail"


#: Built-in kinds. Ids are what the runner prints for a failing test (`TestX`, `crate::mod::t`).
PRESETS: dict[str, Spec] = {
    "go": Spec(
        "go",
        match=r"\bgo\s+test\b",
        narrow="{command} -run '^({ids_regex})$'",
        collect="{command} -list '^({ids_regex})$'",
        stop_pattern=r"-failfast\b(?!=false)",
        unlimited="-failfast=false",
        result_format="go",
        pass_regex=r"^\s*--- PASS: ",
    ),
    "cargo": Spec(
        "cargo",
        match=r"\bcargo\s+(?:nextest\s+run|test)\b",
        narrow="{command} -- {ids}",
        unlimited="--no-fail-fast",
        stops_by_default=True,
        result_format="cargo",
        pass_regex=r"^test \S+ \.\.\. ok\b",
        failed_exit=101,
        also_failed=(100,),  # cargo nextest
    ),
    "jest": Spec(
        "jest",
        match=r"\b(?:jest|vitest)\b",
        narrow="{command} -t '^({ids_regex})$'",
        stop_pattern=r"(?:--bail\b|\s-b\b)",
        result_format="jest",
    ),
    "ctest": Spec(
        "ctest",
        match=r"\bctest\b",
        narrow="{command} -R '^({ids_regex})$'",
        collect="{command} -N -R '^({ids_regex})$'",
        stop_pattern=r"--stop-on-failure\b",
        result_format="ctest",
        pass_regex=r"^\s*\d+/\d+ Test\s+#\d+: .*Passed",
        failed_exit=8,
    ),
}


#: `ctest -N` lists `Test #1: Math.Add`; Go's `-list` ends with `ok  pkg  0.01s`.
_CTEST_LISTED = re.compile(r"^\s*Test\s+#\d+:\s+(.+)$", re.M)
#: Signs, beyond a summary count, that a test ran: junit cases, go/json statuses, `ok` lines and
#: ctest / TAP / cargo result lines.
_ACTIVITY = re.compile(
    r"<testcase\b|^\s*(?:ok|PASS)\b(?!.*no tests to run)|\b[1-9]\d*% tests passed\b"
    r"|^\s*(?:not )?ok\s+\d+|^test \S+ \.\.\. |#\d+: .*(?:Passed|Failed)",
    re.M,
)


#: A go text status of one test, and the warning go prints (on its own line) when none matched.
_TEST_LINE = re.compile(r"^\s*--- (?:PASS|FAIL): ", re.M)
_NO_TESTS = re.compile(r"\bno tests (?:to run|were found)\b", re.I)


def _test_records(text: str) -> bool:
    """Whether ``text`` holds a JSON status record of one test (``Test`` and ``Action``)."""
    return any(r.get("Action") in ("pass", "fail", "run") for r in json_records(text, "Test"))


_LISTING_NOISE = re.compile(r"(?:(?:ok|FAIL|---|Test project|Total Tests)\b|\?)")


def _sub(template: str, command: str, ids: Sequence[str], sep: str = " ") -> str:
    """``template`` with ``{command}``, ``{ids}`` (each quoted, or the ``sep``-joined list as one
    word) and ``{ids_regex}`` (regex-escaped, and escaped for the single quotes the templates put
    around it)."""
    words = " ".join(shlex.quote(i) for i in ids) if sep == " " else shlex.quote(sep.join(ids))
    regexed = "|".join(re.escape(i) for i in ids).replace("'", "'\\''")
    return (
        template.replace("{command}", command)
        .replace("{ids_regex}", regexed)
        .replace("{ids}", words)
    )


def _separator_at(command: str) -> int:
    """The index of the first whitespace-preceded bare `--` word of ``command`` outside quotes,
    else -1 (a quoted ` -- ` is an argument's text, not the option terminator)."""
    quote = ""
    skip = False
    for i, ch in enumerate(command):
        if skip:  # the character after a backslash (outside single quotes) is literal
            skip = False
        elif ch == "\\" and quote != "'":
            skip = True
        elif quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif (
            ch.isspace()
            and command.startswith("--", i + 1)
            and command[i + 3 : i + 4] in ("", " ", "\t")
        ):
            return i
    return -1


def _with_option(command: str, option: str) -> str:
    """``command`` with ``option`` appended; before a bare ` -- ` separator when there is one (an
    option after it goes to the test binary, not to the runner)."""
    at = _separator_at(command)
    return f"{command[:at]} {option}{command[at:]}" if at >= 0 else f"{command} {option}"


class DeclaredRunner:
    """A runner described by a `Spec`."""

    def __init__(self, spec: Spec) -> None:
        self.spec = spec
        self.name = spec.name
        regex = spec.result_format == "regex" or (
            spec.result_format == "auto" and bool(spec.failure_regex)
        )
        reader = READERS.get(spec.result_format)
        if spec.result_format == "json-lines":
            reader = json_lines(spec.json_test, spec.json_status, spec.json_fail)
        self._reader: Callable[[str], list[Row]] | None = (
            regex_reader(spec.failure_regex) if regex else reader
        )
        self.caps = Caps(
            can_narrow_by_id=bool(spec.narrow),
            can_list_ids=bool(spec.collect),
            can_lift_fail_fast=bool(spec.unlimited),
            reports_per_test=self._reader is not None,
        )

    def _re(self, pattern: str, command: str) -> bool:
        try:
            return bool(pattern) and re.search(pattern, command) is not None
        except re.error:
            return False

    def recognizes(self, command: str) -> bool:
        return self._re(self.spec.match, command)

    def _templated(self, template: str, command: str, ids: Sequence[str]) -> str:
        """``template`` filled in for ``command`` and ``ids``; "" without a template or ids, or
        when the command takes no appended argument (it goes at the END of one invocation, not
        before a pipe)."""
        if not template or not ids or not self.appendable(command):
            return ""
        return _sub(template, command, ids, self.spec.id_separator)

    def narrow(self, command: str, ids: Sequence[str], root: Path) -> str:
        return self._templated(self.spec.narrow, command, ids)

    def _stops(self, command: str, by_default: bool) -> bool:
        """Whether any invocation of ``command`` matches the stop pattern, or (``by_default``)
        runs a runner that stops at the first failure unless told not to; unreadable: cannot
        tell, so it stops."""
        try:
            invocations = [s for s in _segments(command) if s]
        except ValueError:
            return True
        spec = self.spec
        for words in invocations:
            if self._re(spec.stop_pattern, shlex.join(words)):
                return True
            if (
                by_default
                and spec.stops_by_default
                and not (spec.unlimited and spec.unlimited in words)
            ):
                return True
        return False

    def stops_early(self, command: str) -> bool:
        return self._stops(command, by_default=True)

    def stops_explicitly(self, command: str) -> bool:
        return self._stops(command, by_default=False)

    def appendable(self, command: str) -> bool:
        return single_invocation(command) is not None and self.recognizes(command)

    def lift_fail_fast(
        self, command: str, env: Mapping[str, str]
    ) -> tuple[str, dict[str, str]] | None:
        if not self.spec.unlimited:
            return None if self.stops_early(command) else (command, dict(env))
        if single_invocation(command, allow_separator=True) is None or not self.recognizes(command):
            return None  # the argument would not reach the runner
        return _with_option(command, self.spec.unlimited), dict(env)

    def hides_paths(self, command: str, env: Mapping[str, str], root: Path) -> bool:
        options = " ".join(str(v) for v in env.values())
        return self._re(self.spec.ignore_pattern, command) or self._re(
            self.spec.ignore_pattern, options
        )

    def counts(self, text: str) -> dict[str, int]:
        found = counts_of(last_count_line(text))
        if found:
            return found
        out: dict[str, int] = {}
        if self.spec.pass_regex:
            try:
                rx = re.compile(self.spec.pass_regex)
            except re.error:
                rx = None
            n = sum(1 for ln in text.splitlines() if rx and rx.search(ln))
            if n:
                out["passed"] = n
        bad = [r for r in self.failures(text) if r["kind"] == "FAILED"]
        err = [r for r in self.failures(text) if r["kind"] == "ERROR"]
        if bad:
            out["failed"] = len({r["id"] for r in bad})
        if err:
            out["error"] = len({r["id"] for r in err})
        return out

    def tests_failed(self, evidence: Mapping[str, object]) -> bool:
        return evidence.get("exit") in (self.spec.failed_exit, *self.spec.also_failed)

    def failures(self, text: str) -> list[dict[str, str]]:
        return self._reader(text) if self._reader else []

    def report_env(self, env: Mapping[str, str], path: Path) -> dict[str, str]:
        return {}  # its output is what there is

    def unpassed(self, text: str, report: str, ids: Sequence[str]) -> dict[str, str]:
        read = PASSED_READERS.get(self.spec.result_format)
        failed = {row["id"] for row in self.failures(text)}
        passed = set(read(text)) - failed if read else set()
        other = "not run" if read else NO_RESULTS
        return {i: "failed" if i in failed else other for i in ids if i not in passed}

    def ran_nothing(self, text: str) -> bool:
        """True when ``text`` shows no test ran: counts that sum to zero, or no sign of a test in
        the format the runner reads (a junit `<testcase>`, a go/json-lines record, an `ok` line)."""
        found = counts_of(last_count_line(text))
        if found:
            return sum(found.values()) == 0
        if self.spec.result_format == "json-lines":
            return not json_records(text, self.spec.json_test)
        if _test_records(text) or _TEST_LINE.search(text):
            return False  # a status of a TEST: a package-level one says nothing
        if _NO_TESTS.search(text):
            return True  # `testing: warning: no tests to run` then a package-level PASS / ok
        return not _ACTIVITY.search(text) and not self.counts(text)

    def unfiltered(self, command: str) -> str:
        return command

    def probe_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        return self.narrow(command, ids, root)

    def collect_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        return self._templated(self.spec.collect, command, ids)

    def listed_ids(self, output: str) -> set[str]:
        named = {m[1].strip() for m in _CTEST_LISTED.finditer(output)}
        if named:
            return named
        return {
            ln.strip()
            for ln in output.splitlines()
            if ln.strip() and not _LISTING_NOISE.match(ln.strip())
        }

    def file_of(self, test_id: str) -> str:
        return test_id

    def needs_listing(self, test_id: str) -> bool:
        # no file layout is known, so only a listing can prove an id absent: where the project
        # declared one (a `collect_command`, or a preset's); else the run itself decides
        return bool(self.spec.collect)

    def listing_is_exhaustive(self) -> bool:
        return True  # a finished listing that names nothing asked for means it is not there

    def locate(self, root: Path, test_id: str) -> str:
        return test_id  # no file layout is known: the run says whether it exists

    def names(self, failed: str, wanted: str) -> bool:
        return failed == wanted or failed.startswith((f"{wanted}/", f"{wanted}::", f"{wanted}."))

    def loosen(self, asked: Sequence[str]) -> list[str]:
        return list(asked)

    def not_found(self, evidence: Mapping[str, object]) -> bool:
        return False


def _overrides(section: Any, kind: str, base: Spec, text: dict[str, str]) -> dict[str, Any]:
    """The fields ``section`` sets over the preset ``base`` (``text``: its text knobs by field)."""
    over: dict[str, Any] = {k: v for k, v in text.items() if v}
    if section.failed_exit:  # 0: the kind's own (1 for most, 101 for cargo, 8 for ctest)
        over["failed_exit"] = section.failed_exit
    if section.id_separator != " ":
        over["id_separator"] = section.id_separator
    if section.stops_by_default:  # a preset's own True cannot be turned off: use kind = "custom"
        over["stops_by_default"] = True
    fmt = section.result_format
    if fmt != "auto":
        over["result_format"] = fmt
    elif section.failure_regex and base.result_format == "auto":
        over["result_format"] = "regex"
    elif kind == "junit" and base.result_format == "auto":
        over["result_format"] = "junit-xml"
    return over


def section_of(cfg: object) -> Any:
    """The `[test_runner]` section of ``cfg``, None for no config or a stand-in without one."""
    try:
        section = cfg.test_runner  # type: ignore[attr-defined]
    except AttributeError:
        return None
    return section


def from_config(cfg: object) -> Spec | None:
    """The `Spec` ``[test_runner]`` declares for 'junit' / 'custom', or the preset of a built-in
    kind with its overrides; None for 'auto' and 'pytest'."""
    section = section_of(cfg)
    if section is None:
        return None
    kind = section.kind
    base = PRESETS.get(kind) or (Spec(kind) if kind in ("junit", "custom") else None)
    if base is None:
        return None
    text = {
        "match": section.match,
        "narrow": section.narrow_command,
        "collect": section.collect_command,
        "unlimited": section.unlimited_failures,
        "stop_pattern": section.stop_pattern,
        "failure_regex": section.failure_regex,
        "ignore_pattern": section.ignore_pattern,
        "pass_regex": section.pass_regex,
        "json_test": section.json_test_field,
        "json_status": section.json_status_field,
        "json_fail": section.json_fail_value,
    }
    return replace(base, **_overrides(section, kind, base, text))
