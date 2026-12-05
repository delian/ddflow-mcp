"""The `[test_runner]` section: which test-runner kind reads the project's test command.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _regex(value: object) -> str:
    """ "" for a pattern `re` can compile (or none), else why not: an unreadable pattern would read
    as "no failures" or "no match", which is worse than a refused config."""
    if not isinstance(value, str):
        return "must be a string"
    try:
        re.compile(value)
    except re.error as err:
        return f"must be a regular expression: {err}"
    return ""


def _regex_with_id(value: object) -> str:
    """`_regex`, and a non-empty pattern must name the failing test in a group `id`."""
    bad = _regex(value)
    if bad or not value or "(?P<id>" in str(value):
        return bad
    return "needs a named group (?P<id>...) for the failing test"


KINDS = ("auto", "pytest", "go", "cargo", "jest", "ctest", "junit", "custom")
FORMATS = ("auto", "go", "cargo", "jest", "ctest", "tap", "junit-xml", "json-lines", "regex")


@declare("test_runner")
@dataclass
class TestRunnerConfig:
    """How ddflow reads and narrows the project's configured ci / unit_tests command (the port is
    `ddflow.adapters.test_runner`). The command itself stays in `[gate.*].command`."""

    __test__ = False  # a config class, not a pytest one

    kind: str = knob(
        "auto",
        doc="The runner kind of the project's test command: 'auto' (default) picks the first built-in kind that recognises the command (pytest, go test, cargo test or nextest, jest or vitest, ctest), 'pytest', 'go', 'cargo', 'jest', 'ctest', 'junit' (any runner that prints or writes JUnit XML: declare `match` and `narrow_command`), or 'custom' (everything declared below). A command no kind recognises has no per-test reading: the promiscuous proof, the member bisect and the scheduled whole-suite run record it unavailable or partial, never a pass.",
        choices=KINDS,
        strictest=(
            "auto",
            "an unknown kind reads like none chosen: the built-in kinds recognise only their own commands",
        ),
    )
    match: str = knob(
        "",
        doc="Regular expression that a command of the 'junit' or 'custom' kind matches (searched in the whole command text, e.g. `\\bmake\\s+check\\b`). Empty: the kind recognises nothing.",
        check=_regex,
    )
    narrow_command: str = knob(
        "",
        doc="Template that narrows the command to named test ids, for 'junit' and 'custom' (and overriding a built-in kind's own): `{command}` is the configured command, `{ids}` the ids joined by spaces, `{ids_regex}` the ids regex-escaped and joined by `|`. Empty: the runner cannot narrow by id, so a proof that needs it is unavailable.",
    )
    collect_command: str = knob(
        "",
        doc="Template of a command that lists, one id per line, the ids a narrowed run would run (`{command}`, `{ids}`, `{ids_regex}` as above). Empty: ids cannot be listed, and a member bisect of a parametrised case stops undecided.",
    )
    unlimited_failures: str = knob(
        "",
        doc="The argument that makes the runner run on after a failure (cargo: `--no-fail-fast`, pytest: `--maxfail=0`), appended by the proof and the member probe. Empty: the runner cannot be made to run on, so a command that stops at its first failure is judged partial.",
    )
    stops_by_default: bool = knob(
        False,
        doc="Whether the runner stops at its first failure unless `unlimited_failures` is on the command (cargo test does; go test and jest do not). It cannot turn a built-in kind's own default off: declare `kind = 'custom'` for that. A command whose runner stops by default and does not carry the argument is read as stopping early.",
    )
    stop_pattern: str = knob(
        "",
        doc="Regular expression that, found in the command text, means it stops at its first failure (`-failfast`, `--bail`, `--stop-on-failure`).",
        check=_regex,
    )
    result_format: str = knob(
        "auto",
        doc="How failing tests are read from the run's output: 'auto' (default: every built-in reading, which each anchor on their own marker lines), a built-in ('go', 'cargo', 'jest', 'ctest', 'tap', 'junit-xml' when the command prints the XML, 'json-lines' for one JSON object per line) or 'regex' (the `failure_regex` below). An output no reading recognises names no failing test: the proof then cannot tolerate or excuse any, and holds.",
        choices=FORMATS,
        strictest=("auto", "an unknown format reads like auto"),
    )
    failure_regex: str = knob(
        "",
        doc="For 'regex': a regular expression matched on each output line, with the named group `id` (the failing test's id) and optionally `why` and `kind` (`ERROR` for an error that is not a failed assertion).",
        check=_regex_with_id,
    )
    ignore_pattern: str = knob(
        "",
        doc="Regular expression that, found in the command text or the environment's options, means the run leaves tests out (a path ignore, a filter): the proof is then unavailable, because nothing counts what was left out.",
        check=_regex,
    )
    pass_regex: str = knob(
        "",
        doc="Regular expression matched on each output line that counts ONE passed test (`^--- PASS:` for `go test -v`). With no passing test counted and no summary line the run is read as having verified nothing: the proof is unavailable, not a pass.",
        check=_regex,
    )
    failed_exit: int = knob(
        0,
        doc="The exit status of a run in which tests ran and some failed; 0 (default) is the kind's own (pytest, go test, jest and a declared runner: 1; cargo test: 101; ctest: 8). Any other failing status is a usage or build error and names no failing test.",
        check=int_at_least(0),
    )
    id_separator: str = knob(
        " ",
        doc="What joins the ids in `{ids}` of the narrow and collect templates. A space (default) quotes each id as its own word; any other separator (`,`) joins them into ONE quoted word (`--tests={ids}` becomes `--tests='a,b'`).",
    )
    json_test_field: str = knob(
        "",
        doc="For the 'json-lines' format (one JSON object per output line, such as `go test -json`): the field that names the test. Empty (default): `Test`.",
    )
    json_status_field: str = knob(
        "",
        doc="For 'json-lines': the field that holds the outcome. Empty (default): `Action`.",
    )
    json_fail_value: str = knob(
        "",
        doc="For 'json-lines': the outcome value that means the test failed. Empty (default): `fail`.",
    )
