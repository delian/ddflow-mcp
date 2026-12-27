"""A value that a config layer holds and its setting cannot take: refused, with the way out.

Every command refuses it, on purpose. `ddflow config` must not, or the command that repairs a file
cannot run (B-invalid-config-blocks-config-repair): it reads the files without such values
(`repairing`), says so, and judges what it writes as strictly as ever. A value from the environment
is in no file, so no command repairs it: it is refused there too.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

from ._env import variable
from ._errors import InvalidValue, Misplaced
from ._warn import warn_not_in_effect

_FILES = ("file", "local")
_repairing: ContextVar[bool] = ContextVar("ddflow_config_repairing", default=False)


@contextlib.contextmanager
def repairing(on: bool = True) -> Iterator[None]:
    """Within it, and with ``on``, a load leaves out what a config file cannot hold."""
    token = _repairing.set(on or _repairing.get())
    try:
        yield
    finally:
        _repairing.reset(token)


def leave_out(exc: InvalidValue, key: str, source: str, kept: bool) -> None:
    """``key``'s value from the layer ``source`` is no value: return to leave it out, or refuse.
    ``kept``: it is content that the text being judged only keeps, not what is written."""
    if isinstance(exc, Misplaced):  # no value repairs it, and its refusal says where it belongs
        raise exc
    if _repairing.get() and (source in _FILES or (kept and source == "check")):
        warn_not_in_effect(str(exc))
        return
    if source in _FILES:
        local = " --local" if source == "local" else ""
        raise InvalidValue(f"{exc}. Repair it with `ddflow config {key} VALUE{local}`") from exc
    if source == "env":
        raise InvalidValue(f"{exc}. Unset or correct {variable(key)}") from exc
    raise exc
