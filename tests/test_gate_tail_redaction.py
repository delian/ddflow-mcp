"""What the log stores of a command's output carries none of the caller's environment.

Bug Bf712a904e0: pytest prints a function's arguments in a traceback, so a test that failed
inside a function given the environment put account and organisation ids into the gate's
`tail`, and the event commit, which runs no hooks, took them to main."""

from __future__ import annotations

import json
import subprocess
import tomllib
import uuid
from pathlib import Path

import pytest

from ddflow.core import secret_shapes as S
from ddflow.infra.log import EventLog
from ddflow.services import enforce_secrets as ES
from ddflow.services import eventcommit as EC
from ddflow.services.redact_report import redactor


def _new_id() -> str:
    return str(uuid.uuid4())  # made at run time: this file holds no identifier


def _env_dump(value: str) -> str:
    """What a traceback shows of an environment that was passed to a function."""
    name = "CLAUDE_CODE_BRIDGE_OWNER_" + "ACCOUNT_" + "UUID"
    return f"env = {{'PATH': '/usr/bin', '{name}': '{value}', 'CI': '1'}}\nE   AssertionError"


def _stored(repo: Path, tail: str) -> str:
    log = EventLog(repo)
    ev = log.append("gate.failed", "T1", {"gate": "ci", "by": "a", "evidence": {"tail": tail}})
    assert json.dumps(ev.data["evidence"]["tail"]) in log.shard.read_text()  # that is what is kept
    return json.dumps(ev.data)


def test_an_account_id_in_an_environment_dump_is_not_stored(repo: Path) -> None:
    """The caller's environment need not hold it: a test can print one it made up or was given."""
    value = _new_id()
    stored = _stored(repo, _env_dump(value))
    assert value not in stored and "AssertionError" in stored


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BRIDGE_CARRIER", _new_id()),  # an id by its form, whatever the variable is called
        ("MY_SERVICE_API_KEY", "plain words only here"),  # [gates].secret_name_patterns
        ("CLOUD_ACCOUNT", "880011223344"),
        ("WORK_EMAIL_ADDRESS", "operator at example"),
    ],
    ids=["a-uuid", "a-secret-name", "an-account", "an-email"],  # never the value
)
def test_a_value_of_the_callers_environment_is_not_stored(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    stored = _stored(repo, f"assert got == expected\nE  got: {value!r}\n")
    assert value not in stored and "expected" in stored
    assert value not in redactor("log").text(f"printed {value} here").text  # a repro bundle


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SESSION_TOKEN", "opaque-value-here"),
        ("MY_SECRET", "/9j+slashfirst"),
        ("A_TOKEN", "abc1234"),
        ("B_TOKEN", "s3cr3"),
        ("C_TOKEN", "q7"),
        ("D_TOKEN", "ddflow"),  # a public name is still a secret when the variable says so
    ],
    ids=[
        "a-session-token",
        "starts-with-a-slash",
        "seven-characters",
        "five-characters",
        "two-characters",
        "a-public-name",
    ],
)
def test_no_exemption_overrides_a_secret_name(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    assert value not in _stored(repo, f"got {value} instead")


def test_ordinary_environment_values_stay_readable(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _new_id()
    monkeypatch.setenv("SOME_SESSION_ID", session)  # ddflow looks sessions up by it
    monkeypatch.setenv("BUILD_FLAVOUR", "release-candidate")
    monkeypatch.setenv("SHORT_TOKEN", "true")
    monkeypatch.setenv("OTHER_TOKEN", "disabled")
    monkeypatch.setenv("EMPTYISH_TOKEN", "1")
    stored = _stored(repo, f"release-candidate true disabled 1 {session}")
    assert "release-candidate true disabled 1" in stored and session in stored


def test_the_shape_is_the_rule_gitleaks_runs() -> None:
    """What the secret scan would refuse on main is refused before it gets there."""
    config = tomllib.loads((Path(__file__).resolve().parents[1] / ".gitleaks.toml").read_text())
    (rule,) = [r for r in config["rules"] if r["id"] == "cloud-account-identity-uuid"]
    head, capture, tail = rule["regex"].partition("([0-9a-f]{8}-")
    shape = dict(S.SHAPES)["cloud-account-identity-uuid"]
    assert shape.startswith(head) and shape.endswith(capture[1:] + tail[: tail.rindex(")")] + ")")
    assert not S.shape_hit("account_id = " + "0" * 8 + "-0000-0000-0000-" + "0" * 12)


def test_the_commit_check_refuses_an_account_id(repo: Path) -> None:
    line = json.dumps({"data": {"evidence": {"tail": _env_dump(_new_id())}}})
    assert ES.line_hit(line)


def test_the_event_commit_leaves_out_a_shard_that_holds_one(repo: Path) -> None:
    """A line no writer redacted (an older ddflow, a hand edit) stays off the branch."""
    value = _new_id()
    events = repo / EC.EVENTS
    events.mkdir(parents=True, exist_ok=True)
    (events / "clean.jsonl").write_text('{"kind": "x"}\n')
    dirty = events / "leaky.jsonl"
    dirty.write_text(json.dumps({"data": {"tail": _env_dump(value)}}) + "\n")

    sha, note = EC.commit_shards(repo, "test")

    assert sha and "leaky.jsonl:1" in note and value not in note
    held = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "--name-only", "HEAD", f"{EC.EVENTS}/"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "clean.jsonl" in held and "leaky.jsonl" not in held


def test_a_line_already_committed_does_not_block_its_shard(repo: Path) -> None:
    """Compared as it stands, spaces around it and all."""
    events = repo / EC.EVENTS
    events.mkdir(parents=True, exist_ok=True)
    shard = events / "old.jsonl"
    shard.write_text("  " + json.dumps({"data": {"tail": _env_dump(_new_id())}}) + " \n")
    subprocess.run(["git", "-C", str(repo), "add", "-f", str(shard)], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "old"], check=True)
    with shard.open("a") as f:
        f.write('{"kind": "x"}\n')

    sha, note = EC.commit_shards(repo, "test")

    assert sha and "old.jsonl" not in note


def test_a_shard_line_that_is_one_json_string_is_decoded_too() -> None:
    key = "gh" + "p_" + "a1" * 15  # made here: this file holds no key
    assert S.line_hit(json.dumps(key).replace("g", "\\u0067", 1)) == "github"


def test_a_shard_that_is_not_utf8_is_left_out_and_the_rest_committed(repo: Path) -> None:
    events = repo / EC.EVENTS
    events.mkdir(parents=True, exist_ok=True)
    (events / "bytes.jsonl").write_bytes(b"\xff\n")
    (events / "clean.jsonl").write_text('{"kind": "x"}\n')

    sha, note = EC.commit_shards(repo, "test")

    assert sha and "bytes.jsonl" in note


@pytest.mark.parametrize("leaky_blob", [True, False], ids=["the-value-is-in-it", "only-named"])
def test_a_refused_shards_evidence_blob_stays_off_the_branch_too(
    repo: Path, leaky_blob: bool
) -> None:
    """A blob only the refused shard names goes with it; one that holds a value is refused
    whoever names it."""
    events, digest = repo / EC.EVENTS, "a" * 64
    events.mkdir(parents=True, exist_ok=True)
    blob = repo / EC.BLOBS / "aa" / f"{digest}.json"
    blob.parent.mkdir(parents=True)
    value = _new_id()
    blob.write_text(json.dumps(_env_dump(value) if leaky_blob else "output"))
    line = {"data": {"tail": _env_dump(_new_id()), "ref": f"sha256:{digest}"}}
    (events / "leaky.jsonl").write_text(json.dumps(line) + "\n")
    named = {"data": {"ref": f"sha256:{digest}"}} if leaky_blob else {"kind": "x"}
    (events / "clean.jsonl").write_text(json.dumps(named) + "\n")

    sha, note = EC.commit_shards(repo, "test")

    held = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert sha and "clean.jsonl" in held and "leaky.jsonl" not in held
    assert digest not in held and value not in note


@pytest.mark.parametrize(
    "value", ["a\\b", "k\nz", "p'q\"r"], ids=["backslash", "newline", "quotes"]
)
def test_the_escaped_spelling_of_a_value_is_not_stored_either(
    repo: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """A traceback prints `repr(env)`, and a command's JSON output escapes it again."""
    monkeypatch.setenv("E_TOKEN", value)
    spellings = [value, repr(value)[1:-1], repr({"E_TOKEN": value}), json.dumps(value)[1:-1]]
    stored = json.loads(_stored(repo, "\n".join(spellings)))["evidence"]["tail"]
    for spelled in (value, repr(value)[1:-1], json.dumps(value)[1:-1]):
        assert spelled not in stored


def test_a_variable_set_after_the_first_write_is_masked_too(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long-lived writer (the MCP server) keeps one log."""
    log = EventLog(repo)
    log.append("gate.failed", "T1", {"gate": "ci", "by": "a", "evidence": {"tail": "first"}})
    monkeypatch.setenv("LATE_TOKEN", "opaque-value-here")
    ev = log.append(
        "gate.failed",
        "T1",
        {"gate": "ci", "by": "a", "evidence": {"tail": "got opaque-value-here"}},
    )
    assert "opaque-value-here" not in ev.data["evidence"]["tail"]


def test_a_blob_a_committed_event_names_is_not_withheld_with_a_refused_shard(repo: Path) -> None:
    events, digest = repo / EC.EVENTS, "b" * 64
    events.mkdir(parents=True, exist_ok=True)
    kept = events / "kept.jsonl"
    kept.write_text(json.dumps({"data": {"ref": f"sha256:{digest}"}}) + "\n")
    subprocess.run(["git", "-C", str(repo), "add", "-f", str(kept)], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "event"], check=True)
    blob = repo / EC.BLOBS / "bb" / f"{digest}.json"  # written, not yet committed
    blob.parent.mkdir(parents=True)
    blob.write_text('"output"')
    line = {"data": {"tail": _env_dump(_new_id()), "ref": f"sha256:{digest}"}}
    (events / "leaky.jsonl").write_text(json.dumps(line) + "\n")

    sha, note = EC.commit_shards(repo, "test")

    held = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert sha and "leaky.jsonl" in note
    assert digest in held and "leaky.jsonl" not in held


@pytest.mark.parametrize("name", ["PASSWORD", "TOKEN", "API_KEY", "SECRET", "PASSWD"])
def test_a_variable_named_just_that_is_a_secret_too(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "correct horse")
    assert "correct horse" not in _stored(repo, f"env = {{'{name}': 'correct horse'}}")


def test_a_shape_inside_a_value_does_not_leave_the_rest_of_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = "A1" * 10 + "!private-tail"
    monkeypatch.setenv("MY_TOKEN", value)
    stored = _stored(repo, f"env = {{'MY_TOKEN': '{value}'}}")
    assert "A1A1" not in stored and "private-tail" not in stored


@pytest.mark.parametrize(
    ("name", "value"),
    [("BUILD_SESSION_ACCOUNT", "880011223344"), ("SESSION_CONTEXT", _new_id())],
    ids=["an-account", "a-uuid"],
)
def test_session_in_a_name_exempts_a_session_id_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    assert value not in _stored(repo, f"got {value} instead")


def test_a_scoped_commit_with_every_shard_refused_makes_no_empty_commit(repo: Path) -> None:
    events, digest = repo / EC.EVENTS, "c" * 64
    events.mkdir(parents=True, exist_ok=True)
    blob = repo / EC.BLOBS / "cc" / f"{digest}.json"
    blob.parent.mkdir(parents=True)
    blob.write_text('"output"')
    (events / "other.jsonl").write_text(json.dumps({"ref": f"sha256:{digest}"}) + "\n")
    line = {"data": {"tail": _env_dump(_new_id()), "ref": f"sha256:{digest}"}}
    (events / "mine.jsonl").write_text(json.dumps(line) + "\n")

    _, note = EC.commit_shards(repo, "test", only=frozenset({"mine.jsonl"}))

    empty = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%H", "--diff-merges=off", "--name-only"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    count = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--count", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "mine.jsonl" in note and digest in empty
    assert count.strip() == "2"  # the first commit and the blob's: none without a file
