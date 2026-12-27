"""B-approve-request-grants-without-marker: in a process with no agent marker (``env -i``),
``lanes approve ... --approval request`` took the caller for a person, dropped the flag and GRANTED.
``--approval`` is an agent's route: a call that gives it is judged as an agent's, so ``request``
only ever files a request, at every verb that asks who is calling."""

from __future__ import annotations

import json

import pytest
from _cli_helpers import run_cli

from ddflow.services import identity as ID


def _events(repo, kind):
    return [
        e
        for f in (repo / ".ddflow" / "events").glob("*.jsonl")
        for e in map(json.loads, f.read_text().splitlines())
        if e["kind"] == kind
    ]


@pytest.fixture
def repo(tmp_path):
    import subprocess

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
    ID.note_approval_route("request")
    try:
        assert "--approval" in ID.agent_marker()
        with ID.with_credential(ID.Credential("op", "operator", "0" * 12, True)):
            assert "--approval" in ID.agent_marker()
    finally:
        ID.note_approval_route("")
    assert ID.agent_marker() == ""


def test_the_mark_ends_with_the_command(repo, capsys):
    """An in-process caller after a command with ``--approval`` is not still judged by it."""
    from ddflow.surfaces import cli

    cli.main(["--repo", str(repo), "lanes", "approve", "plugin:kilo", "--approval", "request"])
    assert ID.agent_marker() == ""
