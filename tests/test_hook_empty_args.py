"""An empty args object means "no paths" where the dialect declares args (B-paths-of-empty-args-fallback)."""

from __future__ import annotations

import json

from ddflow.services import hookio
from ddflow.services.swarm import lanehooks_check as CK

LEGACY = {"tool_input": {"file_path": "src/legacy.py"}}


def _normalize(harness: str, payload: dict):
    return hookio.normalize(
        hookio.plan_for(harness).normalizer, "pre_tool", harness, json.dumps(payload)
    )


def test_an_empty_declared_args_object_names_no_paths():
    assert CK.paths_of(LEGACY, args={}, tool="edit") == []


def test_absent_args_still_fall_back_to_the_legacy_keys():
    assert CK.paths_of(LEGACY, args=None, tool="edit") == ["src/legacy.py"]


def test_the_normalizer_tells_an_empty_object_from_an_absent_one():
    empty = _normalize("antigravity", {"toolCall": {"name": "edit", "args": {}}})
    absent = _normalize("antigravity", {"toolCall": {"name": "edit"}})
    assert empty.args == {} and absent.args is None
    assert absent.command == "" and empty.command == ""
