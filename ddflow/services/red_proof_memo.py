"""B-redproof-prsync-reruns: remember a standalone proof for the exact inputs it ran on.

`pr sync` is a new process at every call, and a request held on a red base is asked again each
time. A proof is a function of the head, the base tip it was merged with and the failures red on
that tip, so the same inputs need not run the suite again. Machine-local (`.ddflow/runs/<item>/`),
never committed; a run that could not be made is not remembered, and a record that cannot be read
is a miss."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, fields, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..infra import fsio

if TYPE_CHECKING:
    from .red_proof import Proof

_FILE = "red-proof-memo.json"
_RUNS = Path(".ddflow") / "runs"


def _key(head: str, tip: str, red: Sequence[str], context: str) -> str:
    return hashlib.sha256("\0".join([head, tip, context, *sorted(red)]).encode()).hexdigest()


def _path(repo: Path, item: str) -> Path:
    return Path(repo) / _RUNS / item / _FILE


def recall(
    repo: Path, item: str, head: str, tip: str, red: Sequence[str], context: str
) -> Proof | None:
    from .red_proof import Proof

    try:
        row = fsio.read_json(_path(repo, item))
        if isinstance(row, fsio.Unreadable) or row.get("key") != _key(head, tip, red, context):
            return None
        names = {f.name for f in fields(Proof)}
        data = {k: tuple(v) if isinstance(v, list) else v for k, v in row["proof"].items()}
        return Proof(**{k: v for k, v in data.items() if k in names})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def remember(
    repo: Path, item: str, head: str, tip: str, red: Sequence[str], context: str, proof: Proof
) -> None:
    try:
        runs = fsio.ensure_ignored_dir(
            Path(repo) / _RUNS, comment="gate run output logs: machine-local, never committed"
        )
        (runs / item).mkdir(exist_ok=True)
        text = json.dumps({"key": _key(head, tip, red, context), "proof": proof.evidence()})
        fsio.replace_text(_path(repo, item), text, fsync=False)
    except (OSError, TypeError, ValueError):
        pass  # a memo that was not written costs one more run, never a wrong answer


def prove_once(
    repo: Path,
    item: str,
    head: str,
    tip: str,
    red: Sequence[str],
    context: str,
    unavailable: str,
    run: Callable[[], Proof],
) -> Proof:
    """The remembered proof for these inputs (``context``: everything else the run depends on:
    the configuration, the test command and the red digests), else ``run()``, remembered unless it could not run."""
    if (found := recall(repo, item, head, tip, red, context)) is not None:
        return found
    proof = run()
    if proof.result != unavailable:
        remember(repo, item, head, tip, red, context, proof)
    return proof


def _plain(value: object) -> object:
    """JSON-encodable and the same in every process: sets sorted, paths as text, dataclasses as
    their fields; anything else cannot be told apart across processes and raises."""
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=repr)
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(type(value).__name__)


def run_context(cfg: object, gate: object, digests: object) -> str:
    """A fingerprint of what a proof depends on besides the head, tip and red ids. One that cannot
    be made the same in every process is unique, so the memo misses instead of going stale."""
    try:
        text = json.dumps([cfg, gate, digests], sort_keys=True, default=_plain)
    except (TypeError, ValueError):
        return f"unstable-{uuid.uuid4().hex}"
    return hashlib.sha256(text.encode()).hexdigest()
