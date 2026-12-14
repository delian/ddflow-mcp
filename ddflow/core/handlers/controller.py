"""The fold of the `controller.*` kinds: the registry of control sessions (CM-ctl-kinds).

A controller is a control session of one clone. `services.controllers` reads these events
itself (the registry is a pure function of the log); nothing in the folded state changes. Pure."""

from __future__ import annotations

from ..events import Event
from ..records import State


def h_controller_record(st: State, ev: Event) -> None:
    """Nothing to fold: the registry reads these events directly."""


# first writer: services/controllers.py (CM-ctl-kinds: written only when a caller asks; the hook
# and command wiring is CM-ctl-wiring); read by `controllers.registry`, folded into nothing
CONTROLLER_HANDLERS = {
    "controller.started": h_controller_record,
    "controller.heartbeat": h_controller_record,
    "controller.ended": h_controller_record,
    "controller.handed_off": h_controller_record,
}
