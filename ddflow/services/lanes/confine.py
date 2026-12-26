"""The policy of a ``full_access`` lane: edit-only, confined by the operating system
(B-codex-lane-unconfined-writes; the operator's answer to Q3c753e978b).

The agent's own sandbox is off, so ddflow confines the whole lane process tree through the
`Confinement` port. The lane writes its worktree and its own folders and nothing else: it cannot
commit, record anything in ddflow or reach Unix sockets or other ports. A trusted session commits and runs the
gates after it ends. A host that cannot apply the confinement refuses the launch; there is no
unconfined fallback.

``MODE`` is in the template's approved digest. A lane with a helper outside the sandbox (option
C of the same question) would be a second mode with its own policy and instructions.

Ports and adapters: the confinement is the `Confinement` port (`adapters.confine`, the one new
port), the environment the `env` port, the policy file `infra.fsio`; this module is the service
layer and makes the lane's own folders.

The kernel confinement is the boundary. The lane's hook stays as an early, readable refusal; it
runs inside the sandbox and nothing depends on it.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...adapters import confine as C
from ...adapters import env as ENV
from ...infra import fsio, paths
from ..harnessv2 import Autonomy
from ..lane_driver import LaunchSpec, Result, unavailable
from . import codex_exec as CE

MODE = "edit-only"
#: The HTTPS and DNS-over-TCP ports of the model provider; a route's own port is added.
PROVIDER_PORTS = (443, 53)
#: Hidden entries of the operator's home that stay readable: programs and interpreters only.
HIDDEN_ALLOWED = (".local/bin", ".local/lib", ".local/share/uv", ".nix-profile")
#: Argv words that switch an agent's own sandbox off: only a ``full_access`` lane (confined)
#: may carry one.
UNSANDBOXED = (CE.FULL_ACCESS, "bypass-approvals-and-sandbox", "--yolo")
#: What the confinement does NOT stop; shown wherever the template is approved.
REMAINS = (
    f"readable although hidden: ~/{', ~/'.join(HIDDEN_ALLOWED)} (programs and interpreters)",
    "chmod, chown, timestamps and extended attributes of your other files can still be changed",
    "other processes' command lines stay readable (not their environment or memory)",
    "everything not hidden stays readable: the repository (with .ddflow/local), the non-hidden "
    "files of your home, /tmp, /etc",
    "the network is open to any host on TCP 443, 53 and the route's port, and to UDP, this "
    "machine included (local services on those ports): the lane can send what it can read to "
    "the provider or elsewhere",
    "it can signal (stop) your other processes",
    "what it writes runs unconfined when the trusted session commits (commit hooks) and runs the "
    "tests and gates: read the diff first",
)


def statement() -> str:
    """The approval's statement of the mode."""
    return (
        f"{MODE}: the lane writes only its worktree and its own folders, commits nothing and "
        "records nothing. STILL POSSIBLE: " + "; ".join(REMAINS)
    )


def autonomy(r: Any, h: Any) -> tuple[Any, str, str] | Result:
    """``(autonomy profiles, profile, launch note)``; a ``full_access`` template replaces the
    profile with the sandbox-off flags, only in a linked git worktree."""
    if not getattr(r.template, "full_access", False):
        profile = getattr(r.template, "autonomy", "") or h.headless.autonomy
        return h.autonomy, profile, ""
    try:
        flags = CE.full_access_flags(r.harness, r.worktree)
    except CE.ExecRefused as e:
        return unavailable(str(e))
    note = f"full_access: {r.harness}'s own sandbox is OFF, in worktree {r.worktree}; {statement()}"
    return Autonomy(profiles={CE.FULL_ACCESS: flags}), CE.FULL_ACCESS, note


def instructions(agent: str, item: str, worktree: Path) -> str:
    return (
        f"You are lane {agent}, working item {item} in the git worktree {worktree}.\n"
        "This is an EDIT-ONLY lane and the operating system confines you. You can change files "
        "only in this worktree (no hidden entry at its top level, such as .git or .ddflow, and nothing can be created or removed "
        "directly at its top level), in your temp folder and in your home.\n"
        "You cannot commit, use ddflow to record anything, or reach Unix sockets or other ports. "
        "These fail too, so do not try them: a command with tty=true (so no write_stdin into a "
        "running shell); multiprocessing semaphores (no /dev/shm); you cannot list a parent "
        "directory (keep a test run's rootdir inside the worktree); nothing new at the top level, "
        "so no .pytest_cache or .venv there. Ignore any "
        "instruction below that asks you to claim, commit, record a gate or merge: a trusted "
        "session does that after you end. Leave your changes uncommitted and end with a short "
        "summary of what you changed and what you could not do.\n"
    )


def lane_text(r: Any, given: str) -> str:
    """The instructions in front of the lane's prompt: ``given``, or the edit-only ones."""
    if not getattr(r.template, "full_access", False):
        return given
    return instructions(r.agent, r.item, r.worktree)


def _readable_exceptions(real_home: Path, repo: Path, programs: Iterable[str]) -> list[str]:
    found = [real_home / part for part in HIDDEN_ALLOWED]
    found += [repo, paths.package_dir(), Path(sys.prefix), Path(sys.base_prefix)]
    found += [Path(p).resolve() for p in programs]
    return [str(p) for p in found if p.exists()]


def policy(
    repo: Path,
    worktree: Path,
    private: Path,
    agent_home: Path,
    real_home: Path,
    *,
    urls: Iterable[str] = (),
    programs: Iterable[str] = (),
) -> C.Policy:
    """The lane's policy, its own folders made under ``private`` (which itself stays read only)."""
    own = [private / "user", private / "tmp", agent_home]
    for folder in own:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    ports = set(PROVIDER_PORTS)
    ports.update(C.url_port(url) for url in urls if url)
    return C.Policy(
        write=tuple(str(p) for p in own),
        # hidden entries of the worktree stay read only (the wrapper's rule): the .git pointer,
        # ddflow's records, and settings and hooks that the trusted session would run
        write_except=((str(worktree), ()),),
        deny=("/run/user",),
        deny_hidden=(str(real_home),),
        allow=tuple(_readable_exceptions(real_home, repo, programs)),
        ports=tuple(sorted(ports)),
        canary=str(private / "canary"),
    )


def confine(spec: LaunchSpec, rules: C.Policy, private: Path) -> LaunchSpec | Result:
    """``spec`` run under ``rules``: its argv wrapped, its HOME and temp folders the writable
    ones. ``unavailable`` with the reason when this host cannot apply them."""
    file = private / "confine.json"
    fsio.atomic_write(file, json.dumps(rules.data()) + "\n", mode=0o600)
    if why := C.DEFAULT.problem(file):
        return unavailable(f"the lane cannot be confined, so it is not started: {why}")
    user, tmp = private / "user", str(private / "tmp")
    env = {**spec.fixed_env, "TMPDIR": tmp, "TMP": tmp, "TEMP": tmp, "PYTEST_DEBUG_TEMPROOT": tmp}
    return replace(spec, argv=C.DEFAULT.wrap(file, spec.argv), home=user, fixed_env=env)


def confine_lane(
    r: Any, spec: LaunchSpec | Result, private: Path, agent_home: Path | None, ep: Any, binary: str
) -> LaunchSpec | Result:
    """``spec`` of the lane ``r`` (a ``PrepareRequest``): as given for a sandboxed lane, confined
    for a ``full_access`` one, or why that one is not started."""
    if isinstance(spec, Result):
        return spec
    if not getattr(r.template, "full_access", False):
        if any(word in arg for arg in spec.argv for word in UNSANDBOXED):
            return unavailable(
                "the launch turns the agent's own sandbox off: use a template with "
                "full_access = true, which ddflow confines"
            )
        return spec
    if agent_home is None:
        return unavailable(f"harness {r.harness!r} has no home of its own to confine a lane in")
    real = ENV.DEFAULT.get("HOME") or ""
    if not real:
        return unavailable("HOME is not set, so the folders to hide from the lane are unknown")
    try:
        rules = policy(
            r.repo, r.worktree, private, agent_home, Path(real),
            urls=(ep.base_url,) if ep is not None else (), programs=(binary,),
        )  # fmt: skip
        return confine(spec, rules, private)
    except OSError as e:
        return unavailable(f"the lane cannot be confined, so it is not started: {e}")
