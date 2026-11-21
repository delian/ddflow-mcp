"""The `tokens` help page: session prompt-cache hygiene, shipped and honest.

The page exists so an agent (or an operator tuning a session's cost) has one place that says
what keeps a session's prompt cache warm. Two ratchets hold it honest. The shipped-file parity is
the same one `tests/test_help.py` runs for every topic: a page must ship at the help dir path its
topic resolves to, and the topic must be registered in `help.py` `TOPICS` so the page is
reachable. This test adds the *content* the hygiene page must carry.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.services import help as H


def test_the_tokens_page_is_shipped():
    """A hygiene page must ship as a real file, so `ddflow help tokens` resolves."""
    assert (H.help_dir() / "tokens.md").is_file(), "the tokens hygiene page must ship"
    assert "tokens" in H.TOPICS, "`tokens` must be a registered help topic"
    assert len(H.render_topic("tokens").strip()) > 200, "the tokens topic resolved to nothing"


def test_the_tokens_page_names_the_cache_hygiene_habits():
    text = (H.help_dir() / "tokens.md").read_text(encoding="utf-8")
    for must in (
        "mid-session",  # do not change model/effort/tool set mid-session
        "deferred",  # keep MCP tools deferred (tool search)
        "idleCompaction",  # compact while idle
        "Prompt cache",  # read the cache line, not just the total
        "list_changed",  # deferred tools + list_changed does not bust the cache
    ):
        assert must in text, f"the tokens page does not name the habit {must!r}"
