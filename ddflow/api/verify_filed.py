"""`ddflow verify-filed`: read what a report says was filed back from the state.

Exit vocabulary: 0 every expectation is OK, 1 some are MISSING or WRONG, 2 it could not
run (the log or the manifest is unreadable), 3 refused (nothing asked or both ids and a
manifest, more records than `[verify].filed_max_records`). Rule r-never-trust-reports.
"""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..services import verify_filed as VF
from ._base import _load

KIND = "verify.filed"


def verify_filed(
    repo: Path,
    *,
    ids: list[str] | tuple[str, ...] = (),
    manifest: str = "",
    kind: str = "",
    phase: str = "",
    tags: list[str] | tuple[str, ...] = (),
    agent: str = "",
) -> O.Outcome:
    """Check ``ids`` (each must exist, and carry ``kind``/``phase``/``tags`` when given) or
    the records of ``manifest`` (a TOML or JSON file, relative to the repo) against the state."""
    ids = [i for raw in ids for i in str(raw).replace(",", " ").split()]
    if bool(ids) == bool(manifest):
        return O.refused(KIND, "give record ids, or --manifest FILE, not both and not neither")
    if manifest and (kind or phase or tags):
        return O.refused(KIND, "kind, phase and tags apply to ids; a manifest states its own")
    try:
        _log, cfg, st = _load(repo, agent)
    except (OSError, ValueError, TimeoutError) as e:  # an unreadable log or a lock timeout
        return O.nothing(KIND, f"cannot read the state, so nothing was verified: {e}")
    try:
        if manifest:
            path = Path(manifest)
            exps = VF.load(path if path.is_absolute() else Path(repo) / path)
        else:
            exps = VF.expectations(ids, kind=kind, phase=phase, tags=tags)
    except VF.ManifestError as e:
        return O.nothing(KIND, str(e))
    cap = cfg.verify.filed_max_records
    if cap > 0 and len(exps) > cap:
        return O.refused(KIND, f"{len(exps)} records exceed [verify].filed_max_records = {cap}")
    res = VF.check(st, exps, needs_match=cfg.verify.filed_needs_match)
    data = {**res.as_data(), "text": VF.render(res)}
    if res.all_ok:
        return O.ok(KIND, **data)
    return O.Outcome(
        kind=KIND,
        data=data,
        exit=O.FAIL,
        reason=data["text"],
    )
