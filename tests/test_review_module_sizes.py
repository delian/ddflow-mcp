"""B118c4de577: `ddflow/api/review/run.py` passed the 30k file-size ratchet (r-small-files); the multi-gate
review routing moved to `run_combined.py`. Every module of the review package stays under the limit, and the
names callers and tests read on `run` still resolve there (one definition, in `run_combined`)."""

from __future__ import annotations

from pathlib import Path

from ddflow.api.review import run as RUN
from ddflow.api.review import run_combined as RC
from ddflow.config import Config

ROOT = Path(__file__).resolve().parents[1]
LIMIT = Config().quality.max_file_bytes  # the r-small-files ratchet's limit


def test_every_review_api_module_is_under_the_file_size_limit():
    for path in sorted((ROOT / "ddflow/api/review").glob("*.py")):
        assert path.stat().st_size <= LIMIT, f"{path.name} is {path.stat().st_size} bytes"


def test_the_moved_names_still_resolve_on_run_as_one_definition():
    for name in ("_review_gates", "_review_combined", "_review_each", "_LENSES", "_rounds_for"):
        assert getattr(RUN, name) is getattr(RC, name), name
