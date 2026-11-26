"""The service side of the job schema extension (SJ-fields): what the pure core cannot know.

`core/schedule_fields` validates shape and bounds with no I/O. Three answers need more than the core
knows: whether an IANA zone NAME exists (the host's tz database, read through `zoneinfo`), whether a
`when` condition compiles against the registered facts (`jobwhen_grammar.check`: the fact registry is
a service), and which layer a definition's source belongs to (`layer_of_source`, pure, re-exported
here for the loaders). This module supplies them and gives `services.schedule` one call that checks
the new fields.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from typing import Any
from zoneinfo import available_timezones

from ..core import schedule_fields as CORE
from ..core.schedule_fields import DERIVED_FIELDS, layer_of_source
from . import jobwhen_grammar as JG

__all__ = ["DERIVED_FIELDS", "layer_of_source", "normalize", "zone_ok"]


@lru_cache(maxsize=1)
def _zones() -> frozenset[str]:
    return frozenset(available_timezones())


def zone_ok(name: str) -> bool:
    """Whether ``name`` is a zone of this host's tz database. UTC is always one. When the host has
    no tz database at all (a bare container), a well-formed name cannot be checked and is taken as
    given: the schedule evaluator then reports the zone unavailable rather than guessing."""
    zones = _zones()
    return name == "UTC" or not zones or name in zones


def normalize(
    spec: Mapping[str, Any], *, partial: bool = False, author: str = "person"
) -> tuple[dict[str, Any], list[str]]:
    """The new fields of ``spec`` checked against this host (see `core.schedule_fields.normalize`).
    The caller (`services.schedule`) has already required a cadence or a trigger."""
    return CORE.normalize(
        spec,
        partial=partial,
        author=author,
        zone_ok=zone_ok,
        cadence_ok=True,
        when_check=JG.check,
    )
