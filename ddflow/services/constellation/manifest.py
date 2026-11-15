"""Reading and writing the committed manifest file.

The file is a list of ``[[member]]`` tables (`core.constellation`). It is read with the TOML port
and written whole, atomically, with its leading comment lines kept: a hand-written header is
the operator's. A file that does not parse, or holds a bad entry, is never overwritten: the
reader raises `ManifestError` naming the file and the entry, and the caller refuses to write.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters.toml import DEFAULT as TOML
from ...adapters.toml import TomlError
from ...config import Config
from ...core import constellation as CC
from ...infra.fsio import replace_text

#: What a new file starts with: the one place that says what the file is.
HEADER = (
    "# The constellation manifest: the sibling projects this one works with.\n"
    "# One [[member]] each: name, remote, role (provider, consumer, both, spec-only) and\n"
    "# trust (own, org, external). Change it with `ddflow constellation add|edit|remove`,\n"
    "# or by hand and then `ddflow constellation sync`. It holds pointers, never content.\n"
)


class ManifestError(ValueError):
    """The manifest cannot be read or placed."""


def manifest_path(repo: Path | str, cfg: Config) -> Path:
    """The manifest file; ManifestError when the knob names a place outside the project."""
    root = Path(repo).resolve()
    path = (root / cfg.constellation.manifest).resolve()
    if not path.is_relative_to(root):
        raise ManifestError(
            f"[constellation].manifest {cfg.constellation.manifest!r} is not inside the "
            "project: the manifest is a file of this repository"
        )
    return path


def load(repo: Path | str, cfg: Config) -> list[CC.Member]:
    """Every member the file holds (none when there is no file). Raises ManifestError, naming
    the file, for text that is not TOML, an entry that is not a member, or a member twice."""
    path = manifest_path(repo, cfg)
    if not path.exists():
        return []
    try:
        table = TOML.read(path)
    except (OSError, TomlError) as exc:
        raise ManifestError(f"{path.name}: cannot be read: {exc}") from None
    entries = table.get("member", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ManifestError(f"{path.name}: `member` must be a list of [[member]] tables")
    members: list[CC.Member] = []
    seen: set[str] = set()
    for raw in entries:
        try:
            m = CC.from_table(
                raw,
                default_name=cfg.constellation.default_name,
                default_trust=cfg.constellation.default_trust,
            )
        except ValueError as exc:
            raise ManifestError(f"{path.name}: {exc}") from None
        if m.id in seen:
            raise ManifestError(f"{path.name}: member {m.id!r} is listed twice")
        seen.add(m.id)
        members.append(m)
    return members


def _header(path: Path) -> str:
    """The comment lines (and blank lines among them) the file opens with, else `HEADER`."""
    if not path.exists():
        return HEADER
    lead: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            break
        lead.append(line)
    text = "\n".join(lead).rstrip("\n")
    return text + "\n\n" if text.strip() else ""


def write(repo: Path | str, cfg: Config, members: list[CC.Member]) -> Path:
    """Write ``members`` as the manifest (atomically); the file's header comments stay."""
    path = manifest_path(repo, cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = CC.render(members)
    head = _header(path)
    replace_text(path, (head + body).rstrip("\n") + "\n" if members else head.rstrip("\n") + "\n")
    return path
