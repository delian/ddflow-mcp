"""Gemini CLI is retired (D-retire-gemini-cli): no harness, adopt target or hook flag; Antigravity stays."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.mcpshim import clients as MC
from ddflow.services import claudehooks as CH
from ddflow.services import harnessreg as HR
from ddflow.services.adopt import AGENT_TARGETS


def test_gemini_is_not_a_harness_or_adopt_target():
    assert "gemini" not in HR.ids()
    assert HR.get("gemini") is None
    assert "gemini" not in AGENT_TARGETS


def test_antigravity_is_unchanged():
    assert HR.get("antigravity") is not None
    assert "antigravity" in AGENT_TARGETS


def test_no_gemini_hook_rows_or_mcp_client():
    assert not [h for h in CH.HOOKS if h.agent == "gemini"]
    assert not [e for e in MC.ENTRIES if getattr(e, "harness", "") == "gemini"]


def test_hooks_install_refuses_gemini_with_a_note(repo):
    code, out, err = run_cli(repo, "hooks", "install", "--harness", "gemini")
    text = (out + err).lower()
    assert code != 0
    assert "retired" in text and "antigravity" in text
    assert "traceback" not in text
    assert not (repo / ".gemini").exists()


def test_the_retired_gemini_flag_is_refused_with_the_same_note(repo):
    for verb in ("install", "uninstall"):
        code, out, err = run_cli(repo, "hooks", verb, "--gemini")
        text = (out + err).lower()
        assert code == 3 and "retired" in text and "antigravity" in text
        assert "traceback" not in text
    assert not (repo / ".gemini").exists()


def test_the_gemini_cli_reviewer_command_preset_is_gone_but_the_api_route_stays():
    from ddflow.services.review.model import PRESETS

    assert "gemini-cli" not in PRESETS
    assert "gemini" in PRESETS
