"""CI reproducibility: nothing the pipeline runs may float (MT-ci-self-pin).

A tool fetched unpinned (`uv run --with bandit`), a `uv run` that may rewrite the lock,
an advisory audit (`|| echo`), a moving base image or a tag-pinned action each make the
same commit pass on Monday and fail on Tuesday. These tests read the workflow and the
Dockerfile as text and fail naming the offending line, so a new unpinned tool cannot slip in.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
DOCKERFILE = ROOT / "Dockerfile"


def _code_lines(path: Path) -> list[tuple[int, str]]:
    out = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            out.append((n, stripped))
    return out


def _logical_commands(path: Path) -> list[tuple[int, str]]:
    """Code lines, one per shell command segment (split on newline, && and ;)."""
    return [(n, seg.strip()) for n, line in _code_lines(path) for seg in re.split(r"&&|;", line)]


def test_uv_run_with_tools_carry_an_exact_version() -> None:
    bad = []
    for n, line in _logical_commands(CI):
        for spec in re.findall(r"--with[ =](\S+)", line):
            if "==" not in spec:
                bad.append(f"ci.yml:{n}: --with {spec} has no ==version")
    assert not bad, "\n".join(bad)


def test_uv_run_is_locked_unless_it_has_no_project() -> None:
    bad = []
    for n, line in _logical_commands(CI):
        if re.search(r"\buv (run|export|sync)\b", line) and "--no-project" not in line:
            if "--locked" not in line and "--frozen" not in line:
                bad.append(f"ci.yml:{n}: `{line}` may rewrite uv.lock (add --locked)")
    assert not bad, "\n".join(bad)


def test_lock_file_is_checked_for_drift() -> None:
    assert re.search(r"\buv lock --check\b", CI.read_text()), "no `uv lock --check` step in ci.yml"


def test_pip_audit_is_blocking() -> None:
    bad = []
    lines = _code_lines(CI)
    for i, (n, line) in enumerate(lines):
        if "pip-audit" in line:
            window = " ".join(text for _, text in lines[i : i + 4])
            if "|| echo" in window or "|| true" in window:
                bad.append(f"ci.yml:{n}: pip-audit is advisory (|| echo / || true)")
    assert not bad, "\n".join(bad)
    assert any("pip-audit" in text for _, text in lines), "no pip-audit step"


def test_actions_are_pinned_by_commit_sha() -> None:
    bad = []
    for n, line in _code_lines(CI):
        m = re.match(r"-?\s*uses:\s*(\S+)@(\S+)", line)
        if m and not re.fullmatch(r"[0-9a-f]{40}", m.group(2)):
            bad.append(f"ci.yml:{n}: {m.group(1)}@{m.group(2)} is not a 40-hex sha")
    assert not bad, "\n".join(bad)


def test_dockerfile_base_images_carry_a_digest() -> None:
    bad = []
    for n, line in _code_lines(DOCKERFILE):
        m = re.match(r"FROM\s+(?:--\S+\s+)?(\S+)", line, re.I)
        if m and m.group(1) != "scratch" and "@sha256:" not in m.group(1):
            bad.append(f"Dockerfile:{n}: FROM {m.group(1)} has no @sha256 digest")
    assert not bad, "\n".join(bad)
