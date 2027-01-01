"""Are the code and the config on disk still those this process started with? `config_sections` imports this before any
section, so the stamp is never younger than a section it stands for."""

from __future__ import annotations

from pathlib import Path

#: What decides which keys and values this code knows: the config package, the plain modules its
#: checks import, and each reader of a table of the config files that asks `_is_code_tree`.
_READERS = ("config", "config_sections", "core", "services/companions/model.py",
            "services/gates/defs.py", "services/macros.py", "services/review/model.py")  # fmt: skip


def _stamp(tree: Path) -> frozenset[tuple[str, int, int, int]]:
    """Path, times and size of each file of `_READERS` in ``tree``, and of its committed config files
    (a merge may write them before the code that knows them); a missing one is not in it. The
    change time is among them: nobody sets that back, as a copy may the modification time."""
    out = set()
    places = [tree / "ddflow" / name for name in _READERS]
    files = [f for at in places for f in ([at] if at.suffix else at.glob("*.py"))]
    for f in [*files, *(tree / ".ddflow").glob("*.toml")]:
        try:
            st = f.stat()
        except OSError:
            continue
        out.add((str(f), st.st_mtime_ns, st.st_ctime_ns, st.st_size))
    return frozenset(out)


#: `<tree>/ddflow/config_sections/_loaded.py` -> `<tree>`.
_CODE_TREE = Path(__file__).resolve().parents[2]
_LOADED = _stamp(_CODE_TREE)


def outrun() -> bool:
    """Has the code or the config on disk changed since this process started? A merge does that under
    a running gate or merge, and leaves the version as it was: the config file it brings may set what
    this process has never heard of (B-merge-new-knob-valueerror). It cannot tell that from a typo
    made meanwhile, so either is a warning to the processes already running, and a typo is refused by
    the next one (operator, Qae816cd49d: "Warn in running processes")."""
    return _stamp(_CODE_TREE) != _LOADED
