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

    def interpreter(
        self, words: Sequence[str], runner: str, cwd: Path, env: Mapping[str, str]
    ) -> str | None:
        """A word naming a python, else the tree's `.venv/bin/python` when that file exists."""
        named = next((w for w in words if Path(w).name.startswith("python")), "")
        venv = cwd / ".venv" / "bin" / "python"
        return named or (str(venv) if venv.is_file() else None)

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
        if not Path(python).exists():
            return WarmResult(error=f"FileNotFoundError: {python}")
        parts = {m: Path(cwd, *m.split(".")) for m in modules}
        missing = tuple(
            m for m, p in parts.items() if not (p.is_dir() or p.with_suffix(".py").is_file())
        )
        return WarmResult(compiled=len(modules) - len(missing), missing=missing)
