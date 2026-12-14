"""The lease-API source scan (B-uni-lease-api), apart from `test_lease_api.py` so that every
selected ci can afford it: its input is the whole package, which no import closure reaches."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ALWAYS = True  # scans the whole package source: no import closure reaches it (Bc2e84ec92f)


def _clock_reads(root: Path, home: Path) -> list[str]:
    """`.expired(` calls outside the module that defines it."""
    return [
        f"{path.relative_to(root)}:{n}: {line.strip()}"
        for path in root.rglob("*.py")
        if path != home
        for n, line in enumerate(path.read_text("utf-8").splitlines(), 1)
        if re.search(r"\.expired\(", line) and "def expired" not in line
    ]


def _recorded_reads(root: Path) -> list[str]:
    """`.expired_at` read anywhere but core/ (which folds it) and services/leases/ (folded from
    services/leases.py), where a recorded expiry is the CAUSE of a refusal: elsewhere it is a
    liveness test."""
    bad = []
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).parts
        if "core" in parts or parts[:2] == ("services", "leases"):
            continue
        for n, line in enumerate(path.read_text("utf-8").splitlines(), 1):
            if ".expired_at" in line:
                bad.append(f"{path.relative_to(root)}:{n}: {line.strip()}")
    return bad


def _appends_a_lease_event(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value in {"lease.released", "lease.acquired"}
    )


def test_no_caller_outside_the_lease_modules_reads_the_clock_or_writes_a_release():
    """Every liveness question goes through `Lease.live`, every release through
    `services.leases`: a second copy of either is how three answers came to exist."""
    root = Path(__file__).resolve().parents[1] / "ddflow"
    home = root / "core" / "records" / "items.py"
    # The home defines `expired` and asks it exactly once, inside `live`.
    assert home.read_text("utf-8").count(".expired(") == 1
    bad = _clock_reads(root, home) + _recorded_reads(root)
    assert not bad, "use Lease.live(now, grace):\n" + "\n".join(bad)
    raw = [
        f"{path.relative_to(root)}:{node.lineno}"
        for path in root.rglob("*.py")
        if path.relative_to(root).parts[:2] != ("services", "leases")
        for node in ast.walk(ast.parse(path.read_text("utf-8")))
        if _appends_a_lease_event(node)
    ]
    assert not raw, f"append a lease.released/acquired through services.leases: {raw}"
