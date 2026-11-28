"""B9ade06f600: `navigate.py` passed the 30k file-size ratchet (r-small-files); the `next --state` view
moved to its own module. Each lifecycle module stays under the limit, and `next --state` behaves the same
through the split (the command table still offers the states and renders a listing)."""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config
from ddflow.surfaces.declared.lifecycle import navigate as NAV
from ddflow.surfaces.declared.lifecycle import next_state_view as V

ROOT = Path(__file__).resolve().parents[1]
LIMIT = Config().quality.max_file_bytes  # the r-small-files ratchet's limit


def test_every_lifecycle_module_is_under_the_file_size_limit():
    for path in sorted((ROOT / "ddflow/surfaces/declared/lifecycle").glob("*.py")):
        assert path.stat().st_size <= LIMIT, f"{path.name} is {path.stat().st_size} bytes"


def test_the_state_view_is_one_definition_navigate_uses():
    assert NAV.STATES is V.STATES and NAV._state_text is V._state_text
    nxt = next(c for c in NAV.COMMANDS if c.path == ("next",))
    choices = [p.choices for p in nxt.params if getattr(p, "choices", None) == V.STATES]
    assert choices, "next --state no longer offers the report states"


def test_a_state_listing_renders_from_the_moved_module():
    from types import SimpleNamespace

    ready = [{"id": "T1", "title": "one", "globs": ["a.py"], "needs": []}]
    out = V._state_answer(SimpleNamespace(exit=V.OK, data={"ready": ready}), "ready", "", ())
    assert out.data["count"] == 1 and out.data["state"] == "ready"
    assert V._state_text(out, {}, None).splitlines()[:2] == ["Ready (1):", "  T1  one"]
