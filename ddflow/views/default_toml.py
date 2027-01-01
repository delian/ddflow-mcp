"""The packaged defaults, `templates/default.d/`, generated from the declarations (CE-defaults-file).

Every knob is a field of one of `Config`'s section dataclasses and every default gate a
`GateDef`, so the files are rendered from exactly those: one per section and one per gate, for a
single file made every lane that added a setting collide (CFG-split-default-toml). They hold values
only: `ddflow config --explain` has what each one means. The `default-toml` pin keeps them
current; rewrite them with

    uv run python -m ddflow.views.default_toml          (--check: exit 1 when one is stale)

Ports and adapters: no new port. Reading goes through `config_sections/_layers` (the TOML port), writing
through `infra.fsio.atomic_write`.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from dataclasses import fields
from pathlib import Path

from ..config import Config
from ..config_sections._layers import PACKAGED_DIR, dropin_files
from ..infra.fsio import atomic_write
from ..infra.tomlcfg import value
from ..services.gates.defs import DEFAULT_GATES, GateDef

HEADER = """\
# ddflow's packaged defaults, the lowest config layer. GENERATED: do not edit, set yours in
# .ddflow/config.toml. Rewrite: `ddflow config defaults --write`. Meanings: `ddflow config --explain`.
"""

#: The first line of every file.
FILE_HEADER = "# GENERATED: do not edit. Rewrite: `ddflow config defaults --write`.\n"

#: How many stale files a check names; the rest it counts.
SHOWN = 5

#: Not written for a gate: its table name is its id, and `[gates].required` decides `required`.
_GATE_DERIVED = frozenset({"id", "required"})


def _gate_lines(gid: str, gate: GateDef) -> list[str]:
    """``[gate.<gid>]`` with what differs from a bare `GateDef`, as a project's overlay is."""
    bare = GateDef(id=gid)
    return [
        f"[gate.{gid}]",
        *(
            f"{f.name} = {value(getattr(gate, f.name))}"
            for f in fields(gate)
            if f.name not in _GATE_DERIVED and getattr(gate, f.name) != getattr(bare, f.name)
        ),
    ]


def parts() -> dict[str, str]:
    """File name -> its tables, in the order they are printed: a file per section of `Config`, then one
    per default gate. A new setting touches its own section's file and no other."""
    cfg = Config()
    out: dict[str, str] = {}
    for sec in cfg._sections():
        section = getattr(cfg, sec)
        lines = (f"{f.name} = {value(getattr(section, f.name))}" for f in fields(section))
        out[f"{sec}.toml"] = "\n".join((f"[{sec}]", *lines))
    out |= {f"gate-{gid}.toml": "\n".join(_gate_lines(gid, g)) for gid, g in DEFAULT_GATES.items()}
    return out


def _printed(bodies: Iterable[str]) -> str:
    return "\n\n".join((HEADER.rstrip("\n"), *bodies)) + "\n"


def render() -> str:
    """The whole catalogue as `ddflow config defaults` prints it."""
    return _printed(parts().values())


def files() -> dict[str, str]:
    """File name -> its text."""
    return {name: f"{FILE_HEADER}{body}\n" for name, body in parts().items()}


def on_disk() -> dict[str, str]:
    """File name -> its text as it is, `{}` when the folder cannot be listed; what is no regular file (a
    read could block on it) counts as missing. Undecodable bytes are replaced and an unreadable file
    is empty, so a damaged one reads as stale, hides no other, and the write that repairs it can run."""
    try:
        found = dropin_files(PACKAGED_DIR)
    except (OSError, RuntimeError):  # a permission error or a symlink loop: as good as missing
        return {}
    return {p.name: _text(p) for p in found}


def _text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return ""


def current() -> str:
    """What is on disk, joined as `render` joins it, "" when there is nothing."""
    have = on_disk()
    order = [n for n in parts() if n in have]
    order += [n for n in have if n not in order]
    bodies = (have[n].removeprefix(FILE_HEADER).rstrip("\n") for n in order)
    return _printed(bodies) if have else ""


def _leftovers() -> set[str]:
    """What lies in the folder and is no `*.toml` file: nothing reads it."""
    try:
        return {p.name for p in PACKAGED_DIR.iterdir()} - set(on_disk())
    except (OSError, RuntimeError):
        return set()


def stale() -> list[str]:
    """The files that are not what `files` says: changed, missing, or of no section or gate."""
    want, have = files(), on_disk()
    return sorted({n for n in {*want, *have} if want.get(n) != have.get(n)} | _leftovers())


def write() -> bool:
    """Rewrite the stale files and drop those nothing owns; whether anything changed."""
    want, wrong = files(), stale()
    for name in wrong:
        path = PACKAGED_DIR / name
        if name in want:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, want[name])
        else:
            path.unlink()
    return bool(wrong)


def main(argv: list[str]) -> int:
    """Rewrite the files, or with ``--check`` exit 1 when one is not what `files` says."""
    if "--check" in argv:
        if not (wrong := stale()):
            return 0
        more = f" and {len(wrong) - SHOWN} more" if len(wrong) > SHOWN else ""
        print(
            f"{PACKAGED_DIR} is stale at {', '.join(wrong[:SHOWN])}{more}: "
            "ddflow pins regenerate --only default-toml"
        )
        return 1
    print(f"{PACKAGED_DIR}: {'rewritten' if write() else 'current'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
