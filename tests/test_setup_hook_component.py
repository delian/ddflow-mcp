"""B42077e0ffd: the setup-hook agent component stays split behind the existing surface."""

from __future__ import annotations

import importlib
from pathlib import Path

from ddflow.config import Config

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "ddflow/api/setup/hooks.py"
AGENT_HOOKS = HOOKS.with_name("hooks_agents.py")
LIMIT = Config().quality.max_file_bytes
GOVERNS = ("ddflow/api/setup/hooks.py", "ddflow/api/setup/hooks_agents.py")
MOVED_HELPERS = (
    "_harness_hooks",
    "_hook_line",
    "_hook_remedy",
    "_hook_spec",
    "_hooks_status",
    "_precompact_line",
    "_pretool_line",
    "_prompt_hook_line",
    "_state_line",
)
RETAINED_LEGACY_HELPERS = ("_agent_hooks", "_agent_hooks_outcome")
PACKAGE_HELPERS = (
    "_agent_hooks",
    "_agent_hooks_outcome",
    "_harness_hooks",
    "_hook_line",
    "_hook_remedy",
    "_hooks_status",
    "_precompact_line",
    "_pretool_line",
    "_prompt_hook_line",
    "_state_line",
)


def _modules():
    assert AGENT_HOOKS.is_file(), (
        "B42077e0ffd: move the cohesive agent install/status helpers out of hooks.py; "
        "do not raise the size limit or add a baseline"
    )
    surface = importlib.import_module("ddflow.api.setup.hooks")
    component = importlib.import_module("ddflow.api.setup.hooks_agents")
    return surface, component


def test_agent_hook_helpers_move_to_one_component_behind_the_existing_bindings():
    from ddflow.api import setup as package

    surface, component = _modules()
    assert package.hooks is surface.hooks
    assert surface.hooks.__module__ == "ddflow.api.setup.hooks"
    for name in PACKAGE_HELPERS:
        assert getattr(package, name) is getattr(surface, name), name
    for name in MOVED_HELPERS:
        assert getattr(surface, name) is getattr(component, name), name
        assert getattr(component, name).__module__ == component.__name__, name
    for name in RETAINED_LEGACY_HELPERS:
        assert getattr(surface, name).__module__ == surface.__name__, name


def test_agent_hook_status_rendering_keeps_its_existing_surface_semantics():
    surface, component = _modules()
    assert surface._hook_line(
        "pre-commit", type("Armed", (), {"via": "ddflow", "detail": "owned"})()
    ) == ("pre-commit hook: installed -- owned")
    assert surface._hook_line is component._hook_line


def test_setup_hook_modules_stay_under_the_unchanged_file_size_limit():
    for path in (HOOKS, AGENT_HOOKS):
        assert path.is_file(), f"B42077e0ffd: missing split component {path.name}"
        assert path.stat().st_size < LIMIT, (
            f"B42077e0ffd: {path.relative_to(ROOT)} is {path.stat().st_size} bytes, "
            f"at or over the unchanged {LIMIT}-byte limit"
        )
