"""The `YamlIo` port and its default adapter: the ONE module that reads and writes YAML.

ddflow's own configuration is TOML; YAML appears only where an AGENT's config is YAML (Hermes
registers MCP servers in `config.yaml`, Goose and Cordis are YAML too). A caller that has to
write or read such a file takes this port, so PyYAML is imported here and nowhere else, and a
test swaps in `FakeYamlIo` (r-adapters).

Small on purpose: parse and render, nothing else. Layout-keeping edits of a person's file are
`ManagedFile`'s job (`ddflow.adapters.managed_files`); this port is for a file ddflow writes
whole, such as a lane's private home config.

PyYAML is a required dependency but is imported on first use, not at module level: running
ddflow or its hot commands must not load it (`tests/test_import_hygiene.py`).
"""

from __future__ import annotations

import importlib
from typing import Any, Protocol, runtime_checkable

from .ports import port


class YamlError(ValueError):
    """What a parse or render failure raises, from the adapter and the fake alike."""


@port
@runtime_checkable
class YamlIo(Protocol):
    """Parse and render YAML as plain data.

    Home: `ddflow.adapters.yamlio`. Single adapter; `yaml` is imported there alone.
    """

    def loads(self, text: str) -> Any:
        """The data `text` holds (``None`` for an empty document); `YamlError` when it is not
        YAML or names a tag (only plain data is read, never an object)."""

    def dumps(self, data: Any) -> str:
        """``data`` as block-style YAML in insertion order, ending in a newline; a tuple is a
        list. `YamlError` for a value with no YAML form."""


def _yaml() -> Any:
    """The `yaml` module, imported on first use (see the module docstring). ``import_module``
    rather than an ``import`` statement, as `adapters.templates` does for jinja2: this is not a
    deferred-import site for the P-unify ratchet, it is the lazy load `test_import_hygiene`
    requires."""
    return importlib.import_module("yaml")


def _plain(value: Any) -> Any:
    """``value`` with every tuple a list: ``safe_dump`` has no form for a tuple, and a
    descriptor's argv is one."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


class YamlLibIo:
    """The default `YamlIo`: PyYAML's ``safe_load`` and ``safe_dump``."""

    def loads(self, text: str) -> Any:
        yaml = _yaml()
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise YamlError(str(exc)) from exc

    def dumps(self, data: Any) -> str:
        yaml = _yaml()
        try:
            return yaml.safe_dump(
                _plain(data), sort_keys=False, default_flow_style=False, allow_unicode=True
            )
        except yaml.YAMLError as exc:
            raise YamlError(str(exc)) from exc


#: The one default adapter callers look up instead of importing `YamlLibIo` at the call site
#: (r-swap-seam): a caller takes the port as an argument, or reads `DEFAULT` here; in a test
#: pass `FakeYamlIo`.
DEFAULT: YamlIo = YamlLibIo()
