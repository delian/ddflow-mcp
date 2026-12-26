"""Which source `FOLD_REV` was declared for (PS-fold-rev-guard).

The index is keyed on `FOLD_REV`, so code that folds differently under the same value would read
and publish an index that is wrong for everybody. `fold_sources.txt` records a hash of each file
of the packages that read, fold and project the log: all of them, because the fold loads some
lazily and finds others by name, which following imports does not see. Code that is not what was
recorded gets an index of its own (`code_fingerprint`). Written by `scripts/ci/fold-rev`, checked
by a test.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters.digest import content_digest

RECORD = "ddflow/infra/store/fold_sources.txt"
OWNERS = ("ddflow/core", "ddflow/infra/log", "ddflow/infra/store", "ddflow/templates/events")
_ROOT = Path(__file__).resolve().parents[3]


def file_hash(path: Path) -> str:
    """The file's content, whatever line ends its checkout has; "" when it cannot be read."""
    try:
        return content_digest(path.read_bytes().replace(b"\r\n", b"\n"), length=16)
    except OSError:
        return ""


def recorded(root: Path = _ROOT) -> dict[str, str]:
    """path -> hash. Two lines for each file, so that two branches which change neighbours in the
    list still merge."""
    text = (root / RECORD).read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines() if line.strip() and line[0] != "#"]
    return dict(zip(lines[::2], lines[1::2], strict=True))


def render(hashes: dict[str, str]) -> str:
    head = "# Written by scripts/ci/fold-rev: the source FOLD_REV was declared for.\n"
    return head + "".join(f"{path}\n  {hashes[path]}\n" for path in sorted(hashes))


def sources(root: Path = _ROOT) -> dict[str, str]:
    """path -> hash of every file that decides what an index holds, as it is now."""
    found = (
        p for owner in OWNERS for p in (root / owner).rglob("*") if p.suffix in (".py", ".toml")
    )
    return {p.relative_to(root).as_posix(): file_hash(p) for p in found}


def changed(root: Path = _ROOT) -> dict[str, str]:
    """The files that are not what was recorded, new and missing ones too; when the record cannot
    be read, it and all of them. With what each holds now ("": gone, or unreadable)."""
    try:
        want = recorded(root)
    except (OSError, ValueError):
        want = {RECORD: "unreadable"}
    have = sources(root)
    paths = sorted(want.keys() | have.keys())
    return {p: have.get(p, "") for p in paths if want.get(p) != have.get(p)}
