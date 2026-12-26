"""Which source `FOLD_REV` was declared for (PS-fold-rev-guard).

The index is keyed on `FOLD_REV`, so code that folds differently under the same value would read
and publish an index that is wrong for everybody. `fold_sources.txt` records a hash of each file
the fold and the projection are made of; code that is not what was recorded gets an index of its
own (`code_fingerprint`). Written by `scripts/ci/fold-rev`, checked by a test.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters.digest import content_digest

RECORD = "ddflow/infra/store/fold_sources.txt"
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


def changed(root: Path = _ROOT) -> list[str]:
    """The files that are not what was recorded; the record itself when it cannot be read."""
    try:
        want = recorded(root)
    except (OSError, ValueError):
        return [RECORD]
    return [path for path, digest in want.items() if file_hash(root / path) != digest]
