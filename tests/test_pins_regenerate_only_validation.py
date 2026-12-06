# ruff: noqa: F811 -- the `repo` fixture is imported from test_pins_regenerate
"""B332eccdbdb: `pins regenerate --only <name>` asked for an approval before it checked that the
pin exists, so a wrong name consumed an approval bound to that wrong name. The name is validated
first; only a real recipe reaches the approval."""

from __future__ import annotations

from pathlib import Path

from test_pins_regenerate import ddflow_cli, repo  # noqa: F401

from ddflow.infra.log import EventLog


def _approval_events(repo: Path) -> int:
    return sum(
        1 for e in EventLog(repo, "t").read_all() if str(e.kind).startswith("approval")
    )


def test_an_unknown_only_name_fails_before_any_approval_is_asked(repo: Path):
    assert ddflow_cli(repo, "pins", "regenerate", "--install").returncode == 0
    before = _approval_events(repo)
    for approval in ([], ["--approval", "request"]):
        done = ddflow_cli(repo, "pins", "regenerate", "--only", "nosuch", *approval)
        out = done.stdout + done.stderr
        assert done.returncode != 3, out  # not an approval refusal
        assert "no pin named" in out, out
    assert _approval_events(repo) == before
