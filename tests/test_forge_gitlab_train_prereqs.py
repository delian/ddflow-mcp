"""Regression tests for GitLab.base_queued merge train prerequisites (B-redproof-gitlab-train-prereqs)."""

from __future__ import annotations

import json
import types
from pathlib import Path

from ddflow.adapters import forge_gitlab


def _proc(stdout: str):
    return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def _gitlab(monkeypatch, payload: dict) -> forge_gitlab.GitLab:
    def run(repo, argv, *, timeout: int = 120):
        assert "projects/:id" in argv
        return _proc(json.dumps(payload))

    monkeypatch.setattr(forge_gitlab, "_run", run)
    return forge_gitlab.GitLab(Path("."))


def test_gitlab_base_queued_false_when_merged_results_pipelines_disabled(monkeypatch):
    """Non-FF merge trains require merged-results pipelines; if disabled, merges are not queued."""
    for method in ("merge", "rebase_merge"):
        gl = _gitlab(
            monkeypatch,
            {
                "merge_trains_enabled": True,
                "merge_pipelines_enabled": False,
                "merge_method": method,
            },
        )
        assert gl.base_queued("main") is False


def test_gitlab_base_queued_true_when_trains_and_merged_results_enabled(monkeypatch):
    gl = _gitlab(
        monkeypatch,
        {"merge_trains_enabled": True, "merge_pipelines_enabled": True},
    )
    assert gl.base_queued("main") is True


def test_gitlab_base_queued_true_when_ff_or_unknown_method_without_merged_results(monkeypatch):
    """FF trains (and unknown merge_method) stay conservative and report queued."""
    for payload in (
        {"merge_trains_enabled": True, "merge_pipelines_enabled": False, "merge_method": "ff"},
        {"merge_trains_enabled": True, "merge_pipelines_enabled": False},
    ):
        gl = _gitlab(monkeypatch, payload)
        assert gl.base_queued("main") is True


def test_gitlab_base_queued_true_when_merge_pipelines_omitted(monkeypatch):
    """If merge_pipelines_enabled is absent, stay conservative and treat train as active."""
    gl = _gitlab(monkeypatch, {"merge_trains_enabled": True})
    assert gl.base_queued("main") is True
