"""Which declared settings an agent may change alone (B17237b95aa): the reviewed list in
`templates/config_guard/free.toml`, and nothing else. A setting it does not name, known or not,
needs a person, so one added later is protected until somebody classifies it."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from ...adapters.toml import TomlLibIo

LIST = Path(__file__).resolve().parents[2] / "templates" / "config_guard" / "free.toml"


@lru_cache(maxsize=1)
def free() -> dict[str, frozenset[str]]:
    """``{section: its free knobs}``."""
    table = TomlLibIo().loads(LIST.read_text(encoding="utf-8"))
    return {section: frozenset(knobs) for section, knobs in table.items()}


def is_free(key: str) -> bool:
    section, _, knob = key.partition(".")
    return knob in free().get(section, ())
