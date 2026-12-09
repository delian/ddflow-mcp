"""`ddflow <typo>` prints the nearest-command hint first and a --help pointer, not the
~3 KB usage line that lists all ~80 commands with the hint buried at the end (UX-typo-first).

`ddflow clam T1` used to print one 2 KB `usage:` line listing every command, then the
standard `argument cmd: invalid choice: 'clam' (choose from 'init', 'phase', ...) Did you
mean 'claim'?` — the one actionable word came after the whole command list. An agent or
person had to read 80 command names to find it.
"""

import pytest
from conftest import run_cli


def test_a_command_typo_puts_the_hint_first_and_drops_the_command_dump(repo):
    code, _out, err = run_cli(repo, "clam")
    assert code == 2, err
    lines = err.splitlines()
    assert "Did you mean 'claim'?" in lines[0], err
    # The ~80-word command dump is gone: the nearest command is said, not listed.
    assert "choose from" not in err, err
    # One line points at the full list instead.
    assert "--help" in err, err
    assert len(lines) <= 5, err


def test_a_typo_with_no_near_command_still_points_at_help_without_a_hint(repo):
    code, _out, err = run_cli(repo, "zzzzddflow")
    assert code == 2, err
    assert "Did you mean" not in err, err
    assert "--help" in err, err
    assert "choose from" not in err, err
    assert len(err.splitlines()) <= 5, err


@pytest.mark.parametrize(
    ("args", "hint"),
    [
        pytest.param(
            ("research", "add", "--probe_output", "fixture"), "--probe-output", id="research"
        ),
        pytest.param(
            ("gate", "record", "fixture", "standards", "--reviewed_sha=fixture"),
            "--reviewed-sha",
            id="nested",
        ),
        pytest.param(
            ("gate", "--", "record", "fixture", "standards", "--reviewed_sha=fixture"),
            "--reviewed-sha",
            id="subcommand-after-double-dash",
        ),
    ],
)
def test_an_underscore_option_typo_has_a_short_dashed_flag_hint(repo, args, hint):
    code, _out, err = run_cli(repo, *args)
    assert code == 2, err
    assert f"Did you mean '{hint}'?" in err, err
    assert len(err.splitlines()) == 1, err
    assert "usage:" not in err, err


@pytest.mark.parametrize(
    "args",
    [
        ("doctor", "--probe_output", "fixture"),
        ("gate", "record", "fixture", "standards", "--", "--reviewed_sha"),
    ],
)
def test_an_underscore_option_hint_respects_the_command_and_end_of_options(repo, args):
    code, _out, err = run_cli(repo, *args)
    assert code == 2, err
    assert "Did you mean" not in err, err
