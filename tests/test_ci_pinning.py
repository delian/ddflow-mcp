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
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            out.append((n, stripped))
    return out


def _logical_lines(path: Path) -> list[tuple[int, str]]:
    """Shell statements: backslash continuations joined, NOT split on && / || / ;, so a
    failure-masking `|| echo` stays attached to the command it masks."""
    out: list[tuple[int, str]] = []
    pending, start = "", 0
    for n, line in _code_lines(path):
        if not pending:
            start = n
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        out.append((start, pending + line))
        pending = ""
    if pending:  # an unterminated continuation at end of input is still a statement
        out.append((start, pending.strip()))
    return out


def _logical_commands(path: Path) -> list[tuple[int, str]]:
    """Shell commands: each statement split on && and ; (not on ||)."""
    return [
        (n, seg.strip())
        for n, full in _logical_lines(path)
        for seg in re.split(r"&&|;", full)
        if seg.strip()
    ]


def test_uv_run_with_tools_carry_an_exact_version() -> None:
    bad = []
    for n, line in _logical_commands(CI):
        for spec in (q.strip("\"'") for q in re.findall(r"--with[ =](\S+)", line)):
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
    cmds = [
        full for _, full in _logical_lines(CI) if re.match(r"(run:\s*)?uv lock --check\b", full)
    ]
    assert cmds, "no `uv lock --check` command in ci.yml"
    assert not any("||" in c for c in cmds), "`uv lock --check` must block, not be masked by ||"


def _pip_audit_statements() -> list[tuple[int, str]]:
    return [
        (n, c)
        for n, c in _logical_lines(CI)
        if re.search(r"(^|\s)pip-audit\s", c) and "name:" not in c.split("pip-audit")[0]
    ]


def test_pip_audit_is_blocking() -> None:
    """Deliberately conservative: `set +e`, `set +o errexit` and any `continue-on-error` but a literal false
    are refused anywhere in ci.yml, not only around pip-audit, so no step of the pinned
    pipeline can be turned advisory by a neighbour's setting."""
    cmds = _pip_audit_statements()
    assert cmds, "no pip-audit command in ci.yml"
    bad = [f"ci.yml:{n}: pip-audit is advisory ({c})" for n, c in cmds if "||" in c]
    bad += [
        f"ci.yml:{n}: `{c}` turns errors off, so pip-audit cannot fail the job"
        for n, c in _logical_commands(CI)
        if re.match(r"set\s+\+(e\b|o\s+errexit\b)", c)
    ]
    bad += [
        f"ci.yml:{n}: `{line}` lets a failing step pass"
        for n, line in _code_lines(CI)
        if re.match(r"continue-on-error:\s*(?!false\b)", line)
    ]
    assert not bad, "\n".join(bad)


def test_pip_audit_audits_the_runtime_set_only() -> None:
    exports = [(n, c) for n, c in _logical_commands(CI) if re.search(r"\buv export\b", c)]
    assert exports, "no `uv export` feeding pip-audit in ci.yml"
    bad = [
        f"ci.yml:{n}: `{c}` must pass --no-dev (before any ||) and must not be masked by ||"
        for n, c in exports
        if "--no-dev" not in c.split("||")[0] or "||" in c
    ]
    assert not bad, "\n".join(bad)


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
        if (
            m.group(1) != "scratch"
            and m.group(1).lower() not in stages
            and "@sha256:" not in m.group(1)
        ):
            bad.append(f"Dockerfile:{n}: FROM {m.group(1)} has no @sha256 digest")
        if m.group(2):  # a stage name counts only AFTER its own FROM line is judged
            stages.add(m.group(2).lower())
    assert not bad, "\n".join(bad)
