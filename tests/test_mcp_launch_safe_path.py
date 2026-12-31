"""An MCP server ddflow set up runs the ddflow it names, wherever the agent stands (bug
B466060d8a2).

`python -m` and `python -c` put the working directory ahead of PYTHONPATH. A review agent
started in a linked worktree of ddflow read the project's `opencode.json`, whose line had no
`-P`, and so served the REAL project with that branch's unmerged code; the code deleted files
of the shared `.ddflow/local`. The hook lines were fixed for this long ago
(tests/test_hook_launch_safe_path.py); these are the server lines, the processes a server
starts in turn, and the entries older versions wrote.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git, upgrade_plan

from ddflow.adapters import git as GIT
from ddflow.api.reporting import mcpfresh as MF
from ddflow.mcpshim import shim as SH
from ddflow.services import adopt as A
from ddflow.services import harness_record as HREC
from ddflow.services import launchers as LA
from ddflow.services import upgrade_apply as UA
from ddflow.services.mcpconfig import SHAPE_NONE
from ddflow.surfaces import mcp_tasks as MT
from ddflow.surfaces import mcp_upgrade as MU

ROOT = Path(__file__).resolve().parents[1]
#: What `adopt` wrote here before `-P`, in the common shape.
OLD = {**A._launch_entry("python"), "args": ["-m", A.MCP_MODULE]}
#: Entries people wrote themselves; doctor recommends the first one's module.
SHIM = {"command": sys.executable, "args": ["-m", "ddflow.mcpshim.shim", "--repo", "/p"]}

HELLO = "".join(
    json.dumps({"jsonrpc": "2.0", **m}) + "\n"
    for m in (
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        },
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
    )
)


@pytest.fixture
def lane(tmp_path: Path) -> tuple[Path, Path]:
    """A folder with a `ddflow` package of its own that leaves a marker when imported."""
    tree = tmp_path / "lane"
    (tree / "ddflow").mkdir(parents=True)
    marker = tree / "branch-code-ran"
    (tree / "ddflow" / "__init__.py").write_text(
        f"open({str(marker)!r}, 'w').close()\nraise SystemExit('BRANCH CODE')\n"
    )
    return tree, marker


def _env(entry: dict | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSAFEPATH")}
    return {**env, **((entry or {}).get("env") or {"PYTHONPATH": str(ROOT)})}


def _talk(argv: list[str], cwd: Path, env: dict[str, str]) -> str:
    done = subprocess.run(
        argv, cwd=cwd, env=env, input=HELLO, capture_output=True, text=True, timeout=180
    )
    return done.stdout + done.stderr


def _entries(monkeypatch) -> dict[str, dict]:
    """Each launch line `adopt` can write that starts Python itself."""
    out = {"source checkout": A._launch_entry("python")}
    monkeypatch.setattr(A, "_running_from_source", lambda: True)
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: None)
    out["auto, source checkout"] = A._launch_entry("auto")
    out["installed, no script"] = A._installed_entry()
    return out


def test_the_poisoned_folder_is_what_a_plain_dash_m_runs(lane):
    """The control: the line older versions wrote does run it."""
    tree, marker = lane
    _talk([OLD["command"], *OLD["args"]], tree, _env(OLD))
    assert marker.exists()


@pytest.mark.parametrize("which", ["source checkout", "auto, source checkout"])
def test_a_server_line_answers_with_the_code_it_names(lane, repo, monkeypatch, which):
    tree, marker = lane
    entry = _entries(monkeypatch)[which]
    env = {**_env(entry), "DDFLOW_REPO": str(repo)}
    said = _talk([entry["command"], *entry["args"]], tree, env)
    assert "serverInfo" in said and "ddflow_brief" in said, said[-800:]
    assert not marker.exists()


def test_every_line_that_starts_python_is_safe(monkeypatch):
    for which, entry in _entries(monkeypatch).items():
        assert not LA.runs_cwd_code(entry), (which, entry)


def test_the_tap_of_a_recorded_session_ignores_the_folder(lane, tmp_path):
    """Its module is named by a variable, which a search for literal lines does not see."""
    tree, marker = lane
    argv = HREC.tap_argv(tmp_path / "capture", "--help")
    done = subprocess.run(argv, cwd=tree, env=_env(), capture_output=True, text=True, timeout=120)
    assert "BRANCH CODE" not in done.stdout + done.stderr and not marker.exists()


def test_the_shim_and_the_worker_it_starts_ignore_the_folder(lane, repo):
    """Two processes: a safe shim that starts an unsafe worker is no better."""
    tree, marker = lane
    argv = [sys.executable, "-P", "-m", "ddflow.mcpshim.shim", "--repo", str(repo)]
    said = _talk(argv, tree, _env())
    assert "serverInfo" in said and "ddflow_brief" in said, said[-800:]
    assert not marker.exists()


def test_the_processes_a_server_starts_are_safe(repo, monkeypatch):
    seen: list[list[str]] = []

    server = type("S", (), {"repo": repo, "protocol": "", "client_info": {}, "agent": ""})()
    server.called_from, server.reexec_pending = None, False
    offload = ROOT / "ddflow/surfaces/mcp/_offload.py"
    seen += _argvs(offload.read_text(encoding="utf-8"))
    MU.execute(server, lambda _exe, argv, _env: seen.append(argv))
    seen.append(shlex.split(MT._worker_command(repo, repo / "job.json"))[1:])
    monkeypatch.setenv(SH.FALLBACK_ENV, "0")
    monkeypatch.setattr(os, "execv", lambda _exe, argv: seen.append(argv))
    SH.main(["--repo", str(repo)])
    assert len(seen) == 4
    for argv in seen:
        assert _safe(argv), argv


#: An element that is an interpreter, by whatever name it is held.
PYTHON = re.compile(r"sys\.executable|python|interpreter", re.I)


def _start(words: list[str]) -> tuple[str, str]:
    """(what the list starts: a ddflow module, `-c`, or a <name> that holds one; the options that
    Python takes before it), read with the parser `doctor` uses; ("", "") for another program."""
    for at in range(len(words) + 1):
        ran, flags = LA._module_run(words[at:])
        if ran.partition(".")[0] == "ddflow":
            return ran, flags
        if ran == "-c" and any(w.startswith(("from ddflow", "import ddflow")) for w in words):
            return ran, flags
        # A name may hold any module: it counts after an interpreter, or after names alone, which
        # may hold one. After a word (`git commit -m <text>`) it is another program's.
        if ran.startswith("<") and at:
            if PYTHON.search(words[at - 1]) or all(w.startswith("<") for w in words[:at]):
                return ran, flags
    return "", ""


def _safe(argv: list[str]) -> bool:
    ran, flags = _start(argv)
    return bool(ran) and bool({"P", "I"} & set(flags))


def _argvs(source: str) -> list[list[str]]:
    """The lists in ``source`` that start ddflow, or a module only a name holds; an element that
    is no literal is written <as it stands there>."""
    lists = [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.List, ast.Tuple))]
    words = [
        [str(e.value) if isinstance(e, ast.Constant) else f"<{ast.unparse(e)}>" for e in n.elts]
        for n in lists
    ]
    return [w for w in words if _start(w)[0]]


#: How many starts without `-P` each module may have: children that run in the project's primary
#: checkout or in a folder of their own, not where the caller stands, so their working directory IS
#: the code they should run. A count, not a pass for the file: one more line is one to look at.
OWN_FOLDER = {
    "ddflow/api/spawn_run.py": 1,  # the primary checkout
    "ddflow/infra/paths.py": 1,  # the root it asks about
    "ddflow/services/agent_smoke.py": 1,  # the smoke test's own project
    "ddflow/services/baseline_wire.py": 1,  # the primary checkout
    "ddflow/services/ci/deferred_run.py": 1,  # the primary checkout
    "ddflow/services/docscheck_help.py": 1,  # compares a line, starts none
    "ddflow/services/lanerelease.py": 1,  # the primary checkout
    "ddflow/services/onboard_verify.py": 2,  # its own code's root
    "ddflow/services/upgrade_dryrun/_read.py": 1,  # a clone, with PYTHONSAFEPATH
    "ddflow/services/upgrade_dryrun/_steps.py": 2,  # a clone, with PYTHONSAFEPATH
}


def test_a_new_line_that_starts_ddflow_is_safe_or_says_why():
    unsafe = Counter(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "ddflow").rglob("*.py")
        for argv in _argvs(path.read_text(encoding="utf-8"))
        if not _safe(argv)
    )
    assert unsafe == OWN_FOLDER, "add -P before -m/-c, or count the line here once you know its cwd"


# -- entries that exist already ------------------------------------------------------------

#: An import no search for "import ddflow" finds.
BY_KEYWORD = "import importlib; importlib.import_module(name='ddflow')"


@pytest.mark.parametrize(
    ("entry", "unsafe"),
    [
        (OLD, True),
        (SHIM, True),
        ({"command": [sys.executable, "-m", "ddflow.surfaces.mcp"]}, True),  # opencode, kilo
        ({"command": "python -m ddflow --repo . mcp"}, True),
        ({"command": sys.executable, "args": ["-P", "-m", "ddflow.surfaces.mcp"]}, False),
        ({"command": sys.executable, "args": ["-EP", "-m", "ddflow"]}, False),
        ({"command": sys.executable, "args": ["-I", "-m", "ddflow"]}, False),
        ({"command": sys.executable, "args": ["-Pm", "ddflow"]}, False),
        ({"command": sys.executable, "args": ["-W", "ignore", "-m", "ddflow"]}, True),
        ({"command": sys.executable, "args": ["-WIgnore", "-X", "P", "-m", "ddflow"]}, True),
        ({"command": sys.executable, "args": ["-W", "ignore", "-P", "-m", "ddflow"]}, False),
        (
            {"command": "python3", "args": ["--check-hash-based-pycs", "always", "-m", "ddflow"]},
            True,
        ),
        ({"command": sys.executable, "args": ["-c", "x", "-m", "ddflow"]}, True),
        ({"command": sys.executable, "args": ["-c", "import ddflow"]}, True),
        ({"command": sys.executable, "args": ["-P", "-c", "import ddflow"]}, False),
        ({"command": sys.executable, "args": ["-c", BY_KEYWORD]}, True),
        ({"command": sys.executable, "args": ["-c", "exec('import ddflow')"]}, True),
        ({"command": sys.executable, "args": ["-Ec", BY_KEYWORD]}, True),
        ({"command": sys.executable, "args": ["-P", "-c", BY_KEYWORD]}, False),
        ({"command": sys.executable, "args": ["-Pc", BY_KEYWORD]}, False),
        ({"command": sys.executable, "args": ["-c"], "env": {"PYTHONSAFEPATH": "1"}}, False),
        ({"command": sys.executable, "args": ["-m"]}, False),
        ({"command": "python"}, False),
        ({"command": "py", "args": ["-m", "ddflow.surfaces.mcp"]}, True),
        ({"command": "C:\\Python\\python.exe", "args": ["-m", "ddflow"]}, True),
        ({"command": "/usr/bin/python3.12", "args": ["-m", "ddflow"]}, True),
        ({"command": "python3.12-dbg", "args": ["-m", "ddflow"]}, True),
        ({"command": "python_d.exe", "args": ["-m", "ddflow"]}, True),
        ({"command": "python3.13td", "args": ["-m", "ddflow"]}, True),
        ({"command": "pytest", "args": ["-m", "ddflow"]}, False),
        ({**OLD, "env": {"PYTHONSAFEPATH": "1"}}, False),
        ({**OLD, "env": {"PYTHONSAFEPATH": ""}}, True),
        ({"command": "python", "args": ["-E", *OLD["args"]], "env": {"PYTHONSAFEPATH": "1"}}, True),
        ({"command": "uvx", "args": ["ddflow-mcp"]}, False),
        ({"command": "/venv/bin/ddflow-mcp", "args": ["-m", "x"]}, False),
        ({"command": sys.executable, "args": ["-m", "other"]}, False),
        ({"command": sys.executable, "args": ["run.py", "-m", "ddflow"]}, False),
        ({"url": "http://localhost/mcp"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_an_unsafe_entry_is_recognised(entry, unsafe):
    assert LA.runs_cwd_code(entry) is unsafe


@pytest.mark.parametrize("safe_env", ["", "1"], ids=["plain", "PYTHONSAFEPATH"])
@pytest.mark.parametrize(
    "options",
    [
        [],
        ["-P"],
        ["-u"],
        ["-W", "ignore"],
        ["-WIgnore"],
        ["-X", "utf8"],
        ["-W", "ignore", "-P"],
        ["-E"],
        ["-EP"],
        ["-I"],
        ["--check-hash-based-pycs", "always"],
    ],
    ids=" ".join,
)
def test_the_verdict_is_what_python_does(lane, options, safe_env):
    """The predicate against the interpreter, not against a reading of its manual."""
    tree, marker = lane
    args = [*options, "-m", "ddflow"]
    env = {"PYTHONPATH": str(ROOT), "PYTHONSAFEPATH": safe_env}
    subprocess.run(
        [sys.executable, *args, "--version"],
        cwd=tree,
        env={**_env(), **env},
        capture_output=True,
        timeout=120,
    )
    said = LA.runs_cwd_code({"command": sys.executable, "args": args, "env": env})
    assert said is marker.exists()


@pytest.mark.parametrize("code", [BY_KEYWORD, "exec('import ddflow')"], ids=["keyword", "exec"])
@pytest.mark.parametrize("options", [[], ["-P"]], ids=["plain", "-P"])
def test_a_code_text_takes_the_folder_first_whatever_it_says(lane, options, code):
    tree, marker = lane
    env = {**_env(), "PYTHONPATH": str(ROOT)}
    argv = [sys.executable, *options, "-c", code]
    subprocess.run(argv, cwd=tree, env=env, capture_output=True, timeout=120)
    said = LA.runs_cwd_code({"command": argv[0], "args": argv[1:], "env": env})
    assert said is marker.exists() is not bool(options)


def test_only_the_ddflow_server_entry_is_reported(repo):
    """Another server may start Python as it likes; the same line under ddflow's name is named."""
    line = {"command": "python3", "args": ["-c", BY_KEYWORD]}
    path = repo / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"mine": line}}))
    assert LA.cwd_code_by_hand(repo) == [] and LA.check_mcp(repo) == []
    path.write_text(json.dumps({"mcpServers": {"mine": line, "ddflow": line}}))
    assert LA.cwd_code_by_hand(repo) == [".mcp.json"]
    run_cli(repo, "init")
    _code, out, err = run_cli(repo, "doctor")
    line = next(x for x in (out + err).splitlines() if ".mcp.json" in x and "folder" in x)
    assert "add `-P` before `-m` or `-c`, which is right whatever the line runs" in line


def _write(repo: Path, entry: dict) -> Path:
    path = repo / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"ddflow": entry, "mine": {"command": "x"}}}))
    return path


def test_doctor_names_an_old_entry_and_upgrade_rewrites_only_that(repo):
    run_cli(repo, "init")
    path = _write(repo, OLD)
    _code, out, err = run_cli(repo, "doctor")
    line = next(x for x in (out + err).splitlines() if ".mcp.json" in x and "folder" in x)
    assert "ddflow upgrade --apply" in line and "ddflow adopt" in line

    items = upgrade_plan(repo)["categories"]["mcp"]
    assert [i["paths"] for i in items] == [[".mcp.json"]]
    status, message = UA._apply_mcp(repo, items[0])
    assert status == UA.APPLIED, message
    servers = json.loads(path.read_text())["mcpServers"]
    assert not LA.runs_cwd_code(servers["ddflow"]) and servers["mine"] == {"command": "x"}
    assert LA.check_mcp(repo) == []


@pytest.mark.parametrize(
    "entry",
    [
        SHIM,
        {**OLD, "env": {**OLD["env"], "DDFLOW_AGENT": "me"}},
        {**OLD, "timeout": 60},
        {**OLD, "enabled": False},
        {**OLD, "env": {"PYTHONPATH": "FORK"}},
        {**OLD, "env": {}},
    ],
    ids=["another module", "a variable", "a setting", "switched off", "a fork", "no path"],
)
def test_an_entry_somebody_wrote_or_extended_is_named_and_never_replaced(repo, entry):
    """Rewriting it would swap their server for the standard one, or drop what they added."""
    run_cli(repo, "init")
    if entry.get("env", {}).get("PYTHONPATH") == "FORK":  # one that exists: a dead path is
        fork = repo / "fork"  # another finding, with a repair of its own
        (fork / "ddflow").mkdir(parents=True)
        (fork / "ddflow" / "__init__.py").write_text("")
        entry = {**entry, "env": {"PYTHONPATH": str(fork)}}
    path = _write(repo, entry)
    before = path.read_bytes()
    assert upgrade_plan(repo)["categories"]["mcp"] == []
    notes = [n for n in MF._doctor_notes(repo) if ".mcp.json" in n]
    assert len([n for n in notes if "add `-P` before `-m` or `-c`" in n]) == 1, notes
    assert path.read_bytes() == before


#: The pages an agent's setup is copied from.
PAGES = ("ddflow/templates/drivers/deltas/", "docs/ddflow/drivers/deltas/")


def _shipped(root: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """(server entry of each tracked agent file, text of each tracked page). What else lies in a
    checkout is its owner's: `ddflow doctor` names an unsafe entry there
    (test_an_entry_somebody_wrote_or_extended_is_named_and_never_replaced)."""
    tracked = {str(path) for path in GIT.files(root, "tracked") or []}
    entries = {rel: e for rel, e in LA.mcp_entries(root) if e is not None and rel in tracked}
    pages = [p for p in sorted(tracked) if p.startswith(PAGES) and p.endswith(".md")]
    return entries, {p: (root / p).read_text(encoding="utf-8") for p in pages}


def _unsafe(entries: dict[str, dict], pages: dict[str, str]) -> list[str]:
    bad = [rel for rel, entry in entries.items() if LA.runs_cwd_code(entry)]
    text = {p: t.replace('"-P", "-m", "ddflow', "") for p, t in pages.items()}
    return bad + [p for p, t in text.items() if '"-m", "ddflow' in t]


def test_this_repositorys_own_agent_files_are_safe():
    entries, _pages = _shipped(ROOT)
    assert entries, "opencode.json has an entry"
    assert _unsafe(entries, {}) == []


def test_the_examples_people_copy_are_safe():
    _entries, pages = _shipped(ROOT)
    assert all(any(p.startswith(base) for p in pages) for base in PAGES)
    assert _unsafe({}, pages) == []


def test_an_unsafe_file_counts_once_it_is_tracked(repo):
    run_cli(repo, "init")
    rel = A.AGENT_TARGETS["opencode"].config
    A._register_mcp(repo, "opencode", launch="python")
    entry = repo / rel
    entry.write_text(re.sub(r'"-P",\s*', "", entry.read_text(encoding="utf-8")), encoding="utf-8")
    page = repo / PAGES[1] / "x.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text('args = ["-m", "ddflow"]', encoding="utf-8")
    git(repo, "rm", "-q", "--cached", "--ignore-unmatch", rel)
    assert _unsafe(*_shipped(repo)) == []
    git(repo, "add", "-f", rel, str(page.relative_to(repo)))
    assert _unsafe(*_shipped(repo)) == [rel, str(page.relative_to(repo))]


KEYS = [k for k, t in A.AGENT_TARGETS.items() if t.config and t.shape != SHAPE_NONE]


@pytest.mark.parametrize("key", KEYS)
def test_an_old_entry_of_every_agent_is_repaired_to_what_adopt_writes(repo, monkeypatch, key):
    """The round trip: written today, `-P` taken out, found, repaired, equal again."""
    run_cli(repo, "init")
    rel = A.AGENT_TARGETS[key].config
    A._register_mcp(repo, key, launch="python")
    path = repo / rel
    now = dict(LA.mcp_entries(repo))[rel]
    assert LA.check_mcp(repo) == [] and MF.LA.cwd_code_by_hand(repo) == []

    path.write_text(re.sub(r'"-P",\s*', "", path.read_text(encoding="utf-8")), encoding="utf-8")
    assert LA.runs_cwd_code(dict(LA.mcp_entries(repo))[rel])
    items = [i for i in upgrade_plan(repo)["categories"]["mcp"] if i["paths"] == [rel]]
    assert len(items) == 1 and LA.cwd_code_by_hand(repo) == []

    real = A._launch_entry
    monkeypatch.setattr(A, "_launch_entry", lambda *_a, **_k: real("python"))
    status, message = UA._apply_mcp(repo, items[0])
    if status == UA.SKIPPED and "suspended" in message:
        return  # support for this agent is switched off by default: named, not written
    assert status == UA.APPLIED, message
    assert dict(LA.mcp_entries(repo))[rel] == now
    assert LA.check_mcp(repo) == []


@pytest.mark.parametrize(
    ("line", "safe"),
    [
        ('[sys.executable, "-m", "ddflow", "-P"]', False),
        ('(sys.executable, "-P", "-m", MODULE)', True),
        ('[sys.executable, "-X", "-P", "-m", "ddflow"]', False),
        ('[sys.executable, "-X", "-W", "-P", "-m", "ddflow"]', True),
        ('[interpreter, "-m", module]', False),
        ('[executable, "-X", "dev", "-m", module]', False),
        ('[executable, "-X", "dev", "-P", "-m", module]', True),
        ('[sys.executable, "-Pc", "import ddflow"]', True),
        ('[sys.executable, "-Ec", "import ddflow"]', False),
        ('["env", f"PYTHONPATH={root}", sys.executable, "-m", MODULE]', False),
        ('["-P", "-m", "ddflow.mcpshim.shim"]', True),
        ('["git", "commit", "-m", text]', None),
        ('["commit-tree", tree, "-m", text]', None),
        ('[sys.executable, "-m", "pytest"]', None),
    ],
)
def test_the_scan_reads_a_line_as_python_does(line, safe):
    """None: the line starts neither ddflow nor a module only a name holds."""
    found = [_safe(argv) for argv in _argvs(f"x = {line}")]
    assert found == ([] if safe is None else [safe])
