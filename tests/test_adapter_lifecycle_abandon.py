"""`LifecycleAbandon` conformance for the default port and its shipped fake."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.adapters import lifecycle_abandon as default_lifecycle
from ddflow.adapters.fakes.lifecycle_abandon import FakeLifecycleAbandon
from ddflow.adapters.lifecycle_abandon import LifecycleAbandon
from ddflow.core import outcome as O
from ddflow.core.records import State

_INERT_REPO = Path("/tmp/kilo/ddflow-lifecycle-abandon-port-no-such-item")


def lifecycle_cases(driver: LifecycleAbandon) -> None:
    """Both implementations refuse an absent item and reject a broken continuation."""
    out = driver.abandon(_INERT_REPO, "__missing_item__", agent="port-probe", reason="probe")
    assert out.exit != 0
    assert driver.dispose(out, None) is out
    with pytest.raises(RuntimeError, match="disposal continuation"):
        driver.dispose(O.Outcome(kind="item.abandoned"), State())
    with pytest.raises(RuntimeError, match="disposal continuation"):
        state = State()
        state._deferred_disposal = "not a callable"
        driver.dispose(O.Outcome(kind="item.abandoned"), state)


def _real(_monkeypatch):
    return default_lifecycle


CONFORMANCE = {"LifecycleAbandon": {"real": _real, "cases": lifecycle_cases}}


def test_default_adapter_conforms(monkeypatch):
    lifecycle_cases(_real(monkeypatch))


def test_fake_conforms_and_preserves_the_deferred_callback():
    fake = FakeLifecycleAbandon()
    state = State()
    out = fake.abandon(
        Path("/unused"), "example", agent="probe", reason="test", verified_state=state
    )

    assert out.exit == 0
    assert isinstance(fake, LifecycleAbandon)
    fake.dispose(out, state)
    assert fake.disposed == {"example"}
    assert fake.calls[0][:4] == ("abandon", "example", "test", "probe")
