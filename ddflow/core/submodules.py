"""Globs against submodule paths: which leases cross a repository boundary (CN-submodule-detect).

Pure: submodule paths come in as strings (the services read them from git). A glob is read
the way the lease conflict detector reads it (`core.globs`), so "could this glob match a file
under the submodule" is the same approximate question `overlap` answers for two leases.

Three relations of a glob ``g`` to a submodule ``S``:

* clear: it cannot name a file under ``S``;
* inside: it names only files under ``S`` (``S`` itself, or a path below it): work in the
  OTHER repository, and not a crossing on its own;
* spans: it can name files under ``S`` and outside it (``**``, ``vendor/**`` over
  ``vendor/lib``): a crossing.

A lease whose globs are inside ``S`` for some and clear of it for others is a crossing too
("mixed"): one lease, two repositories.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from . import globs as GL


@dataclass(frozen=True)
class Crossing:
    glob: str
    submodule: str
    #: ``spans``: the glob itself reaches both sides; ``mixed``: the glob is inside the
    #: submodule while another glob of the same lease is outside it.
    kind: str = "spans"

    def text(self) -> str:
        if self.kind == "mixed":
            return (
                f"{self.glob!r} is inside the submodule {self.submodule}, a separate "
                f"repository, while the lease also names files outside it"
            )
        return (
            f"{self.glob!r} can name files inside the submodule {self.submodule}, a separate "
            f"repository, and files outside it"
        )


def _norm(glob: str) -> str:
    return glob.lstrip("/").rstrip("/")


def literal(path: str) -> str:
    """``path`` as a glob that matches only itself: a submodule's directory name may hold
    ``?``, ``*`` or ``[``, which `core.globs` would read as wildcards."""
    return "".join(f"[{c}]" if c in "*?[" else c for c in path)


def _is_inside(glob: str, sub: str) -> bool:
    """Is every file ``glob`` names under ``sub``? Only when the glob spells the submodule's
    path as it is spelled (a wildcard in it is not the submodule's own character)."""
    g, w = _norm(glob), literal(sub)
    return g == w or g.startswith(w + "/")


def _spans(glob: str, sub: str) -> bool:
    return not _is_inside(glob, sub) and GL.overlap(_norm(glob), literal(sub) + "/**")


def inside(globs: Iterable[str], subs: Iterable[str]) -> dict[str, list[str]]:
    """``{submodule: [the globs wholly inside it]}``; submodules with none are left out."""
    found: dict[str, list[str]] = {}
    globs = list(globs)  # read once per submodule: a one-shot iterator would run dry
    for sub in subs:
        mine = [g for g in globs if _is_inside(g, sub)]
        if mine:
            found[sub] = mine
    return found


def crossings(globs: Iterable[str], subs: Iterable[str]) -> list[Crossing]:
    """Every way ``globs`` (one lease) cross the boundary of one of ``subs``."""
    globs, subs = list(globs), [s.strip("/") for s in subs]
    out: list[Crossing] = []
    for sub in subs:
        for g in globs:
            if _spans(g, sub):
                out.append(Crossing(g, sub))
        inner = [g for g in globs if _is_inside(g, sub)]
        if inner and len(inner) < len(globs):
            out.extend(Crossing(g, sub, "mixed") for g in inner)
    return out
