"""What killed writes left in `.ddflow/local`, and its removal (bug B-IDX-temp-leftovers)."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.fsio import unlink_unopened

#: The temporary file of an unfinished write (`fsio.atomic_write`: the target's name between
#: dots, twelve hex digits) of a document ddflow alone writes in `.ddflow/local`: a snapshot, the
#: shard marks, the lease clocks. Each is derived, and half of one is of use to nobody.
#: The operator allowed deleting exactly these (Qd37f301c7a, 2026-12-24): one of these names, older
#: than 7 days, and no program has the file open. Another name, a younger file or a weaker proof
#: needs a new answer.
_LOCAL_TEMP = re.compile(
    r"\.(read-snapshot(-[0-9a-f]{16})?\.bin|shard-marks|lease-live|lease-seen)\.[0-9a-f]{12}\.tmp"
)


def collect_dead_temps(local: Path, stale_days: float) -> None:
    """Remove the temporary files that killed writes of the documents named in `_LOCAL_TEMP`
    left in ``local`` (`.ddflow/local`), once untouched for 7 days, or ``stale_days`` when that is
    more, and only when no process has them open (Qd37f301c7a). Best effort.

    Age alone would take the file of a writer that is stopped, and a lock would say nothing
    about an older ddflow, which takes none: `unlink_unopened` asks the kernel. Where it
    cannot tell (not Linux, some network filesystems) the file stays. A writer has its file
    open until it is renamed, and never opens a name it did not just make up, so a closed
    one is dead. Left to the age alone: a writer on another machine, and one of an older
    ddflow, which closes first, stopped between the two."""
    cutoff = CLOCK.wall() - max(stale_days, 7) * 86400
    for f in local.glob(".*.tmp"):
        with contextlib.suppress(OSError):
            if _LOCAL_TEMP.fullmatch(f.name) and f.lstat().st_mtime < cutoff:
                unlink_unopened(f)
