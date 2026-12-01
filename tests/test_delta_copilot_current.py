"""Regression test for B90ccddddb9: github-copilot.md must match copilot.toml on route endpoint handover."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DELTA_PATH = ROOT / "ddflow" / "templates" / "drivers" / "deltas" / "github-copilot.md"
HARNESS_PATH = ROOT / "ddflow" / "harnesses" / "copilot.toml"


def test_copilot_delta_documents_route_endpoint_handover() -> None:
    """B90ccddddb9: shipped delta must not claim route endpoint is not handed over when copilot.toml sets base_url_env."""
    delta = DELTA_PATH.read_text(encoding="utf-8")
    harness = tomllib.loads(HARNESS_PATH.read_text(encoding="utf-8"))

    base_url_env = harness["headless"]["base_url_env"]
    assert base_url_env == "COPILOT_PROVIDER_BASE_URL"

    assert "route endpoint is not handed over" not in delta.lower()
    assert "B7921b946e6" not in delta
    assert base_url_env in delta
