"""Words marked private never reach the embedder (Bfa3be6efed): it is a command the project names, and
behind it can be a service on the network."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.services import embed as E

SECRET = "zebrafish"
TEXT = f"the parser drops rows <private>{SECRET} customer</private> after a restart"
#: Logs what it is sent, and answers one vector per text.
_EMBEDDER = """import json, sys
raw = sys.stdin.read()
open(sys.argv[1], "a", encoding="utf-8").write(raw + "\\n")
print(json.dumps({"model": "fake-1", "vectors": [[1.0, 0.5] for _ in json.loads(raw)["texts"]]}))
"""


@pytest.fixture
def heard(repo, tmp_path, monkeypatch):
    """The project with an embedder; everything it was ever sent."""
    monkeypatch.setenv("DDFLOW_DEDUPE_ON_MATCH", "ask")
    run_cli(repo, "init")
    script, log = tmp_path / "embedder.py", tmp_path / "heard.log"
    script.write_text(_EMBEDDER)
    conf = repo / ".ddflow" / "config.toml"
    old = conf.read_text() if conf.exists() else ""
    conf.write_text(f"{old}\n[rag]\ncommand = {json.dumps(f'{sys.executable} {script} {log}')}\n")
    assert Config.load(repo).rag.command
    first = run_cli(repo, "bug", "found", "--summary", "an older bug about lost lines", "--no-task")
    assert first[0] == 0, first
    return lambda: log.read_text() if log.exists() else ""


@pytest.mark.parametrize(
    "command",
    [
        ("bug", "found", "--summary", TEXT, "--no-task"),
        ("bug", "found", "--summary", "x", "--title", TEXT, "--no-task"),
        ("bug", "found", "--summary", TEXT, "--check"),
        ("similar", TEXT),
        ("recall", TEXT),
    ],
    ids=["summary", "title", "check", "similar", "recall"],
)
def test_no_command_sends_the_embedder_private_words(repo, heard, command):
    code, out, err = run_cli(repo, *command)
    assert code in (0, 2, 3), (out, err)
    if command[0] != "recall":  # it asks the embedder only with an index to rank
        assert "the parser drops rows" in heard(), "the embedder was not asked at all"
    assert SECRET not in heard(), "private words left the project"


def test_a_filed_bug_was_compared_without_its_private_words(repo, heard):
    code, out, err = run_cli(repo, "bug", "found", "--summary", TEXT, "--no-task")
    assert code == 0, (out, err)
    sent = [json.loads(ln)["texts"] for ln in heard().splitlines()]
    assert any("the parser drops rows  after a restart" in t for t in sent[-1]), sent
    assert (out + err).count("private span(s) stripped") == 1, "said once, for the stored record"


def test_whoever_asks_the_embedder_the_text_is_stripped_there(repo, heard):
    got = E.embed(Path(repo), Config.load(repo), [TEXT, "plain <private-key> text"])
    assert got.ok, got.reason
    assert SECRET not in heard() and "<private-key>" in heard()
