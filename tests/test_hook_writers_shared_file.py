"""Regression tests for B2e332f8357: harnesses sharing one hook file (.github/hooks/ddflow.json)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.services import claudehooks as CH
from ddflow.services import harnessreg as HR
from ddflow.services import hookwriters as HW
from ddflow.services.hookwriters import flatlist


def test_installing_vscode_after_copilot_is_refused_and_leaves_file_untouched(repo):
    code, _out, err = run_cli(repo, "hooks", "install", "--harness", "copilot")
    assert code == 0, err
    path = repo / ".github" / "hooks" / "ddflow.json"
    before = path.read_text()

    code_again, _out_again, err_again = run_cli(repo, "hooks", "install", "--harness", "copilot")
    assert code_again == 0, err_again
    assert path.read_text() == before

    code2, out2, err2 = run_cli(repo, "hooks", "install", "--harness", "vscode")
    assert code2 != 0
    assert "copilot" in (out2 + err2)
    assert path.read_text() == before

    assert all(on is True for _s, on, _w in HW.state(repo, HR.get("copilot")))
    assert all(on is False for _s, on, _w in HW.state(repo, HR.get("vscode")))


def test_installing_copilot_after_vscode_is_refused_and_leaves_file_untouched(repo):
    code, _out, err = run_cli(repo, "hooks", "install", "--harness", "vscode")
    assert code == 0, err
    path = repo / ".github" / "hooks" / "ddflow.json"
    before = path.read_text()

    code2, out2, err2 = run_cli(repo, "hooks", "install", "--harness", "copilot")
    assert code2 != 0
    assert "vscode" in (out2 + err2)
    assert path.read_text() == before

    assert all(on is True for _s, on, _w in HW.state(repo, HR.get("vscode")))
    assert all(on is False for _s, on, _w in HW.state(repo, HR.get("copilot")))


def test_uninstalling_one_allows_installing_the_other(repo):
    assert run_cli(repo, "hooks", "install", "--harness", "copilot")[0] == 0
    assert run_cli(repo, "hooks", "uninstall", "--harness", "copilot")[0] == 0
    assert run_cli(repo, "hooks", "install", "--harness", "vscode")[0] == 0
    assert all(on is True for _s, on, _w in HW.state(repo, HR.get("vscode")))


def test_state_warns_when_both_dialects_already_coexist_in_shared_file(repo):
    copilot = HR.get("copilot")
    vscode = HR.get("vscode")
    for s in HW.specs(copilot):
        flatlist.install(repo, s, "copilot")
    for s in HW.specs(vscode):
        CH.install_spec(repo, s)

    copilot_state = HW.state(repo, copilot)
    vscode_state = HW.state(repo, vscode)
    assert all(on is None and "vscode" in why for _s, on, why in copilot_state)
    assert all(on is None and "copilot" in why for _s, on, why in vscode_state)

    # Recovery route: uninstalling one harness restores a clean single-harness state.
    code, _out, err = run_cli(repo, "hooks", "uninstall", "--harness", "copilot")
    assert code == 0, err
    assert all(on is True for _s, on, _w in HW.state(repo, vscode))
    assert all(on is False for _s, on, _w in HW.state(repo, copilot))
