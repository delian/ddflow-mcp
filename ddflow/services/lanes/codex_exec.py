"""The headless `codex exec --json` lane for CI and cadence runs (FL-codex-exec).

One turn of Codex run as a child process: argv built from explicit settings, stdin closed
(`/dev/null`: with an open non-TTY stdin Codex waits for EOF), the JSON-lines stdout read into one
result (thread id, final message, usage, exit code). Facts: docs/ddflow/research/fleet-probe.md
(codex-cli 0.172.0): events `thread.started`, `turn.started`, `item.started|completed`,
`turn.completed {usage}`; resume is the subcommand `exec resume <thread_id>`; `exec` has no
`--ask-for-approval`, so the policy goes as `-c approval_policy=...`; `untrusted` is rejected.

Honest limits, never imitated: a running `exec` cannot be steered (`STEER` is unavailable); a
stream with no `turn.completed` is a failed run, never a quiet success.

SAFETY. `danger-full-access` is never a default: it needs `allow_full_access` set on the
settings (an explicit descriptor or lane setting, recorded in the lane's record through
`record()`) AND a working directory that is a linked git worktree. Anywhere else it is refused.
The auth files under CODEX_HOME are never read here.

Ports and adapters: this module is the service layer. It reaches the child process through
`adapters.proc.capture`, git through `adapters.git`, and the PATH lookup through `adapters.fs`;
the stream rules are data (`templates/streams.d`) read by the shared `stream_map` engine.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import fs as FS
from ...adapters import git as GIT
from ...adapters import proc as P
from ...core import outcome as O

#: The harness id: this module is `<harness>_exec`, so the name is read from it, not spelled again.
HARNESS = __name__.rpartition(".")[2].partition("_")[0]
#: Config keys that carry the lease-relevant limits; `config` may not set them, so the sandbox and
#: approval checks cannot be bypassed through the free-form `-c` pairs.
GUARDED_KEYS = frozenset(
    {
        "sandbox_mode",
        "approval_policy",
        "sandbox_workspace_write",
        "permissions",
        "default_permissions",
        "approvals_reviewer",
    }
)
#: A canonical bare dotted TOML key: no spaces, quotes or empty segments, so no alias of a guarded key.
_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*")
SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
FULL_ACCESS = "danger-full-access"
#: harness -> the flags a lane whose template says `full_access = true` gets instead of its
#: autonomy profile: the agent's own sandbox is off and it asks nobody. Never a shipped default.
FULL_ACCESS_FLAGS = {HARNESS: f"--sandbox {FULL_ACCESS} -c 'approval_policy=\"never\"'"}
#: Codex 0.172.0 rejects `untrusted` ("no longer supported"); these are the values seen valid.
APPROVAL_POLICIES = ("on-request", "never", "on-failure")
STEER = "unavailable: a headless exec run takes one turn from its argv and cannot be steered"
#: Terminal states of a run.
COMPLETED, FAILED, MISSING = "completed", "failed", "no-turn-completed"


class ExecRefused(ValueError):
    """The settings or directory are not allowed; the message says which and why."""


@dataclass(frozen=True)
class ExecSettings:
    """Every knob of one exec run. Nothing here is a hidden default of the harness."""

    binary: str = ""  #: absolute path, or "" for a PATH lookup of `codex`
    model: str = ""
    sandbox: str = "workspace-write"
    approval_policy: str = "never"  #: headless: nobody can answer a prompt
    allow_full_access: bool = False  #: the explicit opt-in `danger-full-access` needs
    config: Mapping[str, str] = field(default_factory=dict)  #: extra `-c key=value` pairs
    ephemeral: bool = False
    skip_git_repo_check: bool = False
    timeout_s: float | None = 3600.0

    def problems(self) -> list[str]:
        out = []
        if self.sandbox not in SANDBOXES:
            out.append(f"sandbox {self.sandbox!r} is not one of {', '.join(SANDBOXES)}")
        if self.approval_policy == "untrusted":
            out.append("approval_policy 'untrusted' is rejected by the CLI (0.172.0)")
        elif self.approval_policy not in APPROVAL_POLICIES:
            out.append(
                f"approval_policy {self.approval_policy!r}: use {', '.join(APPROVAL_POLICIES)}"
            )
        if self.sandbox == FULL_ACCESS and not self.allow_full_access:
            out.append("danger-full-access needs allow_full_access set explicitly on the lane")
        for key in self.config:
            if not _KEY.fullmatch(key):
                out.append(f"config key {key!r} is not a plain dotted key")
            elif key.split(".")[0] in GUARDED_KEYS:
                out.append(f"config key {key!r} is set by its own field, not by `config`")
        return out


def from_mapping(raw: Mapping[str, Any] | None) -> ExecSettings:
    """Settings from a descriptor or lane table; unknown keys are refused, not dropped."""
    raw = dict(raw or {})
    names = ExecSettings.__dataclass_fields__
    extra = sorted(set(raw) - set(names))
    if extra:
        raise ExecRefused(f"unknown exec setting(s): {', '.join(extra)}")
    kinds: dict[str, type | tuple] = {
        "binary": str,
        "model": str,
        "sandbox": str,
        "approval_policy": str,
        "config": Mapping,
        "timeout_s": (int, float, type(None)),
    }
    for name, val in raw.items():
        want = kinds.get(name, bool)  # every other knob is a flag
        if not isinstance(val, want) or (want is not bool and isinstance(val, bool)):
            raise ExecRefused(f"exec setting {name!r} has the wrong type: {type(val).__name__}")
    for k, v in (raw.get("config") or {}).items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ExecRefused("exec setting 'config' maps text keys to text values (TOML spelling)")
    return ExecSettings(**raw)


def _git(root: Path, *args: str) -> str:
    got = GIT.run(root, *args, timeout=20)
    return got.text() if got.ok else ""


def is_linked_worktree(path: Path) -> bool:
    """True when ``path`` is the root of a linked git worktree, as git itself says: the toplevel
    is ``path`` and the git dir differs from the common dir (a main checkout has them equal; a
    forged `.git` pointer file makes git fail). Text files on disk are never trusted."""
    root = Path(path).resolve()
    if not (root / ".git").is_file():
        return False
    top = _git(root, "rev-parse", "--show-toplevel")
    gdir = _git(root, "rev-parse", "--path-format=absolute", "--git-dir")
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return bool(top and gdir and common) and Path(top).resolve() == root and gdir != common


def binary_of(s: ExecSettings, *, which: Callable[[str], str | None] = FS.which) -> str:
    """The codex binary: the configured path, else a PATH lookup. "" when neither finds one."""
    if s.binary:
        return s.binary if Path(s.binary).is_absolute() else (which(s.binary) or "")
    return which(HARNESS) or ""


def argv(
    s: ExecSettings,
    *,
    cwd: Path,
    resume: str = "",
    output_file: str = "",
    binary: str = "",
) -> list[str]:
    """The argv of one run (no prompt: it is sent on stdin by the caller or is the last argument).

    Raises ExecRefused for settings that are not allowed or `danger-full-access` outside a
    linked worktree. ``resume`` is a thread id from an earlier `thread.started`.
    """
    bad = s.problems()
    if bad:
        raise ExecRefused("; ".join(bad))
    if s.sandbox == FULL_ACCESS and not is_linked_worktree(Path(cwd).resolve()):
        raise ExecRefused(f"danger-full-access is only allowed inside a git worktree, not {cwd}")
    cwd = Path(cwd).resolve()  # one absolute path for the check, -C and the child's cwd
    out = [binary or binary_of(s) or HARNESS, "exec", "--json", "-C", str(cwd), "-s", s.sandbox]
    out += ["-c", f"approval_policy={json.dumps(s.approval_policy)}"]
    if s.model:
        out += ["-m", s.model]
    if s.ephemeral:
        out.append("--ephemeral")
    if s.skip_git_repo_check:
        out.append("--skip-git-repo-check")
    if output_file:
        out += ["-o", output_file]
    for k, v in sorted(s.config.items()):
        out += ["-c", f"{k}={v}"]
    if resume:
        out += ["resume", resume]
    return out


def full_access_flags(harness: str, worktree: Path) -> str:
    """The autonomy flags of a ``full_access`` lane of ``harness`` in ``worktree``; ExecRefused
    for a harness with none, or a directory that is not an absolute linked git worktree."""
    flags = FULL_ACCESS_FLAGS.get(harness)
    if flags is None:
        raise ExecRefused(f"full_access is not supported for harness {harness!r}")
    if not Path(worktree).is_absolute():
        raise ExecRefused(f"full_access needs an absolute worktree path, not {str(worktree)!r}")
    if not is_linked_worktree(Path(worktree).resolve()):
        raise ExecRefused(f"full_access is only allowed inside a git worktree, not {worktree}")
    return flags


def record(s: ExecSettings, cwd: Path) -> dict[str, Any]:
    """What a lane's record keeps of the settings: the sandbox and, when it is the wide one, that
    it was explicitly allowed and where. Never a secret."""
    rec: dict[str, Any] = {
        "sandbox": s.sandbox,
        "approval_policy": s.approval_policy,
        "binary": s.binary or HARNESS,
    }
    if s.sandbox == FULL_ACCESS:
        rec["full_access"] = {"explicit": s.allow_full_access, "worktree": str(cwd)}
    return rec


@dataclass
class ExecResult:
    """What one run came to."""

    state: str = MISSING
    thread_id: str = ""
    final_message: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    error: str = ""
    exit_code: int | None = None
    events: int = 0
    skipped: int = 0

    @property
    def ok(self) -> bool:
        return self.state == COMPLETED and self.exit_code == 0

    def data(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "thread_id": self.thread_id,
            "final_message": self.final_message,
            "usage": self.usage,
            "error": self.error,
            "exit_code": self.exit_code,
            "events": self.events,
            "skipped": self.skipped,
        }


def _int_usage(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, int) and not isinstance(v, bool)}


def _event(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        ev = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return ev if isinstance(ev, dict) else None


def _fold(res: ExecResult, ev: dict) -> None:
    """Apply one event to ``res``; ``state`` holds "done" or FAILED while folding."""
    kind = ev.get("type")
    if kind == "thread.started" and isinstance(ev.get("thread_id"), str):
        res.thread_id = ev["thread_id"]
    elif kind == "turn.completed":
        res.state = FAILED if res.state == FAILED else "done"
        res.usage = _int_usage(ev.get("usage"))
    elif kind in ("turn.failed", "error"):
        res.state = FAILED
        err = ev.get("error")
        msg = ev.get("message") or (err.get("message") if isinstance(err, dict) else err)
        res.error = str(msg or kind)[:2000]
    elif kind == "item.completed":
        item = ev.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            if isinstance(item.get("text"), str):
                res.final_message = item["text"]


def parse_stream(lines: Iterable[str], exit_code: int | None = None) -> ExecResult:
    """Fold the JSON-lines of `codex exec --json` into a result. Lines that are not JSON objects
    are counted as skipped, never fatal (the stream is untrusted input). A stream without
    `turn.completed` is `no-turn-completed`; a `turn.failed` or `error` line makes it `failed`."""
    res = ExecResult(exit_code=exit_code)
    for line in lines:
        ev = _event(line)
        if ev is None:
            res.skipped += 1 if line.strip() else 0
            continue
        res.events += 1
        _fold(res, ev)
    res.state = FAILED if res.state == FAILED else (COMPLETED if res.state == "done" else MISSING)
    if res.state == MISSING and not res.error:
        res.error = "the stream ended without turn.completed"
    return res


def run(
    s: ExecSettings,
    *,
    cwd: Path,
    prompt: str,
    resume: str = "",
    env: dict[str, str] | None = None,
    capture: Callable[..., Any] = P.capture,
) -> ExecResult:
    """Run one turn and fold its stream. The prompt is the last argument; stdin is /dev/null.
    A missing binary, a timeout or an OSError is a failed result, never an exception."""
    if s.sandbox == FULL_ACCESS:  # nothing here confines it: only a spawned lane is confined
        why = (
            "refused: full access runs only as a confined spawned lane (docs/ddflow/codex-lane.md)"
        )
        return ExecResult(state=FAILED, error=why)
    try:
        cmd = argv(s, cwd=Path(cwd), resume=resume)
    except ExecRefused as exc:
        return ExecResult(state=FAILED, error=f"refused: {exc}")
    cmd += ["--", prompt]  # the prompt is never read as an option, and is sent unchanged
    got = capture(cmd, timeout=s.timeout_s, cwd=str(Path(cwd).resolve()), env=env)
    if not got.ran:
        what = "timed out" if got.timed_out else f"did not start: {got.error}"
        return ExecResult(state=FAILED, error=f"{HARNESS} exec {what}")
    res = parse_stream(got.stdout.splitlines(), got.returncode)
    if got.returncode not in (0, None):
        tail = (got.stderr or "").strip()[-500:]
        if res.state == COMPLETED:
            res.state = FAILED
            res.error = tail or f"exit {got.returncode}"
        elif res.state == MISSING and tail:
            res.error = f"{res.error}; stderr: {tail}"
    return res


def outcome(res: ExecResult, lane: str = "") -> O.Outcome:
    """The lane result: exit code and final message. A failed run is `failed`, not `ok`."""
    verb = "lane.report"
    if res.ok:
        return O.ok(verb, lane=lane, text=res.final_message or "(no assistant text)", **res.data())
    return O.failed(verb, res.error or f"{HARNESS} exec {res.state}", lane=lane, **res.data())
