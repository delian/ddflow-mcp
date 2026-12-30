"""The shipped fake of the `PyCompiler` port."""

from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..pycompile import WarmResult
from . import fake


@fake
class FakePyCompiler:
    """An in-memory `PyCompiler`: no child process, nothing written. A module "exists" when
    `cwd` holds `<name>.py` or a package of it; `calls` records each request."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.envs: list[dict[str, str]] = []
        self.files: dict[Path, set[tuple[str, str]]] = {}

    def warm(
        self,
        python: str,
        *,
        cwd: Path,
        env: Mapping[str, str],
        modules: Sequence[str],
        timeout_s: float,
    ) -> WarmResult:
        self.calls.append((python, tuple(modules)))
        self.envs.append(dict(env))
        if not env.get("PYTHONPYCACHEPREFIX"):
            return WarmResult(error="no private pycache prefix")
        if Path(python).name != python and not (cwd / python).exists():  # a bare name is on PATH
            return WarmResult(error=f"FileNotFoundError: {python}")
        parts = {m: Path(cwd, *m.split(".")) for m in modules}
        missing = tuple(
            m for m, p in parts.items() if not (p.is_dir() or p.with_suffix(".py").is_file())
        )
        tag = str(sys.implementation.cache_tag)
        done = {(tag, str(parts[m])) for m in modules if m not in missing}
        self.files.setdefault(Path(env["PYTHONPYCACHEPREFIX"]), set()).update(done)
        return WarmResult(compiled=len(done), missing=missing, tag=tag)

    def held(self, prefix: Path) -> dict[str, int]:
        return dict(Counter(tag for tag, _ in self.files.get(prefix, ())))
