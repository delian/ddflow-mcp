"""The shipped fake of the `PyCompiler` port."""

from __future__ import annotations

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
        return WarmResult(compiled=len(modules) - len(missing), missing=missing)
