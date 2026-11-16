"""Upcaster round-trip, as a property (B-gap-fold-properties; D-compat).

The fold reads every event in the current shape of its kind (`core.upcasters.upcast`),
and the compatibility contract pins field/type changes behind a version bump with an
upcaster per step. Nothing has changed shape yet, so `UPCASTERS` is EMPTY and this test
is VACUOUS on purpose: it pins that a version-1 event is the identity case (`upcast`
returns the same object). It is a tripwire: the day the FIRST upcaster is registered
here, its round-trip on stored sample events from every schema version must become a
real test, not a `UPCASTERS == {}` assertion.

The round-trip itself (registering a step and folding through it) is
`tests/test_event_upcasters.py`; this file only guards the boundary this task's scope
named.
"""

from __future__ import annotations

from ddflow.core import upcasters as U
from ddflow.core.events import Event


def test_no_upcaster_is_registered_yet_this_is_the_tripwire():
    """Empty today. When the first payload changes shape, this fails loudly and the
    round-trip samples must be added instead of this assertion."""
    assert U.UPCASTERS == {}, "payload shapes have changed: add round-trip sample tests"
    assert U.PAYLOAD_VERSIONS == {}, "payload shapes have changed: add round-trip sample tests"


def test_version_1_event_upcasts_as_the_identity():
    """An unstamped payload is already the current shape: `upcast` returns the SAME
    object, so the fold pays nothing for the common case and no step may be missing."""
    ev = Event(kind="task.added", subject="T1", data={"title": "x"}, agent="a1", lamport=1)
    assert U.upcast(ev) is ev


def test_upcast_preserves_the_event_id():
    """Upcasting (even the identity case) must keep the id: it is the content address of
    what was written, and contest resolutions cite it."""
    ev = Event(
        kind="task.added",
        subject="T1",
        data={"title": "x"},
        agent="a1",
        lamport=1,
        id="e0123456789abc",
    )
    assert U.upcast(ev).id == ev.id
