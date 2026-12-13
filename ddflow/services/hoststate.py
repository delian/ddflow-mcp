"""Where this user's host-wide state lives, from wherever ddflow is running.

The suite lock, the endpoint and GPU slots, the usage samples and the self-upgrade record belong
to the operator on this host, not to a process's HOME: a lane runs with a private one, and a lock
under it is a lock nobody else sees (B-lane-home-host-wide-locks).

Order: ``XDG_STATE_HOME`` when this process has one (a person, a test or a rehearsal chose it),
else ``DDFLOW_HOST_STATE_HOME`` (the launcher hands a lane its own answer, so a custom
``XDG_STATE_HOME`` the lane does not inherit is not lost), else ``.local/state`` under the
operator's home (`operator_home`: ``DDFLOW_OPERATOR_HOME``, else ``HOME``)."""

from __future__ import annotations

from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from .approvals._harness_scan import operator_home

HOST_STATE_ENV = "DDFLOW_HOST_STATE_HOME"


def state_home() -> Path:
    """The state base directory (the caller appends ``ddflow/...``)."""
    named = ENV.get("XDG_STATE_HOME") or ENV.get(HOST_STATE_ENV)
    if named:
        return Path(named)
    return Path(operator_home() or Path.home()) / ".local" / "state"
