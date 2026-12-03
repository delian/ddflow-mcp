"""Failing tests read out of a runner's text output, one reader per format.

Each reader anchors on a marker line its runner prints, so reading all of them over one output
finds only what that runner printed. A row is ``{"id", "why", "kind"}`` (kind FAILED or ERROR),
as `ddflow.services.flakes.pytest_failures` makes them. Nothing here starts a process.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from xml.etree import ElementTree as ET

Row = dict[str, str]


def _row(tid: str, why: str = "", kind: str = "FAILED") -> Row:
    return {"id": tid, "why": why, "kind": kind}


_GO = re.compile(r"^--- FAIL: (?P<id>\S+)")
_GO_PKG = re.compile(r"^FAIL\s+(?P<id>\S+)\s+\[(?P<why>build failed|setup failed)\]")


def go(text: str) -> list[Row]:
    out: list[Row] = []
    for raw in text.splitlines():
        line = raw.strip()
        if m := _GO.match(line):
            out.append(_row(m["id"]))
        elif m := _GO_PKG.match(line):
            out.append(_row(m["id"], m["why"], "ERROR"))
    return out


_CARGO = re.compile(r"^test (?P<id>\S+) \.\.\. FAILED\b")
_NEXTEST = re.compile(r"^\s*(?:FAIL|SIGABRT|SIGSEGV|TIMEOUT)\s+\[[^\]]*\]\s+(?P<id>.+?)\s*$")


def cargo(text: str) -> list[Row]:
    out: list[Row] = []
    for raw in text.splitlines():
        if m := _CARGO.match(raw.strip()) or _NEXTEST.match(raw):
            out.append(_row(m["id"]))
    return out


_JEST = re.compile(r"^●\s+(?P<id>.+?)\s*$")


def jest(text: str) -> list[Row]:
    out: list[Row] = []
    for raw in text.splitlines():
        line = raw.strip()
        if (m := _JEST.match(line)) and "failed to run" not in line and "Console" not in line:
            out.append(_row(m["id"]))
    return out


_CTEST = re.compile(r"^\s*\d+\s*-\s*(?P<id>\S+)\s+\((?P<why>[^)]+)\)\s*$")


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


def junit(text: str) -> list[Row]:
    """The failing ``<testcase>`` of every ``<testsuite>`` document in ``text`` (a runner that
    prints its XML, or a command that ends in `cat report.xml`)."""
    out: list[Row] = []
    for chunk in re.findall(r"<testsuites?\b.*?</testsuites?>", text, re.S):
        try:
            root = ET.fromstring(chunk)
        except ET.ParseError:
            continue
        for case in root.iter("testcase"):
            bad = case.find("failure")
            kind = "FAILED"
            if bad is None:
                bad = case.find("error")
                kind = "ERROR"
            if bad is None:
                continue
            name = case.get("name", "")
            owner = case.get("classname", "")
            out.append(_row(f"{owner}.{name}" if owner else name, bad.get("message", ""), kind))
    return out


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
