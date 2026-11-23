"""B-ac-mcp-tests: scripts/ci/mcp-conformance drives the MCP inspector CLI against ddflow's
stdio server. node/npx are optional tooling: missing means `unavailable` (exit 2), never a pass.

The real inspector is exercised only where it is installed (`probe` says so); here a stub `npx`
answers in the inspector's documented `--format json` envelope, so the script's own assertions
(what it expects, how it maps exit codes, what it reports for the conformance runner) are
tested deterministically and offline.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "mcp-conformance"
GOVERNS = ("scripts/ci/mcp-conformance", "tests/compat/mcp/**")


def _run(*args: str, path: str | None = None, extra_env: dict | None = None):
    env = {**os.environ, **(extra_env or {})}
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        cwd=ROOT,
    )


def _stub_npx(tmp_path: Path, tools: list[str], *, fail_call: bool = False) -> str:
    """A PATH directory whose `npx` behaves like the inspector's `--cli --format json`.

    Like the real inspector (2.15.0) it starts the server with ONLY the environment given as
    `-e KEY=VALUE` after the target, not the caller's: a server that needs DDFLOW_MCP_REPO
    says so on stderr and the connection closes (bug B55637c8fbc). The server needs all four of
    DDFLOW_MCP_REPO, DDFLOW_MCP_PYTHON, PYTHONPATH and DDFLOW_AGENT."""
    body = f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]
given = {{p.split("=", 1)[0] for i, p in enumerate(a) if i and a[i - 1] == "-e"}}
need = ("DDFLOW_MCP_REPO", "DDFLOW_MCP_PYTHON", "PYTHONPATH", "DDFLOW_AGENT")
missing = [k for k in need if k not in given]
if missing:
    print("serve: 4: " + missing[0] + ": set " + missing[0], file=sys.stderr)
    print(json.dumps({{"error": {{"code": "error", "message": "Connection closed"}}}}))
    sys.exit(1)
m = a[a.index("--method") + 1] if "--method" in a else ""
if m == "tools/list":
    print(json.dumps({{"result": {{"tools": [{{"name": n, "inputSchema": {{"type": "object"}}}} for n in {tools!r}]}}}}))
elif m == "tools/call":
    name = a[a.index("--tool-name") + 1]
    if name == "ddflow_help" and not {fail_call!r}:
        print(json.dumps({{"result": {{"content": [{{"type": "text", "text": "ok"}}]}}}}))
    else:
        sys.exit(5)
elif m in ("resources/list", "prompts/list"):
    print(json.dumps({{"result": {{m.split("/")[0]: []}}}}))
else:
    sys.exit(1)
"""
    d = tmp_path / "bin"
    d.mkdir()
    (d / "npx").write_text(body)
    (d / "npx").chmod((d / "npx").stat().st_mode | stat.S_IXUSR)
    (d / "node").write_text("#!/bin/sh\nexit 0\n")
    (d / "node").chmod(0o755)
    git = os.path.dirname(shutil.which("git") or "/usr/bin/git")
    return os.pathsep.join([str(d), os.path.dirname(sys.executable), git])


def test_the_script_exists_and_is_executable():
    assert SCRIPT.is_file() and os.access(SCRIPT, os.X_OK)


def test_without_node_every_check_is_unavailable_never_passed(tmp_path):
    r = _run("run", "--json", path=str(tmp_path))
    assert r.returncode == 2, r.stderr
    rows = json.loads(r.stdout)
    assert rows["inspector"]["outcome"] == "unavailable"
    assert rows["conformance"]["outcome"] == "unavailable"
    assert "passed" not in {v["outcome"] for v in rows.values()}


def test_probe_reports_each_tool_and_exits_2_when_the_inspector_is_not_installed(tmp_path):
    r = _run("probe", "--json", path=str(tmp_path))
    assert r.returncode == 2
    probe = json.loads(r.stdout)
    assert probe["node"] is False and probe["inspector"] is False


def test_a_conforming_listing_passes_and_conformance_stays_unavailable(tmp_path):
    path = _stub_npx(tmp_path, ["ddflow_a", "ddflow_b", "ddflow_help"])
    r = _run("run", "--json", path=path)
    rows = json.loads(r.stdout)
    assert rows["inspector"]["outcome"] == "passed", rows
    # the conformance runner tests a server by URL only; no HTTP transport exists yet
    assert rows["conformance"]["outcome"] == "unavailable"
    assert "url" in rows["conformance"]["reason"].lower()
    assert r.returncode == 0


def test_an_unordered_tool_list_fails_the_run(tmp_path):
    path = _stub_npx(tmp_path, ["ddflow_b", "ddflow_a", "ddflow_help"])
    r = _run("run", "--json", path=path)
    assert r.returncode == 1
    assert json.loads(r.stdout)["inspector"]["outcome"] == "failed"


def test_a_failing_read_only_call_fails_the_run(tmp_path):
    path = _stub_npx(tmp_path, ["ddflow_a", "ddflow_help"], fail_call=True)
    r = _run("run", "--json", path=path)
    assert r.returncode == 1


def test_the_real_inspector_when_installed(tmp_path):
    probe = _run("probe", "--json")
    if probe.returncode != 0:
        pytest.skip("unavailable: node/npx or @modelcontextprotocol/inspector not installed")
    r = _run("run", "--json")
    assert json.loads(r.stdout)["inspector"]["outcome"] == "passed", r.stdout


def _script_module():
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("mcp_conformance", str(SCRIPT))
    spec = importlib.util.spec_from_loader("mcp_conformance", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_the_server_is_given_its_environment_through_the_inspectors_env_flag(tmp_path):
    # B55637c8fbc: the inspector does not pass its own environment on to the server it spawns
    path = _stub_npx(tmp_path, ["ddflow_a", "ddflow_help"])
    rows = json.loads(_run("run", "--json", path=path).stdout)
    assert rows["inspector"]["outcome"] == "passed", rows


def test_a_failed_row_keeps_the_inspectors_stderr_and_error_message(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    (d / "npx").write_text(
        f"#!{sys.executable}\nimport sys\n"
        'print(\'{"error":{"code":"error","message":"Connection closed"}}\')\n'
        'print("npm warn Unknown user config email", file=sys.stderr)\n'
        'print("server: cannot import ddflow", file=sys.stderr)\n'
        "sys.exit(1)\n"
    )
    (d / "npx").chmod(0o755)
    (d / "node").write_text("#!/bin/sh\nexit 0\n")
    (d / "node").chmod(0o755)
    git = os.path.dirname(shutil.which("git") or "/usr/bin/git")
    r = _run("run", "--json", path=os.pathsep.join([str(d), os.path.dirname(sys.executable), git]))
    failures = json.loads(r.stdout)["inspector"]["failures"]
    assert len(failures) == 5
    for line in failures:
        assert "server: cannot import ddflow" in line and "Connection closed" in line, line
        assert "npm warn" not in line  # npm's own noise is not the failure


def test_the_server_stderr_is_recorded_beside_the_inspectors(tmp_path):
    mod = _script_module()
    bad = tmp_path / "python"
    bad.write_text("#!/bin/sh\necho 'ddflow: boom on start' >&2\nexit 3\n")
    bad.chmod(0o755)
    env = {**os.environ, "DDFLOW_MCP_REPO": str(tmp_path), "DDFLOW_MCP_PYTHON": str(bad)}
    assert "boom on start" in mod._server_stderr(env)


def test_a_huge_inspector_error_message_is_bounded_in_the_failed_row(tmp_path):
    mod = _script_module()
    cp = subprocess.CompletedProcess(
        [], 1, stdout=json.dumps({"error": {"message": "x" * 100_000}}), stderr="y" * 100_000
    )
    assert len(mod._detail(cp)) < 3 * mod.DETAIL_CHARS
