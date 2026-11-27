"""B2bff2a14b1: main went red at the pre-push secret scan because the generated research view
(docs/ddflow/RESEARCH.md) quotes two known false positives -- the 16-hex `cache_key` digest
of ddflow's gate records and a placeholder `KEY=` example -- that the repo's .gitleaks.toml
already allowed in the event logs, but not in the view that quotes them.

A research record carrying those exact shapes renders into the view, and gitleaks over the
rendered file with the repo's config finds nothing; a real-looking value under another key
in the same file still fires (the rule stayed narrow). No scanner -> skipped as
unavailable, never a pass. Scanner-shaped values are built at run time, never written here.
"""

from __future__ import annotations

import glob
import json
import os
import pwd
import random
import secrets
import shutil
import string
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.views.markdown.views import research_md

ROOT = Path(__file__).resolve().parents[1]


def _gitleaks() -> str:
    # The pinned binary pre-commit installed (the CI Secrets hook's own) first, so the test
    # mirrors the hook's scanner version; the user's real home too, since the test environment
    # may point HOME elsewhere. A gitleaks on PATH only when no pinned one exists.
    homes = {os.path.expanduser("~"), pwd.getpwuid(os.getuid()).pw_dir}
    cached = sorted(
        hit
        for home in homes
        for hit in glob.glob(f"{home}/.cache/pre-commit/*/golangenv-default/bin/gitleaks")
    )
    found = cached[-1] if cached else shutil.which("gitleaks")
    if not found:
        pytest.skip("gitleaks unavailable: the scan could not run (recorded as unavailable)")
    return found


def _record(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="R1", question="a scanner false positive", verdict="CONFIRMED", item="T1",
        claim=text, mechanism="", falsifier="", budget="", probe="", probe_output="",
        sources=[], at="2026-11-27T00:00:00Z",
    )  # fmt: skip


def _rendered(text: str) -> str:
    return research_md(SimpleNamespace(research={"R1": _record(text)}))


def _scan(tmp_path: Path, body: str) -> list[dict]:
    """gitleaks, with the repo's config, over ``body`` written as docs/ddflow/RESEARCH.md."""
    view = tmp_path / "docs" / "ddflow" / "RESEARCH.md"
    view.parent.mkdir(parents=True, exist_ok=True)
    view.write_text(body)
    shutil.copy(ROOT / ".gitleaks.toml", tmp_path / ".gitleaks.toml")
    report = tmp_path / "report.json"
    ran = subprocess.run(
        [_gitleaks(), "dir", "docs/ddflow/RESEARCH.md", "--no-banner", "--redact",
         "--config", ".gitleaks.toml", "--report-format", "json", "--report-path", str(report)],
        cwd=tmp_path, capture_output=True, text=True, timeout=300,
    )  # fmt: skip
    # Exit 0 clean, 1 leaks found; anything else (or no report) means the scan did not run.
    assert ran.returncode in (0, 1) and report.exists(), ran.stderr[-2000:]
    return json.loads(report.read_text() or "[]")


def _digest() -> str:
    """16 hex like the gate records' cache_key, with all 16 digits distinct: maximal entropy,
    so the scanner always flags it unless a rule allows it (a random digest sometimes falls
    below the rule's entropy floor, which would let a test pass for the wrong reason)."""
    return "".join(random.sample(string.hexdigits.lower()[:16], 16))


def _placeholder() -> str:
    return "-".join(("sk", "live", "abc123"))  # the exact placeholder the allow rule names


def test_the_rendered_view_quoting_the_known_false_positives_scans_clean(tmp_path):
    d = _digest()
    text = (
        f'before: leaks found: 1 (generic-api-key, cache_key:"{d}"); '
        f'Match cache_key":"{d}"; and HERMES_KEY={_placeholder()} quoted twice'
    )
    assert _scan(tmp_path, _rendered(text)) == []


def test_the_renderer_masks_a_real_looking_assigned_value():
    value = "Az9" + secrets.token_urlsafe(24).replace("-", "x").replace("_", "y")
    assert value not in _rendered(f"config had api_key = {value} in it")


def test_the_allow_rules_stay_narrow_in_the_view_file(tmp_path):
    """Written raw (as a hand edit or a future renderer change could), a 16-hex value under a
    key other than cache_key, or another value after HERMES_KEY=, still fires in that file."""
    other = "".join(("HERMES", "_KEY=")) + "Zq8" + _digest() + "Wv"  # high entropy, always
    hits = _scan(tmp_path, f'api_key":"{_digest()}"\n{other}\n')
    assert len(hits) == 2 and {h["RuleID"] for h in hits} == {"generic-api-key"}
