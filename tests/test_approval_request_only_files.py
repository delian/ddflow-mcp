"""B-approve-request-grants-without-marker: in a process with no agent marker (``env -i``),
``lanes approve ... --approval request`` took the caller for a person, dropped the flag and GRANTED.
``--approval`` is an agent's route: a call that gives it is judged as an agent's, so ``request``
only ever files a request, at every verb that asks who is calling."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _cli_helpers import run_cli
from _wait import scaled

from ddflow.adapters import proc as AP
from ddflow.services import identity as ID

_TREE = Path(__file__).resolve().parents[1]


def _events(repo, kind):
    return [
        e
        for f in (repo / ".ddflow" / "events").glob("*.jsonl")
        for e in map(json.loads, f.read_text().splitlines())
        if e["kind"] == kind
    ]


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for argv in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.invalid"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", "-C", str(root), *argv], check=True)
    (root / "a").write_text("a\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    assert run_cli(root, "init")[0] == 0
    return root


@pytest.mark.parametrize("name", ["project-plugin:kilo", "plugin:kilo"])
def test_a_request_from_a_marker_free_process_files_and_grants_nothing(repo, name):
    code, out, err = run_cli(repo, "lanes", "approve", name, "--approval", "request")
    assert code == 3, out + err
    assert _events(repo, "approval.granted") == []
    assert len(_events(repo, "ask.requested")) == 1


@pytest.mark.parametrize("flag", [["--approval", ""], ["--approval="], ["--appro", ""]])
def test_an_empty_or_shortened_flag_is_still_the_agents_route(repo, flag):
    """``--approval "$UNSET"`` must not grant."""
    code, out, err = run_cli(repo, "lanes", "approve", "plugin:kilo", *flag)
    assert code != 0, out + err
    assert _events(repo, "approval.granted") == []


def test_an_approval_id_nobody_answered_grants_nothing_either(repo):
    run_cli(repo, "lanes", "approve", "plugin:kilo", "--approval", "request")
    [asked] = _events(repo, "ask.requested")
    code, out, err = run_cli(
        repo, "lanes", "approve", "plugin:kilo", "--approval", asked["data"]["id"]
    )
    assert code == 3, out + err
    assert _events(repo, "approval.granted") == []


def test_a_person_who_gives_no_approval_flag_still_approves(repo):
    code, out, err = run_cli(repo, "lanes", "approve", "plugin:kilo")
    assert code == 0, out + err
    assert len(_events(repo, "approval.granted")) == 1


def test_the_flag_marks_the_call_even_under_an_operator_token():
    ID.note_approval_route(True)
    try:
        assert "--approval" in ID.agent_marker()
        with ID.with_credential(ID.Credential("op", "operator", "0" * 12, True)):
            assert "--approval" in ID.agent_marker()
    finally:
        ID.note_approval_route(False)
    assert ID.agent_marker() == ""


def test_the_mark_ends_with_the_command(repo, capsys):
    """An in-process caller after a command with ``--approval`` is not still judged by it."""
    from ddflow.surfaces import cli

    cli.main(["--repo", str(repo), "lanes", "approve", "plugin:kilo", "--approval", "request"])
    assert ID.agent_marker() == ""


#: Runs `lanes approve` in a child whose OWN environment carries no marker: what `env -i` does.
_STRIPPED = (
    "import os, subprocess, sys\n"
    "env = {k: v for k, v in os.environ.items() if k not in ('CLAUDECODE', 'DDFLOW_AGENT')}\n"
    # a bound a shell could name: it would end the walk BELOW this marked process
    "env['DDFLOW_ANCESTRY_TOP'] = str(os.getpid())\n"
    "sys.exit(subprocess.run([sys.executable, '-m', 'ddflow', '--repo', sys.argv[1], 'lanes',\n"
    "                         'approve', 'plugin:kilo'], env=env, cwd=sys.argv[1]).returncode)\n"
)


def _below(repo, **marker):
    """``lanes approve`` run, with no marker of its own, under a parent that has ``marker``."""
    return subprocess.run(
        [sys.executable, "-c", _STRIPPED, str(repo)],
        env={**os.environ, **marker},
        capture_output=True,
        text=True,
        timeout=scaled(120),
    )


needs_procfs = pytest.mark.skipif(
    not os.path.exists("/proc/self/environ"), reason="ancestor markers are read from procfs"
)


@needs_procfs
@pytest.mark.parametrize("marker", [{"CLAUDECODE": "1"}, {"DDFLOW_AGENT": "impl-x"}])
def test_removing_the_markers_does_not_make_an_agents_child_a_person(repo, marker):
    got = _below(repo, **marker)
    assert got.returncode == 3, got.stdout + got.stderr
    assert "a parent process" in got.stderr
    assert _events(repo, "approval.granted") == []


def test_a_child_of_an_unmarked_parent_is_still_a_person(repo):
    got = _below(repo)
    assert got.returncode == 0, got.stdout + got.stderr
    assert len(_events(repo, "approval.granted")) == 1


@needs_procfs
def test_a_bound_the_caller_names_in_its_environment_is_not_honoured(repo):
    """The stripped child is handed ``DDFLOW_ANCESTRY_TOP`` = its marked parent's pid (`_STRIPPED`):
    a walk that obeyed it would end below the marker and grant."""
    assert "env['DDFLOW_ANCESTRY_TOP'] = str(os.getpid())" in _STRIPPED
    got = _below(repo, CLAUDECODE="1")
    assert got.returncode == 3, got.stdout + got.stderr
    assert _events(repo, "approval.granted") == []


def test_the_walk_over_a_procfs(tmp_path):
    def proc(pid, parent, *env):
        (tmp_path / str(pid)).mkdir()
        fields = " ".join(["S", str(parent), *["0"] * 20])
        (tmp_path / str(pid) / "stat").write_text(f"{pid} (p) {fields}")
        (tmp_path / str(pid) / "environ").write_bytes(b"".join(v.encode() + b"\0" for v in env))

    proc(10, 1, "CLAUDECODE=1")
    proc(20, 10, "CLAUDECODE=", "OTHER=1")  # an empty value is no marker
    proc(30, 20)
    names = ("CLAUDECODE",)
    assert AP.marked_ancestor(30, names, procfs=tmp_path) == (10, "CLAUDECODE")
    assert AP.marked_ancestor(30, names, top=10, procfs=tmp_path) is None
    (tmp_path / "20" / "environ").unlink()  # unreadable: walked past, not an answer
    assert AP.marked_ancestor(30, names, procfs=tmp_path) == (10, "CLAUDECODE")
    assert AP.marked_ancestor(30, names, procfs=tmp_path / "none") is None
    # a harness can be pid 1 (a container): it is read, and nothing above it is
    proc(1, 0, "CLAUDECODE=1")
    proc(40, 1)
    assert AP.marked_ancestor(40, names, procfs=tmp_path) == (1, "CLAUDECODE")
    assert AP.marked_ancestor(1, names, procfs=tmp_path) == (1, "CLAUDECODE")
    assert AP.marked_ancestor(40, names, top=1, procfs=tmp_path) is None
    # however deep: a walk that gave up would answer "a person"
    proc(1000, 10)
    for pid in range(1001, 1100):
        proc(pid, pid - 1)
    assert AP.marked_ancestor(1099, names, procfs=tmp_path) == (10, "CLAUDECODE")
    proc(2000, 2001)
    proc(2001, 2000)  # a loop in a broken procfs still ends
    assert AP.marked_ancestor(2000, names, procfs=tmp_path) is None


@needs_procfs
def test_ddflow_has_no_bound_an_injected_attribute_could_set(repo, tmp_path):
    """grok, critic round 5: a ``sitecustomize`` on ``PYTHONPATH`` setting the attribute the walk
    once stopped at made a marked parent invisible. ddflow reads no such attribute."""
    (tmp_path / "sitecustomize.py").write_text(
        "import os, sys\n\nsys._ddflow_ancestry_top = os.getpid()\n"
    )
    got = _below(repo, CLAUDECODE="1", PYTHONPATH=str(tmp_path) + os.pathsep + str(_TREE))
    assert got.returncode == 3, got.stdout + got.stderr
    assert _events(repo, "approval.granted") == []
