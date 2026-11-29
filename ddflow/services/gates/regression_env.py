"""Environment isolation for fixed/pre-fix regression subprocesses."""

from __future__ import annotations

from pathlib import Path

from ...adapters.env import PATH_SEP
from ...infra import worktree as W


def _root_candidates(env: dict[str, str], cwd: Path) -> list[Path]:
    candidates: list[Path] = []
    launch = env.pop("DDFLOW_LAUNCH_ROOT", "").strip()
    if launch:
        try:
            candidates.append(Path(launch).resolve())
        except (OSError, RuntimeError):
            pass
    code_root = env.pop("__DDFLOW_REGRESSION_CODE_ROOT", "").strip()
    if code_root:
        try:
            root = Path(code_root).resolve()
            if root != cwd.resolve():
                candidates.append(root)
        except (OSError, RuntimeError):
            pass
    try:
        common = W.git(cwd, "rev-parse", "--git-common-dir")
        if common.ok and common.out.strip():
            common_path = Path(common.out.strip())
            if not common_path.is_absolute():
                common_path = cwd / common_path
            common_path = common_path.resolve()
            primary = common_path.parent if common_path.name == ".git" else common_path
            if primary.resolve() != cwd.resolve():
                candidates.append(primary)
    except (W.GitError, OSError, RuntimeError):
        pass
    return candidates


def isolate_regression_code_roots(env: dict[str, str], cwd: Path) -> None:
    """Remove caller code roots while preserving relative and unrelated entries."""
    candidates = _root_candidates(env, cwd)
    raw = env.get("PYTHONPATH")
    if raw is None:
        return
    kept: list[str] = []
    for entry in raw.split(PATH_SEP):
        if not entry:
            kept.append(entry)
            continue
        entry_path = Path(entry)
        if not entry_path.is_absolute():
            kept.append(entry)
            continue
        try:
            resolved = entry_path.resolve()
        except (OSError, RuntimeError):
            kept.append(entry)
            continue
        if any(resolved == root or root in resolved.parents for root in candidates):
            continue
        kept.append(entry)
    if kept:
        env["PYTHONPATH"] = PATH_SEP.join(kept)
    else:
        env.pop("PYTHONPATH", None)
