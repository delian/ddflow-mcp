"""Ownership and diagnostics for model servers started by a review.

The local ``reviewer-servers`` directory keeps the last observed state for each
endpoint and its launch output. Cleanup uses the original child handle.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from contextlib import ExitStack, suppress
from pathlib import Path

from ...adapters import proc_log
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.fsio import close_fd, open_append_nofollow
from ...adapters.http import endpoint_address
from ...core.digest import content_digest
from ...infra import fsio, paths, proc
from ...infra.container import rewrite_localhost
from ...infra.localstore import LocalStore, StoreUnreadable
from .. import jobs, reviewer_trust
from ..cmdrunner import CommandRunner, Declared
from .model import LaunchSpec, Reviewer


def _store(repo: Path, url: str) -> tuple[LocalStore, str]:
    """A shareable local store and a filename-safe identity for the listening socket."""
    common = paths.common_dir(repo, ask_git=False)
    root = common.parent if common and common.name == ".git" else repo
    host, port = endpoint_address(rewrite_localhost(url))
    if host in ("localhost", "::1"):
        host = "127.0.0.1"
    return LocalStore(root / ".ddflow" / "local" / "reviewer-servers"), content_digest(
        f"{host}:{port}"
    )[:20]


def _checked_spec(reviewer: Reviewer) -> LaunchSpec:
    spec = reviewer.launch_spec()
    timeout = spec.ready_timeout_s
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("reviewer launch ready_timeout_s must be a finite nonnegative duration")
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("reviewer launch ready_timeout_s must be a finite nonnegative duration")
    if not isinstance(spec.stop_after, bool):
        raise ValueError("reviewer launch stop_after must be a boolean")
    if type(spec.log_max_bytes) is not int or spec.log_max_bytes < 0:
        raise ValueError("reviewer launch log_max_bytes must be a nonnegative integer")
    if not isinstance(spec.command, str) or not isinstance(spec.ready_url, str):
        raise ValueError("reviewer launch command and ready_url must be strings")
    return spec


def _launch_refusal(
    reviewer: Reviewer, spec: LaunchSpec, repo: Path | None, answering: bool
) -> str:
    starting = bool(spec.command) and not answering
    if (
        reviewer.launch
        and (answering or starting)
        and reviewer_trust.requires_launch_approval(repo, reviewer, starting=starting)
    ):
        return (
            f"reviewer {reviewer.name!r} needs approval of its launch settings. "
            f"Run `ddflow reviewers approve {reviewer.name}` from an operator terminal."
        )
    if not answering and not starting:
        return (
            f"{reviewer.base_url} is not answering, and reviewer {reviewer.name!r} has "
            f"no launch command. Start the server yourself, or configure a launch command."
        )
    return ""


def _still_answering(
    probe: Callable[[str], bool], url: str, lock_path: Path, timeout_s: float
) -> bool:
    """Wait out an owned launch without creating state for an external endpoint."""
    try:
        with fsio.file_lock(lock_path, timeout_s, create=False, read_only=True):
            return probe(url)
    except FileNotFoundError:
        return True


def ensure_running(
    reviewer: Reviewer,
    runner: CommandRunner,
    probe: Callable[[str], bool],
    *,
    repo: Path | None = None,
    on_log: Callable[[str], None] | None = None,
    lifetime: ExitStack | None = None,
) -> tuple[bool, str]:
    if reviewer.kind == "command":
        return True, ""
    try:
        spec = _checked_spec(reviewer)
        probe_url = spec.ready_url or (reviewer.base_url.rstrip("/") + "/models")
        answering = probe(probe_url)
        refusal = _launch_refusal(reviewer, spec, repo, answering)
        if refusal:
            return False, refusal
        slot = _store(repo, reviewer.base_url) if repo is not None and reviewer.launch else None
        if slot is None:
            if answering:
                return True, ""
            return False, "a reviewer server launch requires a local project"
        store, key = slot
        lock_name = f"{key}.launch"
        lock_path = fsio.lock_path_for(store.path(lock_name))
        if answering and _still_answering(probe, probe_url, lock_path, spec.ready_timeout_s):
            return True, ""
        with ExitStack() as lock:
            lock.enter_context(store.lock(lock_name, timeout_s=spec.ready_timeout_s))
            # A previous review could have stopped or started this endpoint while we waited.
            answering = probe(probe_url)
            refusal = _launch_refusal(reviewer, spec, repo, answering)
            if refusal or answering:
                return not refusal, refusal
            if spec.stop_after and lifetime is None:
                return False, "reviewer launch stop_after requires an active review"
            with ExitStack() as cleanup:
                ok, note = _start(reviewer, spec, runner, probe, probe_url, slot, cleanup, on_log)
                if ok and spec.stop_after:
                    assert lifetime is not None
                    lifetime.enter_context(lock.pop_all())
                    lifetime.enter_context(cleanup.pop_all())
                elif ok:
                    cleanup.pop_all()
                return ok, note
    except (
        OSError,
        StoreUnreadable,
        fsio.NewerContent,
        TypeError,
        ValueError,
        OverflowError,
    ) as exc:
        return False, f"could not manage reviewer server {reviewer.name!r}: {exc}"


def _start(
    reviewer: Reviewer,
    spec: LaunchSpec,
    runner: CommandRunner,
    probe: Callable[[str], bool],
    probe_url: str,
    slot: tuple[LocalStore, str],
    cleanup: ExitStack,
    on_log: Callable[[str], None] | None,
) -> tuple[bool, str]:
    store, key = slot
    log_path = store.path(f"{key}.log")
    command = spec.command.replace("{model}", reviewer.model)
    if on_log:
        on_log(f"starting {reviewer.name}; log: {log_path}")
    log_fd = open_append_nofollow(log_path)
    try:
        started = runner.start(
            Declared(
                proc_log.shell_line(command, spec.log_max_bytes, log_path),
                f"reviewer {reviewer.name!r} launch command",
            ),
            stdout=log_fd,
            stderr=log_fd,
            check_installed=False,
        )
    finally:
        close_fd(log_fd)
    if started.unavailable is not None:
        reason = started.unavailable.reason.removeprefix("could not execute: ")
        return False, f"could not start {reviewer.name!r}: {reason}; log: {log_path}"

    child = started.proc
    record = f"{key}.json"
    entry = {"reviewer": reviewer.name, "pid": child.pid, "log": log_path.name}
    ready = False

    def mark(state: str) -> None:
        store.write(record, {**entry, "state": state}, mode=0o600, derived=True)

    def stop() -> None:
        # This is the unreaped child we started. The persisted PID is diagnostic only.
        proc.stop_group(child)
        state = "stopped" if ready else "startup_failed"
        with suppress(OSError, StoreUnreadable, fsio.NewerContent):
            mark(state if child.returncode is not None else "stop_failed")

    cleanup.callback(stop)
    entry["pid_start"] = jobs.proc_start(child.pid)
    mark("starting")
    deadline = CLOCK.monotonic() + spec.ready_timeout_s
    while CLOCK.monotonic() < deadline:
        if child.poll() is not None:
            # poll reaped the child, so the group ID must no longer be signalled.
            cleanup.pop_all()
            mark("exited")
            return False, (
                f"{reviewer.name!r} exited immediately with {child.returncode}; log: {log_path}"
            )
        if probe(probe_url):
            mark("running")
            ready = True
            return True, f"started {reviewer.name} (pid {child.pid}); log: {log_path}"
        CLOCK.sleep(min(1.0, max(0.0, deadline - CLOCK.monotonic())))
    return False, (
        f"{reviewer.name!r} did not become ready at {probe_url} within {spec.ready_timeout_s}s; "
        f"log: {log_path}"
    )
