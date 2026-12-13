"""Where this user's host-wide state lives, from wherever ddflow is running.

The suite lock, the endpoint and GPU slots, the usage samples and the self-upgrade record belong
to the operator on this host, not to a process's HOME: a lane runs with a private one, and a lock
under it is a lock nobody else sees (B-lane-home-host-wide-locks).

Order: ``XDG_STATE_HOME`` when this process has one (a person, a test or a rehearsal chose it),
else ``DDFLOW_HOST_STATE_HOME`` (the launcher hands a lane its own answer, so a custom
``XDG_STATE_HOME`` the lane does not inherit is not lost), else ``.local/state`` under the
operator's home (`operator_home`: ``DDFLOW_OPERATOR_HOME``, else ``HOME``, else the account's).

Ports and adapters: a path policy of the service layer, no new port. The environment is read
through the ``env`` port (`ddflow.adapters.env`) and the account home through the ``platform``
port, inside `operator_home`."""

from __future__ import annotations

from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from .approvals._harness_scan import operator_home

HOST_STATE_ENV = "DDFLOW_HOST_STATE_HOME"


def state_home() -> Path:
    """The state base directory (the caller appends ``ddflow/...``), always absolute.
    ``RuntimeError`` when no absolute one can be told: a relative path would be a lock only
    this working directory sees."""
    for name in ("XDG_STATE_HOME", HOST_STATE_ENV):
        named = Path(ENV.get(name) or "")
        if named.is_absolute():  # the XDG specification: a relative value is ignored
            return named
    home = Path(operator_home())
    if not home.is_absolute():
        raise RuntimeError("no absolute home directory: set XDG_STATE_HOME to place ddflow's state")
    return home / ".local" / "state"
