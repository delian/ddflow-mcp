"""Failing tests read out of a runner's text output, one reader per format.

Each reader anchors on a marker line its runner prints, so reading all of them over one output
finds only what that runner printed. A row is ``{"id", "why", "kind"}`` (kind FAILED or ERROR),
as `ddflow.services.flakes.pytest_failures` makes them. Nothing here starts a process.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from html import unescape

Row = dict[str, str]


def _row(tid: str, why: str = "", kind: str = "FAILED") -> Row:
    return {"id": tid, "why": why, "kind": kind}


_GO = re.compile(r"^--- FAIL: (?P<id>\S+)")
_GO_PKG = re.compile(r"^FAIL\s+(?P<id>\S+)\s+\[(?P<why>build failed|setup failed)\]")


def json_record(line: str) -> dict | None:
    """The JSON object ``line`` holds, else None (not an object, not JSON, not a JSON line)."""
    if not line.startswith("{"):
        return None
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _go_json(rec: dict) -> Row | None:
    """A failing test of `go test -json`: ``{"Action":"fail","Package":"p","Test":"TestX"}``."""
    if rec.get("Action") == "fail" and rec.get("Test"):
        return _row(str(rec["Test"]))
    if rec.get("Action") == "build-fail":
        return _row(
            str(rec.get("ImportPath") or rec.get("Package") or "build"), "build failed", "ERROR"
        )
    if rec.get("Action") == "fail" and (rec.get("Package") or rec.get("ImportPath")):
        return _row(
            str(rec.get("Package") or rec["ImportPath"]), "package failed", "ERROR"
        )  # kept only if no test failed
    return None


def go(text: str) -> list[Row]:
    out: list[Row] = []
    pkg_rows: list[tuple[str, Row]] = []  # package-level failures, by package
    named: set[str] = set()  # packages in which a test failed
    for raw in text.splitlines():
        line = raw.strip()
        if (rec := json_record(line)) is not None and (found := _go_json(rec)) is not None:
            pkg = str(rec.get("Package") or rec.get("ImportPath") or "")
            if found["why"] == "package failed":
                pkg_rows.append((pkg, found))
            else:
                if found["kind"] == "FAILED":
                    named.add(pkg)
                out.append(found)
        elif m := _GO.match(line):
            out.append(_row(m["id"]))
        elif m := _GO_PKG.match(line):
            out.append(_row(m["id"], m["why"], "ERROR"))
    # A failing package also ends with its own `fail` record: it names a failure only when no
    # test of THAT package did (an init panic, a TestMain exit), so a test failure is not named twice.
    return out + [row for pkg, row in pkg_rows if pkg not in named]


_CARGO = re.compile(r"^test (?P<id>.+?) \.\.\. FAILED\b")
#: cargo-nextest: `PASS [   0.004s] (1/9) crate test` (newer versions print the counter).
_NEXTEST_HEAD = r"\s+\[[^\]]*\]\s+(?:\(\s*\d+/\d+\)\s+)?(?P<id>.+?)\s*$"
_NEXTEST = re.compile(r"^\s*(?:FAIL|SIGABRT|SIGSEGV|TIMEOUT)" + _NEXTEST_HEAD)


def cargo(text: str) -> list[Row]:
    out: list[Row] = []
    for raw in text.splitlines():
        if m := _CARGO.match(raw.strip()) or _NEXTEST.match(raw):
            out.append(_row(m["id"]))
    return out


_JEST = re.compile(r"^●\s+(?P<id>.+?)\s*$")


#: Jest prints a captured call as its own line (`console.log`), the message on the lines below.
_CONSOLE_CALL = re.compile(r"^console\.\w+$")


def jest(text: str) -> list[Row]:
    """Failing tests (`● suite > test`). The `● Console` header of captured output is not one,
    but a test of that name is: the header is followed by a `console.*` line (or another
    marker), a failure by its message."""
    out: list[Row] = []
    lines = [raw.strip() for raw in text.splitlines()]
    for i, line in enumerate(lines):
        m = _JEST.match(line)
        if not m or line.startswith("● Test suite failed to run"):
            continue
        if line == "● Console":
            after = next((ln for ln in lines[i + 1 :] if ln), "")
            if not after or after.startswith("●") or _CONSOLE_CALL.match(after):
                continue
        out.append(_row(m["id"]))
    return out


_CTEST = re.compile(r"^\s*\d+\s*-\s*(?P<id>.+?)\s+\((?P<why>[^)]+)\)\s*$")


def ctest(text: str) -> list[Row]:
    out: list[Row] = []
    inside = False
    for raw in text.splitlines():
        if raw.strip().startswith("The following tests FAILED"):
            inside = True
        elif inside and (m := _CTEST.match(raw)):
            out.append(_row(m["id"], m["why"]))
        elif inside and raw.strip():
            inside = False
    return out


_TAP = re.compile(r"^not ok\s+\d+\s*-?\s*(?P<id>.*?)\s*$")


def tap(text: str) -> list[Row]:
    out: list[Row] = []
    for raw in text.splitlines():
        if (m := _TAP.match(raw.strip())) and not re.search(r"#\s*(?:SKIP|TODO)", raw, re.I):
            out.append(_row(m["id"] or raw.strip()))
    return out


_CASE = re.compile(r"<testcase\b(?P<attrs>[^>]*?)(?:/>|>(?P<body>.*?)</testcase>)", re.S)
_ATTR = re.compile(r"""(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_BAD = re.compile(r"<(failure|error)\b(?P<attrs>[^>]*)")


_OUTPUT = re.compile(
    r"<system-(?P<t>out|err)\b[^>]*?(?:/>|>(?:<!\[CDATA\[.*?\]\]>|.)*?</system-(?P=t)>)", re.S
)


def _attrs(text: str) -> dict[str, str]:
    """The attributes of one tag, entities decoded (an empty double-quoted value is empty)."""
    return {m[1]: unescape(m[2] if m[2] is not None else m[3]) for m in _ATTR.finditer(text)}


def junit(text: str) -> list[Row]:
    """The failing ``<testcase>`` elements in ``text`` (a runner that prints its XML, or a command
    that ends in `cat report.xml`). Read by pattern, never by an XML parser: the report is
    untrusted text and an entity expansion has no place in a gate."""
    out: list[Row] = []
    for case in _CASE.finditer(text):
        bad = _BAD.search(_OUTPUT.sub("", case["body"] or ""))
        if bad is None:
            continue
        attrs = _attrs(case["attrs"])
        why = _attrs(bad["attrs"]).get("message", "")
        name, owner = attrs.get("name", ""), attrs.get("classname", "")
        out.append(
            _row(
                f"{owner}.{name}" if owner else name,
                why,
                "ERROR" if bad[1] == "error" else "FAILED",
            )
        )
    return out


#: What some writers say in an attribute instead of a child element (ctest, googletest).
_JUNIT_FAILED = {"fail", "failed", "error"}
_JUNIT_NOT_RUN = {"notrun", "skipped", "disabled", "suppressed"}


def junit_cases(text: str) -> list[tuple[str, str, str]]:
    """``(classname, name, status)`` of every ``<testcase>``: passed, failed or skipped."""
    out: list[tuple[str, str, str]] = []
    for case in _CASE.finditer(text):
        body = _OUTPUT.sub("", case["body"] or "")
        attrs = _attrs(case["attrs"])
        said = {attrs.get("status", "").lower(), attrs.get("result", "").lower()}
        if _BAD.search(body) or said & _JUNIT_FAILED:
            status = "failed"
        else:
            status = "skipped" if "<skipped" in body or said & _JUNIT_NOT_RUN else PASSED
        out.append((attrs.get("classname", ""), attrs.get("name", ""), status))
    return out


def _junit_passed(text: str) -> list[str]:
    return [f"{c}.{n}" if c else n for c, n, status in junit_cases(text) if status == PASSED]


#: The line `go test` ends each package with; one that has no test files (any more) counts too.
_GO_RAN = re.compile(r"^(?:ok|FAIL|\?)\s+(\S+)\s+(?:[\d.]+s|\(cached\)|\[no test)", re.M)


def _go_passed(text: str) -> list[str]:
    """The tests that passed. A go failure is recorded by the test's bare name, so once several
    packages ran, a pass of that name may be another package's: then none is vouched for, nor
    while a package did not build, nor a name that was also skipped."""
    packages = set(_GO_RAN.findall(text))
    packages |= {str(r["Package"]) for r in json_records(text, "Test") if r.get("Package")}
    if len(packages) > 1 or any(row["kind"] == "ERROR" for row in go(text)):
        return []
    said = re.findall(r"^\s*--- (PASS|SKIP): (\S+)", text, re.M)
    records = (json_record(ln.strip()) for ln in text.splitlines())
    said += [(str(r.get("Action")).upper(), str(r["Test"])) for r in records if r and r.get("Test")]
    skipped = {name for word, name in said if word == "SKIP"}
    return [name for word, name in said if word == "PASS" and name not in skipped]


_CARGO_PASSED = re.compile(r"^test (?P<id>.+?) \.\.\. ok\b")
_NEXTEST_PASSED = re.compile(r"^\s*PASS" + _NEXTEST_HEAD)
_CTEST_PASSED = re.compile(r"^\s*\d+/\d+ Test\s+#\d+: (?P<id>.+?) \.*\s+Passed\b")
_TAP_PASSED = re.compile(r"^\s*ok\s+\d+\s*-?\s*(?P<id>.*?)\s*$")


def _passed_lines(*patterns: re.Pattern[str]) -> Callable[[str], list[str]]:
    def read(text: str) -> list[str]:
        return [
            m["id"]
            for line in text.splitlines()
            if (m := next(filter(None, (rx.match(line) for rx in patterns)), None))
        ]

    return read


#: The status of a test that ran and did not fail.
PASSED = "passed"
#: The ids a run's output shows PASSED, by format; a format whose runner prints no such line (or
#: declares none) has no entry, and then nothing is known to have passed.
PASSED_READERS: dict[str, Callable[[str], list[str]]] = {
    "go": _go_passed,
    "cargo": _passed_lines(_CARGO_PASSED, _NEXTEST_PASSED),
    "ctest": _passed_lines(_CTEST_PASSED),
    # a skipped test keeps its `# SKIP why` in the name read here, so it is nobody's id
    "tap": _passed_lines(_TAP_PASSED),
    "junit-xml": _junit_passed,
}


def json_lines(test_field: str, status_field: str, fail_value: str) -> Callable[[str], list[Row]]:
    """A reader for one JSON object per line (`go test -json`, many harnesses): a line whose
    ``status_field`` is ``fail_value`` and that names a test in ``test_field`` is a failure."""

    def read(text: str) -> list[Row]:
        out: list[Row] = []
        for raw in text.splitlines():
            rec = json_record(raw.strip())
            if rec is not None and rec.get(status_field) == fail_value and rec.get(test_field):
                out.append(_row(str(rec[test_field])))
        return out

    return read


def json_records(text: str, test_field: str) -> list[dict]:
    """The JSON objects, one per line of ``text``, that carry ``test_field``."""
    found: list[dict] = []
    for raw in text.splitlines():
        rec = json_record(raw.strip())
        if rec is not None and rec.get(test_field):
            found.append(rec)
    return found


def regex(pattern: str) -> Callable[[str], list[Row]]:
    """A reader for the ``failure_regex`` of `[test_runner]`: a named group `id`, optional `why`
    and `kind`. An unreadable pattern reads nothing."""
    try:
        rx = re.compile(pattern)
    except re.error:
        return lambda _text: []

    def read(text: str) -> list[Row]:
        out: list[Row] = []
        for line in text.splitlines():
            if (m := rx.search(line)) and "id" in rx.groupindex and m["id"]:
                why = m["why"] if "why" in rx.groupindex else ""
                kind = m["kind"] if "kind" in rx.groupindex and m["kind"] else "FAILED"
                out.append(_row(m["id"], why or "", kind))
        return out

    return read


#: The built-in readers by `[test_runner].result_format` name.
READERS: dict[str, Callable[[str], list[Row]]] = {
    "go": go, "cargo": cargo, "jest": jest, "ctest": ctest, "tap": tap, "junit-xml": junit,
}  # fmt: skip
