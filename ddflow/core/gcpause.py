"""Pause the cyclic garbage collector while a bulk of objects is built.

Reading and folding a big log allocates millions of long-lived container objects (216k events,
their payload dicts, the records folded from them), and every few hundred allocations the
collector re-examines the young generations and, now and then, the whole growing heap: 13 to
27% of a `ddflow brief` on a 216k-event log, none of it finding garbage, because nothing built
is dropped. Pausing it for the build and resuming it afterwards costs only the cycles that would
have been found meanwhile (there are none in a parse or a fold).

Never leaves the collector off: it is resumed on every exit, and left alone when something
else (a test, an embedding program) had already turned it off.
"""

from __future__ import annotations

import contextlib
import gc
from collections.abc import Iterator


@contextlib.contextmanager
def paused() -> Iterator[None]:
    """The cyclic collector is off inside the block, and back on after it if it was on before."""
    was_on = gc.isenabled()
    if was_on:
        gc.disable()
    try:
        yield
    finally:
        if was_on:
            gc.enable()
