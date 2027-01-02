"""Regression tests for the findings of the engine reviews, each with its reproduction."""

from __future__ import annotations

import contextlib
import gc
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from ddflow.adapters import proc
from ddflow.services import mcpconfig
from ddflow.services.engines import (
    EngineError,
    Limits,
    emit,
    limit_detect,
    mcp_shape,
    probe,
    render_argv,
    safety,
    stream_map,
    transcript_map,
)

DSH_RULES = [
    {
        "when": {"path": "type", "equals": "session"},
        "emit": "started",
        "fields": {"session": "sessionId"},
    },
    {
        "when": {"path": "type", "equals": "tool_call"},
        "emit": "tool",
        "fields": {"name": "tool", "call": "callId"},
    },
    {
        "when": {"path": "reason.kind", "equals": "error"},
        "emit": "error",
        "fields": {"message": "reason.error.message"},
    },
    {
        "when": {"path": "usage.totalTokens", "exists": True},
        "emit": "usage",
        "fields": {"input": "usage.inputTokens", "output": "usage.outputTokens"},
    },
    {"when": {"path": "reason.kind", "equals": "completed"}, "emit": "settled", "fields": {}},
]
ENTRY = {"command": "ddflow", "args": ["mcp"]}
TSPEC = {
    "path": "{home}/sessions/{session}.jsonl",
    "format": "jsonl",
    "fields": {
        "role": "msg.role",
        "text": "msg.text",
        "model": "model",
        "ts": "ts",
        "usage": "usage.total",
    },
}


# --- findings of the first review, each with its reproduction ----------------------------
def test_unsafe_optional_chains_and_wide_repeats_are_refused():
    for pat in ("(a?){256}b", "a?" * 30 + "a" * 30, "a*a*a*b"):
        with pytest.raises(EngineError):
            safety.safe_regex(pat)
    t = time.monotonic()
    assert safety.search(safety.safe_regex("(ab){3}c?"), "a" * 5000) is None
    assert time.monotonic() - t < 1


def test_hostile_descriptor_values_are_engine_errors_not_crashes():
    with pytest.raises(EngineError):
        limit_detect.parse({"stream_events": [[]]})
    with pytest.raises(EngineError):
        stream_map.parse_rules([{"when": {"path": "a", "equals": "x"}, "emit": []}])
    with pytest.raises(EngineError):
        stream_map.parse_rules([{"when": {"path": "a", "exists": False}, "emit": "tool"}])


def test_mcp_shape_refuses_nan_constants():
    with pytest.raises(EngineError):
        mcp_shape.render_json(
            mcpconfig.SHAPE_MCP_SERVERS, "d", ENTRY, '{"mcpServers": {"o": {"args": [NaN]}}}'
        )


def test_render_argv_shell_check_is_separator_and_case_blind():
    for bad in ("C:\\Windows\\System32\\cmd.exe", "C:/x/PowerShell.exe", "/bin/BASH", ""):
        with pytest.raises(EngineError):
            render_argv.render([bad, "x"], {})


def test_transcript_path_cannot_climb_out_through_a_placeholder():
    s = transcript_map.parse({**TSPEC, "path": "{home}../etc/passwd"})
    with pytest.raises(EngineError):
        transcript_map.resolve_path(s, home="/tmp/")


@pytest.mark.skipif(os.name != "posix", reason="probe reads pipes with select(): POSIX only")
def test_probe_programs_are_bare_names_and_output_is_read_capped(tmp_path):
    with pytest.raises(EngineError):
        probe.parse([["/tmp/x", "--version"]])
    big = tmp_path / "big"
    big.write_text("#!/bin/sh\nexec yes aaaaaaaaaaaaaaaa\n")
    big.chmod(0o755)
    t = time.monotonic()
    f = probe.run(
        probe.parse([[str(big), "--version"]], allow_paths=True),
        probe_id="b",
        now="d",
        limits=Limits(probe_output_bytes=2000, probe_timeout_s=3),
    )[0]
    assert len(f["output"]) == 2000 and time.monotonic() - t < 5


def test_stream_map_checks_length_before_stripping():
    class Line(str):
        def strip(self, *a):  # the old order called this on a line of any length
            raise AssertionError("strip() before the length check")

    r = stream_map.parse_rules(DSH_RULES)
    assert stream_map.map_line(Line(" " + "x" * 5000), r, Limits(max_line_chars=100)) is None
    spec = transcript_map.parse(TSPEC)
    assert (
        transcript_map.map_lines([Line(" " + "x" * 5000)], spec, Limits(max_line_chars=100)) == []
    )


def test_second_review_findings():
    import itertools

    for bad in (["plain"], 5, None):
        with pytest.raises(EngineError):
            emit.variant_for(bad)
        with pytest.raises(EngineError):
            emit.render(bad, "p", "x", True)
    s = limit_detect.parse({"stream_events": ["limit"]})
    assert (
        limit_detect.detect(s, events=itertools.chain(["limit"], itertools.repeat("tool"))).by
        == "stream_event"
    )
    with pytest.raises(EngineError):
        render_argv.render(["prog", "A" * 9000], {})
    with pytest.raises(EngineError):
        render_argv.render(["prog"], {}, env={1: "FOO"}, environ={})
    for pat in ("(?=a)", "(?=ab)", "(?<=ab)c"):  # lookarounds audit without crashing
        safety.safe_regex(pat)
    with pytest.raises(EngineError):
        safety.safe_regex("^" + "a*" * 98 + "b$")


def test_third_review_findings():
    with pytest.raises(EngineError):
        mcp_shape.render_json(mcpconfig.SHAPE_MCP_SERVERS, "d", ENTRY, '{"o": 1e999}')
    with pytest.raises(EngineError):
        render_argv.render(["cmd.exe.", "/c"], {})
    with pytest.raises(EngineError):
        render_argv.render(["C:\\x\\CMD.EXE ", "/c"], {})
    with pytest.raises(EngineError):  # eight three-way groups between two stars
        safety.safe_regex("a*" + "(a|[a]|[aa])" * 8 + "a*b")


@pytest.mark.skipif(os.name != "posix", reason="probe reads pipes with select(): POSIX only")
def test_both_streams_share_one_cap(tmp_path):
    two = tmp_path / "two"
    two.write_text("#!/bin/sh\necho out; echo err >&2; head -c 100000 /dev/zero | tr '\\0' a\n")
    two.chmod(0o755)
    f = probe.run(
        probe.parse([[str(two), "--version"]], allow_paths=True),
        probe_id="t",
        now="d",
        limits=Limits(probe_output_bytes=10),
    )[0]
    assert len(f["output"]) <= 10 and f["truncated"] is True


def test_the_text_cap_hides_a_late_match():
    s = limit_detect.parse({"messages": ["429"]})
    assert limit_detect.detect(s, text="a" * 5_000_000 + "429") is None
    assert limit_detect.detect(s, text="429") is not None


needs_procfs = pytest.mark.skipif(
    not os.path.isdir("/proc/self/fd"), reason="lists descriptors through procfs"
)


def _left_open(run):
    """The descriptors `run` opened and left open. The collector runs before and is off meanwhile,
    so it closes no file an earlier test left in a reference cycle. Should another one close, that
    is no leak. A descriptor is its number and its file: a freed number taken for another file
    is seen, one taken for the same file is not."""

    def fds():
        found = set()
        for number in os.listdir("/proc/self/fd"):
            with contextlib.suppress(OSError):  # the listing's own, closed by now
                file = os.fstat(int(number))
                found.add((number, file.st_dev, file.st_ino))
        return found

    collecting = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        before = fds()
        run()
        return fds() - before
    finally:
        if collecting:
            gc.enable()


def _in_a_process_of_its_own(check, *args: str) -> None:
    """Run the function ``check`` of this module in a fresh interpreter. A test worker has threads
    that open and close files meanwhile, and each would count, or take the number just freed."""
    code = f"import sys, {__name__} as t; t.{check.__name__}(*sys.argv[1:])"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    ran = proc.run([sys.executable, "-c", code, *args], env=env, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr


@pytest.fixture
def busy_worker(tmp_path):
    """Another thread that opens and closes files all the time, as a busy test worker's do: with it,
    a check that looks at this process fails nearly every time."""
    stop = threading.Event()

    def work():
        while not stop.is_set():
            files = [(tmp_path / f"busy-{n}").open("w") for n in range(3)]
            stop.wait(0.0005)
            for file in files:
                file.close()

    thread = threading.Thread(target=work)
    thread.start()
    yield
    stop.set()
    thread.join()


@needs_procfs
@pytest.mark.usefixtures("busy_worker")
def test_only_a_descriptor_left_open_counts_as_a_leak(tmp_path):
    _in_a_process_of_its_own(check_what_counts_as_a_leak, str(tmp_path))


def check_what_counts_as_a_leak(folder: str) -> None:
    tmp_path = Path(folder)
    old = (tmp_path / "old").open("w")
    kept, collecting = [], gc.isenabled()
    assert not _left_open((tmp_path / "old").unlink)
    assert not _left_open(old.close)
    assert not _left_open(lambda: kept.extend([1] * gc.isenabled()))
    assert not kept and gc.isenabled() == collecting
    assert _left_open(lambda: kept.append((tmp_path / "new").open("w")))

    def leak_into_the_freed_number():
        with (tmp_path / "newer").open("w") as newer:
            os.dup2(newer.fileno(), kept[0].fileno())  # closes what had the number

    assert _left_open(leak_into_the_freed_number)
    kept.pop().close()


@needs_procfs
@pytest.mark.usefixtures("busy_worker")
def test_a_failed_spawn_leaks_no_descriptor():
    _in_a_process_of_its_own(check_a_failed_spawn)


def check_a_failed_spawn() -> None:
    def spawns():
        probe.run(
            probe.parse([["definitely-not-installed-xyz", "--version"]]), probe_id="x", now="d"
        )
        for _ in range(20):
            with pytest.raises(OSError):
                probe._run_capped(["/definitely/not/here", "--version"], {}, Limits())

    assert not _left_open(spawns)
    assert safety.search(safety.safe_regex("a"), "a")
    with pytest.raises(EngineError):
        safety.safe_regex("(")


@pytest.mark.skipif(os.name != "posix", reason="probe reads pipes with select(): POSIX only")
def test_fourth_review_findings(tmp_path):
    for sh in ("/bin/ash", "busybox", "/usr/bin/MKSH"):
        with pytest.raises(EngineError):
            render_argv.render([sh, "-c", "x"], {})
    with pytest.raises(EngineError):
        stream_map.parse_rules([{"when": {"path": "a", "equals": None}, "emit": "tool"}])
    for pat in ("(x|y(z+)+)", "a|(b+)+"):  # every alternative of a branch is audited
        with pytest.raises(EngineError):
            safety.safe_regex(pat)
    big = tmp_path / "big"
    big.write_text("#!/bin/sh\nhead -c 100000 /dev/zero | tr '\\0' a\n")
    big.chmod(0o755)
    spec = probe.parse([[str(big), "--version"]], allow_paths=True)
    f = probe.run(spec, probe_id="t", now="d", limits=Limits(probe_output_bytes=100))[0]
    assert f["truncated"] is True and len(f["output"]) == 100


def test_fifth_review_findings(tmp_path):
    import json

    with pytest.raises(EngineError):
        mcp_shape.render_json([], "s", {})
    with pytest.raises(EngineError):
        probe.parse([["cat", "version"]])
    for sh in ("C:cmd.exe", "c:\\\\x\\\\POWERSHELL.EXE"):
        with pytest.raises(EngineError):
            render_argv.render([sh, "/c"], {})
    with pytest.raises(EngineError):
        safety.safe_regex("a{1000,}b")
    with pytest.raises(EngineError):
        safety.check_path("." * 1_000_000, "p")
    with pytest.raises(EngineError):
        safety.expect_keys({1: None, "a": None}, {"b"}, "w")
    rules = stream_map.parse_rules(
        [{"when": {"path": "x", "exists": True}, "emit": "error", "fields": {"x": "x"}}]
    )
    assert stream_map.map_line('{"x": NaN}', rules) is None
    assert (
        stream_map.map_line('{"x": 1e999}', rules) is None
    )  # an overflowing number is not JSON data: the line is skipped
    spec = transcript_map.parse(
        {"path": "{session}", "format": "jsonl", "fields": {"role": "role"}}
    )
    for bad in (1, [".."], None):
        with pytest.raises(EngineError):
            transcript_map.resolve_path(spec, session=bad)
    assert json.dumps(1)


@pytest.mark.skipif(os.name != "posix", reason="probe reads pipes with select(): POSIX only")
def test_the_cap_binds_a_stderr_only_writer(tmp_path):
    noisy = tmp_path / "noisy"
    noisy.write_text("#!/bin/sh\nexec yes aaaaaaaaaaaaaaaa >&2\n")
    noisy.chmod(0o755)
    spec = probe.parse([[str(noisy), "--version"]], allow_paths=True)
    f = probe.run(
        spec, probe_id="n", now="d", limits=Limits(probe_output_bytes=50, probe_timeout_s=3)
    )[0]
    assert f["truncated"] is True and len(f["output"]) == 50


def test_sixth_review_findings():
    with pytest.raises(EngineError):
        safety.safe_regex("(?=a*a*b)a")
    safety.safe_regex("(?=ab)a")
    for bad in (["x"], None, 5):
        with pytest.raises(EngineError):
            render_argv.render(["prog", "{model}"], bad)
    with pytest.raises(EngineError):
        render_argv.render(["prog"], {}, env=["X"])
    with pytest.raises(EngineError):
        render_argv.render(["prog"], {}, env={"A": "B"}, environ=["PATH"])
    with pytest.raises(EngineError):
        transcript_map.parse(
            {"path": "C:\\safe\\..\\x", "format": "jsonl", "fields": {"role": "r"}}
        )


def test_seventh_review_findings():
    for bad in ([1, 2], {"a": 1}, None):
        with pytest.raises(EngineError):
            stream_map.parse_rules([{"when": {"path": "x", "equals": bad}, "emit": "tool"}])
    rules = stream_map.parse_rules([{"when": {"path": "x", "exists": True}, "emit": "tool"}])
    assert (
        stream_map.map_line("NaN", rules) is None
        and stream_map.map_line("-Infinity", rules) is None
    )


def test_eighth_review_findings():
    for kw in ({"env": []}, {"env": 0}, {"environ": ""}):
        with pytest.raises(EngineError):
            render_argv.render(["prog"], {}, **kw)
    render_argv.render(["prog"], {}, env=None, environ=None)
    for p in ("C:../x", "C:..", "D:..\\x"):
        with pytest.raises(EngineError):
            transcript_map.parse({"path": p, "format": "jsonl", "fields": {"role": "r"}})


def test_ninth_review_findings():
    render_argv.render(["./notashell:env", "x"], {})  # a colon is not a separator on POSIX
    with pytest.raises(EngineError):
        render_argv.render(["C:cmd.exe", "x"], {})
    safety.safe_regex("(?=(?=a))")
    rules = stream_map.parse_rules([{"when": {"path": "x", "exists": True}, "emit": "error"}])
    assert stream_map.map_line('{"x": 1e999}', rules) is None
    spec = transcript_map.parse(
        {"path": "{session}", "format": "jsonl", "fields": {"role": "role"}}
    )
    assert transcript_map.map_lines(['{"role": 1e999}'], spec) == []
    with pytest.raises(EngineError):
        transcript_map.parse({"path": "/" * 1_000_000, "format": "jsonl", "fields": {"role": "r"}})


def test_resolve_path_bounds_its_inputs_before_splitting():
    spec = transcript_map.parse({"path": "{home}/x", "format": "jsonl", "fields": {"role": "r"}})
    with pytest.raises(EngineError):
        transcript_map.resolve_path(spec, home="/" * 1_000_000)
