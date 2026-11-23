"""Who is attaching: the owner and epoch a client states to a supervisor (RS-pty-supervisor).

The supervisor is the resource that checks the epoch (a fencing token); this module is where a
ddflow command works out what to present. The control session this command runs under
(`services/lanes/owner.current_instance`) and the lane's current owner record (the event log) give
three cases: the session IS the lane's owner (it presents session and epoch), it owned the lane at an
older epoch and was fenced (refused here, before connecting, with the log's own wording; `[lane_owner]
fence = off` only reports it), or it is a stranger or runs under no session (it presents epoch 0,
which the supervisor does not judge: a person at a shell may always attach).
"""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from ..lane_iolog_view import owner_of
from ..lanes import owner as OW
from .client import Hello


def hello_for(repo: Path, cfg: Config, lane: str, *, name: str, mode: str = "ro") -> Hello | str:
    """A `Hello` for ``lane``, or the reason this control session must not attach (it was fenced)."""
    here = OW.current_instance(cfg)
    if here is None:
        return Hello(mode=mode, name=name)
    got = owner_of(repo, cfg, lane)
    if got is None:  # the log cannot be read: present nothing rather than a guess
        return Hello(mode=mode, name=name)
    session, epoch, events = got
    if why := OW.fenced(events, cfg, lane, here):
        if OW.fence_refuses(cfg):
            return why
    if session and (session == here.session):
        return Hello(mode=mode, owner=session, epoch=epoch, name=name)
    return Hello(mode=mode, name=name)
