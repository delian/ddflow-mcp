"""B-redproof-prsync-reruns: remember a standalone proof for the exact inputs it ran on.

`pr sync` is a new process at every call, and a request held on a red base is asked again each
time. A proof is a function of the head, the base tip it was merged with and the failures red on
that tip, so the same inputs need not run the suite again. Machine-local (`.ddflow/runs/<item>/`),
never committed; a run that could not be made is not remembered, and a record that cannot be read
is a miss.

Ports and adapters: a service over the `infra.fsio` port (read_json, replace_text,
ensure_ignored_dir) and the digest adapter; it knows nothing of the proof's type, which the caller
passes in."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import asdict, fields, is_dataclass
from pathlib import Path
from typing import Any

from ..adapters.digest import content_digest
from ..core import version
from ..infra import fsio
from . import mainwatch as MW
from .gates.defs import load_gates

_FILE = "red-proof-memo.json"
_RUNS = Path(".ddflow") / "runs"
#: Bump when what a proof decides, or the saved Proof, changes: older records then miss.
REVISION = 1


def _key(head: str, tip: str, red: Sequence[str], context: str) -> str:
    return content_digest("\0".join([head, tip, context, *sorted(red)]))


def _path(repo: Path, item: str) -> Path:
    return Path(repo) / _RUNS / item / _FILE


def _canon(value: object) -> object:
    """``value`` as JSON-native data that is the same in every process: sets as sorted lists,
    paths as text, dataclasses as their fields, all of it recursively. Anything else raises."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_canon(v) for v in value), key=_dump)
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):  # str(1) == "1": not injective
            raise TypeError("dict key")
        return {k: _canon(v) for k, v in value.items()}
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return _canon(asdict(value))
    raise TypeError(type(value).__name__)


def _dump(value: object) -> str:
    return json.dumps(value, sort_keys=True)


def run_context(cfg: object, gate: object, digests: object) -> str:
    """A fingerprint of what a proof depends on besides the head, tip and red ids. One that cannot
    be made the same in every process is "", which switches the memo off for that run."""
    try:
        text = _dump(_canon([REVISION, version.running(), cfg, gate, digests]))
    except (TypeError, ValueError, RecursionError):
        return ""
    return content_digest(text)


def recall(
    repo: Path, item: str, head: str, tip: str, red: Sequence[str], context: str, proof_type: type
) -> Any:
    try:
        row = fsio.read_json(_path(repo, item))
        if isinstance(row, fsio.Unreadable) or row.get("key") != _key(head, tip, red, context):
            return None
        names = {f.name for f in fields(proof_type)}
        data = {k: tuple(v) if isinstance(v, list) else v for k, v in row["proof"].items()}
        return proof_type(**{k: v for k, v in data.items() if k in names})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def remember(
    repo: Path, item: str, head: str, tip: str, red: Sequence[str], context: str, proof: Any
) -> None:
    try:
        fsio.ensure_ignored_dir(
            _path(repo, item).parent, comment="red-proof memo: machine-local, never committed"
        )
        text = _dump({"key": _key(head, tip, red, context), "proof": proof.evidence()})
        fsio.replace_text(_path(repo, item), text, fsync=False)
    except (OSError, TypeError, ValueError):
        pass  # a memo that was not written costs one more run, never a wrong answer


def prove_once(
    repo: Path,
    item: str,
    head: str,
    tip: str,
    red: Sequence[str],
    inputs: tuple[object, object, object],
    proof_type: type,
    unavailable: str,
    run: Callable[[], Any],
) -> Any:
    """The remembered proof for these inputs, else ``run()``, remembered unless it could not run.
    ``inputs``: the configuration, the unit_tests gate and the red digests the run depends on."""
    context = run_context(*inputs)
    if not context:
        return run()
    if (found := recall(repo, item, head, tip, red, context, proof_type)) is not None:
        return found
    proof = run()
    if proof.result != unavailable:
        remember(repo, item, head, tip, red, context, proof)
    return proof


def prove_forge(
    repo: Path,
    cfg: Any,
    item: str,
    head: str,
    tip: str,
    remote: Any,
    prove: Callable[..., Any],
    proof_type: type,
    unavailable: str,
    **run: Any,
) -> Any:
    """``prove`` the head against the remote ``tip`` (``remote``: its red state), once per input."""
    digests = MW.red_digests(repo, cfg, remote)
    inputs = (cfg, load_gates(repo, cfg).get(MW.UNIT_TESTS), digests)

    def go() -> Any:
        return prove(
            repo, cfg, source_sha=head, target_sha=tip, red_ids=remote.failing,
            red_digests=digests, **run,
        )  # fmt: skip

    return prove_once(repo, item, head, tip, remote.failing, inputs, proof_type, unavailable, go)
