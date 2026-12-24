"""Bb63b008bba, the other layer: a test session that would re-record a pin file stops unless
`ddflow pins regenerate` started it. The merge check is the durable control; this one tells an
honest author before the pin is written, and names the command."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import pins as PN

ROOT = Path(__file__).resolve().parents[1]


RECORDS = ("DDFLOW_UPDATE_GOLDEN", "U1_PIN_RECORD", PN.ROUTE_ENV)


def _collect(*args: str, **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items() if k not in RECORDS}
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:xdist", "-p", "no:cacheprovider"]
    return subprocess.run(
        [*argv, "--collect-only", *args],
        cwd=ROOT,
        env={**base, **env},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("args", "env"),
    [
        (("tests/test_compat_json.py",), {"DDFLOW_UPDATE_GOLDEN": "1"}),
        (("tests/test_uc_surf_setup_ops_transcript.py",), {"DDFLOW_UPDATE_GOLDEN": "1"}),
        (("tests/golden", "--snapshot-update"), {}),
        (("tests/test_uc_surf_knowledge_pin.py",), {"U1_PIN_RECORD": "1"}),
    ],
)
def test_a_session_that_would_re_record_a_pin_is_stopped(args, env):
    got = _collect(*args, **env)
    said = got.stdout + got.stderr
    assert got.returncode != 0, said
    assert "ddflow pins regenerate --only" in said and "--approval request" in said


def test_the_approved_route_and_a_plain_run_are_not_stopped():
    assert _collect("tests/test_compat_json.py").returncode == 0
    ours = _collect("tests/test_compat_json.py", DDFLOW_UPDATE_GOLDEN="1", **{PN.ROUTE_ENV: "1"})
    assert ours.returncode == 0, ours.stdout + ours.stderr


def test_a_golden_that_is_no_pin_recipe_keeps_its_own_route():
    got = _collect("tests/test_mcp_aliases.py", DDFLOW_UPDATE_GOLDEN="1")
    assert got.returncode == 0, got.stdout + got.stderr


def test_pins_regenerate_marks_only_its_own_re_recordings(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    (tmp_path / ".ddflow").mkdir()
    show = f"import os; open('{{}}.txt', 'w').write(os.environ.get('{PN.ROUTE_ENV}', 'unset'))"
    (tmp_path / ".ddflow" / "pins.toml").write_text(
        '[[pin]]\nname = "x"\nfiles = ["regen.txt"]\n'
        f'check = ["{{python}}", "-c", "{show.format("check")}; import os,sys; '
        "sys.exit(not os.path.exists('regen.txt'))\"]\n"
        f'regen = ["{{python}}", "-c", "{show.format("regen")}"]\n'
    )
    rep = PN.regenerate(tmp_path, Config.load(tmp_path))
    assert not rep.problem and not rep.failed, rep
    assert (tmp_path / "regen.txt").read_text() == "1"
    assert (tmp_path / "check.txt").read_text() == "unset"
