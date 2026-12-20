"""Bd4973218d6: a lane's shell call that runs `roborev ... --agent/--model` through a route no
configuration names is refused BEFORE roborev sends the diff (the gate-record check of
B7165b5870f only refuses the record afterwards). roborev is never run."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ddflow.services import forbidden as FB
from ddflow.services.swarm import lanehooks_check as CK


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for k in (FB.ENV_ALLOW, "DDFLOW_ALLOW_FORBIDDEN", "DDFLOW_LIFT_FORBIDDEN"):
        monkeypatch.delenv(k, raising=False)
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("ROBOREV_DATA_DIR", str(store))


def run(repo, monkeypatch, capsys, command, tool="bash"):
    payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(repo)}
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: json.dumps(payload)))
    code = CK.main(["--repo", str(repo), "--agent", "lane-x"])
    return code, capsys.readouterr().err


def configure(repo, text="agent = 'kilo'\nmodel = 'lanhost/vendor/Kimi-X'\n"):
    (repo / ".roborev.toml").write_text(text)


@pytest.mark.parametrize(
    "command",
    [
        "roborev review --since abc --agent opencode --model opencode/deepseek-flash-free --wait",
        "roborev review --agent=opencode",
        "/usr/bin/roborev review --agent codex",
    ],
)
def test_an_unconfigured_route_is_refused_before_roborev_runs(repo, monkeypatch, capsys, command):
    configure(repo)
    code, err = run(repo, monkeypatch, capsys, command)
    assert code == CK.REFUSE and "roborev" in err and "no configuration names" in err, err


@pytest.mark.parametrize(
    "command",
    [
        "cd nested && roborev review --agent kilo",
        "roborev review --agent kilo && roborev review --agent opencode",
        "echo $(roborev review --agent opencode)",
        "roborev review --agent kilo; printf --report",
        "echo -C && roborev review --agent kilo",
        "'roborev' review --agent kilo",
        "PATH=/tmp roborev review --agent kilo",
        "roborev review --agent kilo {--repo=../other,--wait}",
        "roborev review --agent kilo --repo*",
        "env -C nested 'roborev' review --agent kilo; roborev --version",
        "roborev review --agent $AGENT",
        "roborev review $OPTS",
        "roborev review ~",
        "roborev review --since abc && echo done",
        "cd nested && roborev review --wait",
        "roborev review --*",
        "roborev review {--agent,opencode}",
        "roborev review --agent $(echo opencode)",
        "roborev review --repo ../other --agent kilo",
        "roborev review --repo=../other --model lanhost/vendor/Kimi-X",
        "pushd nested; roborev review --agent kilo",
        "command cd nested && roborev review --agent kilo",
        "builtin cd nested && roborev review --agent kilo",
        "env -C nested roborev review --agent kilo",
        "env -Cnested roborev review --agent kilo",
        'env -iCnested PATH="$PATH" roborev review --agent kilo',
        "sudo roborev review --agent kilo",
        "./x=y roborev review --agent kilo",
        "'X=y' roborev review --agent kilo",
        "'X=y' roborev review --agent kilo && echo X=y",
        "bash -c 'roborev review --agent kilo'",
        '"X=y" roborev review --agent kilo',
        "X+=/tmp/roborev env -C nested roborev review --agent kilo",
        "X[0]=/tmp/roborev env -C nested roborev review --agent kilo",
        "X=/tmp/roborev env -C nested roborev review --agent kilo",
        "(cd nested && roborev review --agent kilo && echo ok)",
        "bash -c 'cd nested && roborev review --agent kilo'",
        "roborev review --agent kilo --chdir=nested",
    ],
)
def test_a_route_flag_where_the_applying_config_is_unknown_is_refused(
    repo, monkeypatch, capsys, command
):
    """the standards review of Bd4973218d6: the line's cd/--repo moves roborev to a repository
    whose configuration is not the one checked, so even a configured route is not cleared."""
    configure(repo)
    code, err = run(repo, monkeypatch, capsys, command)
    assert code == CK.REFUSE and "cannot be told" in err, err


@pytest.mark.parametrize(
    "command",
    [
        "roborev review --since abc --wait",
        "roborev review --agent kilo --model lanhost/vendor/Kimi-X",
        "roborev review --agent=kilo",
        "/usr/local/bin/roborev review --agent kilo --model 'lanhost/vendor/Kimi-X'",
        "git log --agent x",
    ],
)
def test_a_configured_route_or_no_route_flag_passes(repo, monkeypatch, capsys, command):
    configure(repo)
    assert run(repo, monkeypatch, capsys, command) == (0, "")


def test_with_nothing_configured_a_route_flag_is_refused(repo, monkeypatch, capsys):
    code, err = run(repo, monkeypatch, capsys, "roborev review --agent opencode")
    assert code == CK.REFUSE and "no configuration names" in err


def test_a_route_flag_with_no_findable_repository_is_refused(repo, monkeypatch, capsys):
    bare = repo.parent / "bare"  # beside the repository, not inside it
    bare.mkdir()
    code, err = run(bare, monkeypatch, capsys, "roborev review --agent opencode")
    assert code == CK.REFUSE and "refused before anything was sent" in err, err
