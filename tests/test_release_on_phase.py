"""`[flow] release_on_phase` (B175): local-only releases after phase completion.

The knob is off by default and never pushes. Real repositories and a local bare remote make
that a statement about git, not a mocked call. The "remote" is only a temporary directory.
"""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

import pytest
import tomlkit
from conftest import pass_pipeline, run_cli
from helpers import git as _git

from ddflow.config import Config
from ddflow.infra.log import EventLog

ROOT = Path(__file__).resolve().parents[1]


def _tags(repo: Path, cwd: Path | None = None) -> list[str]:
    target = cwd or repo
    cmd = ["git", "--git-dir", str(target)] if cwd is not None else ["git", "-C", str(target)]
    out = subprocess.run(
        [*cmd, "tag", "--list"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.split()


@pytest.fixture
def phase_repo(repo: Path, tmp_path: Path) -> tuple[Path, Path]:
    """main with v1.0.0, a bare remote, and a settled phase with one task."""
    run_cli(repo, "init")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: adopt ddflow")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    log = EventLog(repo, "operator")
    log.append("phase.added", "P9", {"title": "planned", "kind": "phase"})
    (repo / "a.py").write_text("a")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-qm", "fix: a")
    log.append("task.added", "P9.T1", {"parent": "P9", "title": "one", "kind": "task", "tags": []})
    log.append(
        "item.completed",
        "P9.T1",
        {"kind": "task", "evidence": "done", "sha": _git(repo, "rev-parse", "HEAD")},
    )
    return repo, bare


def _enable(repo: Path, *, integration: str = "") -> None:
    path = repo / ".ddflow" / "config.toml"
    config = tomlkit.parse(path.read_text())
    flow = config.setdefault("flow", tomlkit.table())
    flow["release_on_phase"] = True
    if integration:
        flow["integration"] = integration
    path.write_text(tomlkit.dumps(config))


def _release(body: str) -> dict:
    return json.loads(body)["release"]


def _assert_new_local_release(repo: Path, bare: Path, body: str) -> None:
    tags = _tags(repo)
    assert len(tags) == 2 and "v1.0.0" in tags, tags
    new = next(t for t in tags if t != "v1.0.0")
    rel = _release(body)
    tagged_sha = _git(repo, "rev-list", "-n", "1", new)
    assert (rel["version"], rel["tag"], rel["sha"], rel["pushed"]) == (
        new.removeprefix("v"),
        new,
        tagged_sha,
        False,
    )
    assert _tags(repo, bare) == [], "a tag reached the remote"


def test_b175_the_knob_is_off_by_default_and_result_shape_is_unchanged(phase_repo) -> None:
    repo, _bare = phase_repo
    assert Config.load(repo).flow.release_on_phase is False

    code, out, err = run_cli(repo, "--json", "phase", "complete", "P9")

    assert code == 0, out + err
    assert _tags(repo) == ["v1.0.0"]
    assert "release" not in json.loads(out)


def test_b175_mcp_payload_off_result_has_no_new_key() -> None:
    from ddflow.core.outcome import ok
    from ddflow.surfaces.declared.phase_complete import BY_TOOL

    outcome = ok("phase.completed", id="P9", evidence="done", tasks=1, done=1, abandoned=0)

    body = outcome.body(BY_TOOL["ddflow_phase_complete"].payload)

    assert body == {
        "id": "P9",
        "evidence": "done",
        "tasks": 1,
        "done": 1,
        "abandoned": 0,
    }


def test_b175_phase_complete_cuts_a_local_tag_when_enabled_in_the_file(
    phase_repo,
) -> None:
    repo, bare = phase_repo
    _enable(repo)

    code, out, err = run_cli(repo, "--json", "phase", "complete", "P9")

    assert code == 0, out + err
    _assert_new_local_release(repo, bare, out)


def test_b175_complete_phase_uses_the_same_local_release_core(phase_repo) -> None:
    repo, bare = phase_repo
    _enable(repo)
    pass_pipeline(repo, "P9")

    code, out, err = run_cli(repo, "--json", "complete", "P9", "--model", "claude-opus-5")

    assert code == 0, out + err
    _assert_new_local_release(repo, bare, out)


def test_b175_pr_mode_skips_with_a_reason_and_never_calls_the_remote(phase_repo) -> None:
    repo, bare = phase_repo
    _enable(repo, integration="pr")

    code, out, err = run_cli(repo, "--json", "phase", "complete", "P9")

    assert code == 0, out + err
    assert _tags(repo) == ["v1.0.0"]
    rel = _release(out)
    assert "pr" in rel["skipped"] and rel["pushed"] is False
    assert _tags(repo, bare) == []


def test_b175_a_cut_with_nothing_to_release_does_not_fail_completion(phase_repo) -> None:
    repo, _bare = phase_repo
    _enable(repo)
    _git(repo, "tag", "-a", "v1.0.1", "-m", "v1.0.1")

    code, out, err = run_cli(repo, "--json", "phase", "complete", "P9")

    assert code == 0, out + err
    assert _tags(repo) == ["v1.0.0", "v1.0.1"]
    assert "nothing to release" in _release(out)["skipped"]


def test_b175_an_unexpected_cut_error_does_not_undo_phase_completion(
    phase_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = phase_repo
    _enable(repo)
    from ddflow.services import phase_complete as PC
    from ddflow.services import phase_release as PR

    def fail_cut(*_args, **_kwargs):
        raise RuntimeError("simulated tag failure")

    monkeypatch.setattr(PR.FS, "cut", fail_cut)

    result = PC.complete(EventLog(repo, "operator"), Config.load(repo), "P9")

    assert result.exit == 0, result.reason
    release = result.data["release"]
    assert release["skipped"] == "RuntimeError: simulated tag failure"
    assert release["pushed"] is False
    action = release["local_action"]
    assert action["schema"] == "agent_action@1"
    assert action["trust"] == "agent_reported"
    assert action["argv"][:3] == ["ddflow", "version", "cut"]
    assert "--push" not in action["argv"]
    assert action["record"]["call"]["tool"] == "ddflow_session"
    assert action["record"]["call"]["arguments"]["item"] == "P9"
    assert _tags(repo) == ["v1.0.0"]


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(PermissionError("tag read-only"), id="local-io"),
        pytest.param(
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
            id="non-utf8-version-file",
        ),
    ],
)
def test_b_phase_release_ble001_cut_failures_do_not_undo_phase_completion(
    phase_repo, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    repo, _bare = phase_repo
    _enable(repo)
    from ddflow.services import phase_complete as PC
    from ddflow.services import phase_release as PR

    def fail_cut(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(PR.FS, "cut", fail_cut)

    result = PC.complete(EventLog(repo, "operator"), Config.load(repo), "P9")

    assert result.exit == 0, result.reason
    release = result.data["release"]
    assert release["skipped"] == f"{type(error).__name__}: {error}"
    assert release["pushed"] is False
    assert release["local_action"]["schema"] == "agent_action@1"
    assert release["local_action"]["record"]["call"]["arguments"]["item"] == "P9"
    assert _tags(repo) == ["v1.0.0"]


def test_b_phase_release_ble001_programming_errors_are_not_skip_data(
    phase_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = phase_repo
    _enable(repo)
    from ddflow.services import phase_release as PR

    def fail_cut(*_args, **_kwargs):
        raise ValueError("cut implementation bug")

    monkeypatch.setattr(PR.FS, "cut", fail_cut)

    with pytest.raises(ValueError, match="cut implementation bug"):
        PR.release_after_phase(repo, Config.load(repo), EventLog(repo, "operator"), "P9")


def test_b175_generic_complete_exception_action_uses_the_phase_id_and_serializes(
    phase_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = phase_repo
    _enable(repo)
    pass_pipeline(repo, "P9")
    from ddflow import api
    from ddflow.services import phase_release as PR

    def fail_cut(*_args, **_kwargs):
        raise RuntimeError("simulated tag failure")

    monkeypatch.setattr(PR.FS, "cut", fail_cut)

    result = api.complete(repo, "P9", model="claude-opus-5")

    assert result.exit == 0, result.reason
    arguments = result.data["release"]["local_action"]["record"]["call"]["arguments"]
    assert arguments["item"] == "P9"
    assert json.dumps(result.data)


def test_b175_a_non_ok_cut_refusal_gets_the_local_fallback(
    phase_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    repo, _bare = phase_repo
    _enable(repo)
    from ddflow.services import phase_complete as PC
    from ddflow.services import phase_release as PR

    monkeypatch.setattr(
        PR.FS,
        "cut",
        lambda *_args, **_kwargs: SimpleNamespace(
            ok=False, nothing=False, reason="simulated cut refusal"
        ),
    )
    result = PC.complete(EventLog(repo, "operator"), Config.load(repo), "P9")

    release = result.data["release"]
    assert release["skipped"] == "simulated cut refusal"
    assert release["local_action"]["record"]["call"]["arguments"]["item"] == "P9"


def test_b175_cli_config_enables_the_existing_knob(phase_repo) -> None:
    repo, _bare = phase_repo

    code, out, err = run_cli(repo, "config", "--set", "flow.release_on_phase", "true")

    assert code == 0, out + err
    assert Config.load(repo).flow.release_on_phase is True


def test_b175_existing_configure_mcp_action_enables_the_same_knob(phase_repo) -> None:
    repo, _bare = phase_repo
    from ddflow.surfaces.mcp import Server

    result = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_configure",
                "arguments": {"set": "flow.release_on_phase", "value": "true"},
            },
        }
    )["result"]

    assert result["_meta"]["exit"] == 0, result
    assert Config.load(repo).flow.release_on_phase is True


def test_b175_upgrade_fragment_and_prompt_example_document_the_safe_opt_in() -> None:
    fragment = ROOT / "ddflow/templates/upgrade/unreleased/knob_added.flow.release_on_phase.toml"
    with fragment.open("rb") as fh:
        change = tomllib.load(fh)["change"][0]
    assert change["key"] == "flow.release_on_phase"
    assert change["new"] == "false"
    guide = (ROOT / "docs/guide/gitflow.md").read_text()
    assert "ddflow config --set flow.release_on_phase true" in guide
    assert "disabled by default" in guide
    assert "never pushes" in guide
    assert 'integration = "pr"' in guide
    config_help = (ROOT / "ddflow/templates/prompts/help/config.md").read_text()
    assert 'prompt: "cut a local version tag whenever a phase completes"' in config_help
