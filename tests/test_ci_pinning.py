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
    """Shell commands: backslash continuations joined, then split on && and ; (not on ||)."""
    out: list[tuple[int, str]] = []
    pending, start = "", 0
    for n, line in _code_lines(path):
        if not pending:
            start = n
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        full, pending = pending + line, ""
        out.extend((start, seg.strip()) for seg in re.split(r"&&|;", full) if seg.strip())
    return out


def test_uv_run_with_tools_carry_an_exact_version() -> None:
    bad = []
    for n, line in _logical_commands(CI):
        for spec in re.findall(r"--with[ =](\S+)", line):
            if not re.fullmatch(r"[A-Za-z0-9_.\[\]-]+==\d[A-Za-z0-9_.+!-]*", spec):
                bad.append(f"ci.yml:{n}: --with {spec} has no exact ==version")
    assert not bad, "\n".join(bad)


def test_uv_run_is_locked_unless_it_has_no_project() -> None:
    bad = []
    for n, line in _logical_commands(CI):
        if re.search(r"\buv (run|export|sync)\b", line) and "--no-project" not in line:
            if "--locked" not in line and "--frozen" not in line:
                bad.append(f"ci.yml:{n}: `{line}` may rewrite uv.lock (add --locked)")
    assert not bad, "\n".join(bad)


def test_lock_file_is_checked_for_drift() -> None:
    assert any(
        re.match(r"uv lock --check\b", cmd.removeprefix("run:").strip())
        for _, cmd in _logical_commands(CI)
    ), "no `uv lock --check` command in ci.yml"


def _pip_audit_commands() -> list[tuple[int, str]]:
    return [
        (n, c)
        for n, c in _logical_commands(CI)
        if re.search(r"(^|\s)pip-audit\s", c) and "name:" not in c.split("pip-audit")[0]
    ]


def test_pip_audit_is_blocking() -> None:
    cmds = _pip_audit_commands()
    assert cmds, "no pip-audit command in ci.yml"
    bad = [f"ci.yml:{n}: pip-audit is advisory ({c})" for n, c in cmds if re.search(r"\|\|", c)]
    assert not bad, "\n".join(bad)


def test_pip_audit_audits_the_runtime_set_only() -> None:
    text = " ".join(c for _, c in _logical_commands(CI))
    assert re.search(r"uv export\b[^|]*--no-dev", text), "the audit export must pass --no-dev"


def test_actions_are_pinned_by_commit_sha() -> None:
    bad = []
    for n, line in _code_lines(CI):
        m = re.match(r"-?\s*uses:\s*(\S+)@(\S+)", line)
        if m and not re.fullmatch(r"[0-9a-f]{40}", m.group(2)):
            bad.append(f"ci.yml:{n}: {m.group(1)}@{m.group(2)} is not a 40-hex sha")
    assert not bad, "\n".join(bad)


def test_dockerfile_base_images_carry_a_digest() -> None:
    bad = []
    stages: set[str] = set()
    for n, line in _code_lines(DOCKERFILE):
        m = re.match(r"FROM\s+(?:--\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
        if not m:
            continue
        if m.group(2):
            stages.add(m.group(2).lower())
        if (
            m.group(1) != "scratch"
            and m.group(1).lower() not in stages
            and "@sha256:" not in m.group(1)
        ):
            bad.append(f"Dockerfile:{n}: FROM {m.group(1)} has no @sha256 digest")
    assert not bad, "\n".join(bad)
