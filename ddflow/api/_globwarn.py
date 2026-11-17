"""The warnings about declared files that do not exist, for `claim` and `plan check`
(`[plan].warn_missing_globs`, DX-plan-globs-exist). Never a refusal."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from ..core.globs import inside
from ..infra import git as G
from ..services import globcheck as GC


def _directory(glob: str) -> bool:
    """Is ``glob`` a directory-level claim (has a wildcard)? A concrete file glob never
    'holds' a hot file, a `src/**` does."""
    return any(c in glob for c in "*?[")


def hot_file_warnings(cfg, globs: Iterable[str]) -> list[str]:
    """Warnings for a claim whose directory glob holds a hot file (the DX-lease-lazy-acquire
    amendment). Never a refusal: `[locks].hot_files` is populated by `LK-measure`, so the
    advice appears only once a hot file is known. A claim that holds every hot file is
    warned with the list; one that holds some is proposed the file-level alternative."""
    hot = sorted({h for h in cfg.locks.hot_files if isinstance(h, str) and h})
    dirs = [g for g in (g.rstrip("/") for g in globs) if _directory(g)]
    if not hot or not dirs:
        return []
    held = [h for h in hot if any(inside(h, d) for d in dirs)]
    if not held:
        return []
    if len(held) == len(hot):
        return [
            f"directory glob holds every hot file ({(', '.join(hot))}); claim the "
            "file-level globs instead"
        ]
    return [
        f"directory glob holds hot file(s) ({(', '.join(held))}); propose the file-level "
        "alternative"
    ]


def missing_globs(
    repo: Path, cfg, globs: Iterable[str], tracked: list[str] | None = None
) -> list[str]:
    """One sentence per literal glob in ``globs`` that names nothing in ``repo`` (see
    `services.globcheck`); [] when the knob is off or nothing is wrong. The repository's
    tracked files give the nearest paths; a path on disk counts as existing too."""
    globs = [g for g in globs if GC.literal(g.rstrip("/"))]
    if not globs or not cfg.plan.warn_missing_globs:
        return []
    if tracked is None:
        tracked = G.files(repo, "tracked") or []
    return [
        m.text() for m in GC.missing(globs, exists=lambda p: (repo / p).exists(), files=tracked)
    ]
