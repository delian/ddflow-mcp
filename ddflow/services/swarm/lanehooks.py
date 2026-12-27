"""Lane-private hook configuration: written INSIDE the lane's home, never the project (SW-lane-hooks).

Decision ATF-Q2 / D-swarm-answers Q6 and Q7. A lane worker must not read the project's tracked
hook files (every lane would share them and the identity would be wrong), so its pre-tool hook is
written under the lane's private home and carries the LANE's identity (``DDFLOW_AGENT`` for the
launch, ``--agent`` in the command), which attributes events and leases to the lane. What the
lane gets is read from its harness descriptor, never guessed:

  prevent  a blocking pre-tool hook the harness reads from the lane home: Claude Code
           (``--settings <file>``) and the opencode family (a plugin in the lane's config dir).
           A write outside the item's lease globs, or any write once the lease is gone, is refused.
  detect   everything else (no descriptor, no hook door, a door whose location is unverified):
           the lane worktree's lease-checking git pre-commit hook (``githook``): the file is
           already written when it is caught, and `git commit --no-verify` skips it.

A plugin is executable code: the FIRST use per template needs the operator's approval of its
digest, shown as a diff (``approval.check``: a person's ``approval.granted`` for subject
``lane-plugin:<harness>``); ``prepare`` returns ``Consent`` until it exists and writes nothing.
Every file is listed in a manifest in the lane home and ``remove`` deletes exactly those.
``hook_probe`` is what ``conformance.run(hook_probe=...)`` calls: it fires the written hook the
way the harness would and is None (unavailable, never passed) when it cannot. No model, no key,
no endpoint is used here.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shlex
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...config import Config
from ...infra import git as G
from ...infra import proc as P
from ...infra.fsio import replace_text, rmtree_owned, scratch_dir
from ...infra.paths import launch_parent, launch_python
from .. import approval, harnessreg
from ..approvals.canon import Canon
from ..lane_driver import Result, unavailable
from . import githook
from . import lanehooks_guard as GD
from . import lanehooks_plugin as PL
from .lanehooks_check import PROBE_DIR, write_tool_matcher
from .lanehooks_check import REFUSE as CK_REFUSE

#: Subdirectory of the lane home that holds the manifest and any non-plugin hook file.
DIR_NAME = "ddflow-lane-hooks"
MANIFEST = "manifest.json"
PREVENT, DETECT = "prevent", "detect"
#: What `spawn status` says of a lane's guard (`lanehooks_guard`), offered here beside what writes it.
guard_lines, guard_flag = GD.lines, GD.flag
#: Where each harness reads a hook from the LANE home: (door, how well that is known).
#: claude: `claude --settings <file>` (documented in `claude --help`); kilo: its global config dir
#: ``<home>/.config/kilo/plugin`` was read with `kilo debug config` on a scratch HOME
#: (kilo 7.8.18); opencode 1.19.0: `opencode debug config` lists a file in its global
#: `<home>/.config/opencode/plugin` and `plugins` as a plugin (the event names are not read).
DOORS: dict[str, tuple[str, str]] = {
    "claude": ("settings-arg", "documented"),
    "kilo": ("plugin-home", "verified"),
    "opencode": ("plugin-home", "verified"),
}
#: Claude tools that write files (the matcher of the settings hook).
CLAUDE_WRITE_MATCHER = "Edit|Write|MultiEdit|NotebookEdit"
_READABLE = ("verified", "documented")


@dataclass(frozen=True)
class Strength:
    """What a harness can do for a lane's hook, from its descriptor."""

    harness: str
    level: str  #: prevent | detect
    door: str  #: settings-arg | plugin-home | git-pre-commit
    known: str  #: verified | documented | unverified | "" (for git)
    reason: str  #: why not prevent, "" when it is
    consent: bool = False  #: executable code: the operator approves the template first


def strength(harness: str, *, allow_unverified: bool = False) -> Strength:
    """The strength a lane of ``harness`` gets. A harness whose door is unverified is
    ``detect`` unless ``allow_unverified`` (the caller has read the door on the real tool)."""
    git = lambda why: Strength(harness, DETECT, "git-pre-commit", "", why)  # noqa: E731
    h = harnessreg.get(harness)
    if h is None:
        return git(f"no harness descriptor for {harness!r}")
    hk = h.hooks
    if hk is None:
        return git("its hooks are NOT VERIFIED in the descriptor")
    if "pre_tool" not in hk.events or hk.block == "none":
        return git("its descriptor has no blocking pre-tool hook")
    # an agent with a redirected home names its hook file in its descriptor ([mcp].lane_hook_*)
    door = DOORS.get(harness) or (("agent-home", "verified") if h.mcp.lane_hook_file else None)
    if door is None:
        return git("no lane-private location for its hook config is verified")
    kind, known = door
    if (kind == "plugin-home") != (hk.style == "plugin"):
        return git(f"its descriptor style {hk.style!r} does not match the lane door {kind!r}")
    if known not in _READABLE and not allow_unverified:
        return git(f"its lane hook location is {known}: read it with the installed tool first")
    return Strength(harness, PREVENT, kind, known, "", consent=hk.style == "plugin")


@dataclass(frozen=True)
class Consent:
    """The operator's approval is missing: nothing was written."""

    subject: str
    digest: str
    diff: str  #: unified diff of the plugin template against nothing
    how: str


@dataclass(frozen=True)
class Prepared:
    """What the launcher needs: ``env`` into ``LaunchSpec.fixed_env`` (identity), ``args`` appended
    to the harness argv, and the level honestly reported."""

    strength: Strength
    agent: str
    home: Path
    files: tuple[Path, ...]
    env: dict[str, str]
    args: tuple[str, ...] = ()
    note: str = ""

    @property
    def level(self) -> str:
        return self.strength.level


@dataclass
class _Plan:
    files: dict[Path, str] = field(default_factory=dict)
    args: tuple[str, ...] = ()
    argv: list[str] = field(default_factory=list)
    matcher: str = ""  #: the tools the client asks the hook about ("" = every one)


def consent_subject(harness: str) -> str:
    return f"lane-plugin:{harness}"


#: CLI names, approval-catalog verbs and the same revocation marker used by lane auth.
GRANT_NAME = "plugin:"
REVOKE_NAME = "revoke-plugin:"
VERB_CONSENT = "lanes.plugin_consent"
VERB_REVOKE = "lanes.plugin_revoke"
REVOKED = "revoked"


def _plugin_strength(harness: str) -> Strength:
    s = strength(harness)
    if not s.consent:
        raise approval.ApprovalRefused(
            f"{harness} has no verified lane hook plugin whose code could be consented"
        )
    return s


def canon(agent: str, harness: str, *, revoking: bool = False) -> Canon:
    """The exact person decision an agent may relay, bound to this harness and plugin bytes."""
    _plugin_strength(harness)
    dig = REVOKED if revoking else PL.digest()
    args: dict[str, Any] = {"harness": harness, "plugin_digest": PL.digest()}
    if not revoking:
        args.update(
            plugin_file=PL.FILE_NAME,
            version=str(PL.VERSION),
            preview=consent_diff(),
        )
    return Canon(
        verb=VERB_REVOKE if revoking else VERB_CONSENT,
        agent=agent,
        target=harness,
        args=args,
        state=dig,
    )


def _noted(harness: str, action: str, note: str) -> str:
    what = f"{action} lane hook plugin {PL.FILE_NAME} for {harness} at plugin digest {PL.digest()}"
    return f"{what} -- {note.strip()}" if note.strip() else what


def grant(
    log: Any,
    harness: str,
    *,
    requested_agent: str = "",
    proxy: dict[str, Any] | None = None,
    note: str = "",
) -> approval.Approval:
    """A person consents to the current plugin bytes; the proxy stamp relays their decision."""
    _plugin_strength(harness)
    return approval.grant(
        log,
        consent_subject(harness),
        PL.digest(),
        note=_noted(harness, "consent to", note),
        requested_agent=requested_agent,
        proxy=proxy,
    )


def revoke(
    log: Any,
    harness: str,
    *,
    requested_agent: str = "",
    proxy: dict[str, Any] | None = None,
    note: str = "",
) -> approval.Approval:
    """A person withdraws plugin consent; the latest grant decides at the next launch."""
    _plugin_strength(harness)
    return approval.grant(
        log,
        consent_subject(harness),
        REVOKED,
        note=_noted(harness, "revoke", note),
        requested_agent=requested_agent,
        proxy=proxy,
    )


def consent_diff() -> str:
    """The plugin template as an added file: what the operator reads before approving."""
    lines = PL.TEMPLATE.splitlines(keepends=True)
    return "".join(difflib.unified_diff([], lines, "/dev/null", f"lane-home/{PL.FILE_NAME}"))


def missing_consent(harness: str, state: Any) -> Consent | None:
    """The current missing/stale/revoked person consent, or None when these bytes are consented.

    ``approval.check`` owns digest matching. A revocation is a later standing grant with the
    ``REVOKED`` digest: only a person grant of the CURRENT digest after that withdrawal can pass.
    Consenting to different bytes must never resurrect consent to revoked bytes on a rollback.
    """
    if not strength(harness).consent:
        return None
    subject, dig = consent_subject(harness), PL.digest()
    rows = (
        [r for r in getattr(state, "approvals", {}).get(subject, []) if r.get("human")]
        if state is not None
        else []
    )
    latest_at = dict.fromkeys((dig, REVOKED), -1)
    for position, row in enumerate(rows):
        if (digest := row.get("digest")) in latest_at:
            latest_at[digest] = position
    if latest_at[dig] > latest_at[REVOKED] and approval.check(state, subject, dig).ok:
        return None
    return Consent(
        subject,
        dig,
        consent_diff(),
        f"{harness} runs this plugin code in the lane. A person approves this plugin template "
        f"and harness with `ddflow lanes approve {GRANT_NAME}{harness}` at digest {dig}, then "
        "re-run; an agent never approves it. Consent may be withdrawn with "
        f"`ddflow lanes approve {REVOKE_NAME}{harness}`.",
    )


def _need_consent(harness: str, state: Any) -> Consent | None:
    return missing_consent(harness, state)


def check_argv(
    repo: Path,
    agent: str,
    worktree: Path | None = None,
    harness: str = "",
    mark: Path | None = None,
) -> list[str]:
    """The command every lane hook runs: the lane's own identity, the project root and, when the
    lane's harness is known, which descriptor's `lane_denied_tools` apply to it.

    It runs in the lane's worktree and must not import that tree's ddflow (bug Bdd1a984d38):
    `-E -P` keeps the working directory and every PYTHONPATH off the path, and the bootstrap
    names the durable tree (an argv, so no shell and no `env` program is needed). With ``mark`` the
    command first dates that file: the proof that the client runs the guard (`lanehooks_guard`)."""
    boot = (GD.leave_mark(mark) if mark else "") + (
        f"import runpy, sys; sys.path.insert(0, {str(launch_parent())!r}); "
        "runpy.run_module('ddflow.services.swarm.lanehooks_check', "
        "run_name='__main__', alter_sys=True)"
    )
    return [launch_python(), "-E", "-P", "-c", boot, "--repo", str(repo),
            f"--agent={agent}", *(["--worktree", str(worktree)] if worktree else []),
            *([f"--harness={harness}"] if harness else [])]  # fmt: skip


def _plan(
    s: Strength, home: Path, repo: Path, agent: str, worktree: Path, agent_home: Path | None = None
) -> _Plan:
    argv = check_argv(repo, agent, worktree, s.harness, GD.mark_path(home, DIR_NAME))
    if s.door == "plugin-home":
        hk = harnessreg.get(s.harness).hooks  # type: ignore[union-attr]
        sub = Path(hk.file).name or "plugin"
        target = home / ".config" / s.harness / sub / PL.FILE_NAME
        wait = Config.load(repo).hooks.plugin_timeout_s
        return _Plan({target: PL.render(argv, agent, wait)}, (), argv)
    own = harnessreg.get(s.harness).mcp if s.door == "agent-home" else None  # type: ignore[union-attr]
    where = (
        (agent_home or home, own.lane_hook_file)
        if own
        else (home / DIR_NAME, "claude-settings.json")
    )
    settings = where[0] / where[1]
    hook = {"type": "command", "command": shlex.join(argv)}
    hooks = getattr(harnessreg.get(s.harness), "hooks", None)
    denied = hooks.lane_denied_tools if hooks else ()  # the guard must see a call to refuse it
    matcher = write_tool_matcher(
        own.lane_hook_matcher if own else CLAUDE_WRITE_MATCHER,
        (*Config.load(repo).locks.write_tools, *denied),
    )
    doc = {"hooks": {"PreToolUse": [{"matcher": matcher, "hooks": [hook]}]}}
    args = (own.lane_hook_flag,) if own else ("--settings", str(settings))
    return _Plan({settings: json.dumps(doc, indent=2) + "\n"}, args, argv, matcher)


def _refuse_location(home: Path, repo: Path, worktree: Path) -> str:
    """Why ``home`` is not a private place, or "": never in the lane checkout, nor the project
    (except under its git-ignored ``.ddflow/``)."""
    h = home.resolve()
    for root, allow in ((worktree, ()), (repo, (".ddflow",))):
        r = root.resolve()
        if h == r or r in h.parents:
            if not any(h == r / a or (r / a) in h.parents for a in allow):
                return f"the lane home {h} is inside {r}: hook files would reach the project"
    return ""


def _tracked(repo: Path, files: list[Path]) -> bool:
    """Is any of ``files`` tracked by the project? (a path outside the repo cannot be)"""
    root = repo.resolve()
    for f in files:
        try:
            rel = f.resolve().relative_to(root)
        except ValueError:
            continue
        if G.run(root, "ls-files", "--error-unmatch", "--", str(rel)).ok:
            return True
    return False


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.parent.resolve() != path.parent.absolute().resolve():
        raise OSError(f"{path} or a directory above it is a symbolic link")  # may leave the home
    if path.parent.is_symlink():
        raise OSError(f"{path.parent} is a symbolic link")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(text)


def _manifest(home: Path) -> dict[str, Any] | None:
    try:
        d = json.loads((home / DIR_NAME / MANIFEST).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def prepare(
    repo: Path,
    worktree: Path,
    home: Path,
    harness: str,
    agent: str,
    *,
    state: Any = None,
    allow_unverified: bool = False,
    git_fallback: bool = True,
    agent_home: Path | None = None,
) -> Prepared | Consent | Result:
    """Write the lane's hook config under ``home`` and report what it gives.

    ``state`` is the folded event log (for the plugin approval check). A ``Consent`` or an
    ``unavailable`` Result means nothing was written. ``git_fallback`` installs the worktree's
    lease-checking pre-commit hook: the only layer for a harness with no lane hook door
    (``detect``) and a second one behind the others (a shell write carries no path)."""
    repo, worktree, home = Path(repo), Path(worktree), Path(home)
    if not agent or agent != agent.strip() or any(c.isspace() or c == "/" for c in agent):
        return unavailable("the lane needs its own agent identity (no spaces or slashes)")
    if bad := _refuse_location(home, repo, worktree):
        return unavailable(bad)
    s = strength(harness, allow_unverified=allow_unverified)
    if s.door == "agent-home" and (agent_home is None or home not in Path(agent_home).parents):
        reason = "its lane has no home directory of its own for the hook"
        s = Strength(harness, DETECT, "git-pre-commit", "", reason)
    env = {"DDFLOW_AGENT": agent}
    files: list[Path] = []
    args: tuple[str, ...] = ()
    argv: list[str] = []
    matcher, laid = "", 0
    if s.level == PREVENT:
        if s.consent and (need := _need_consent(harness, state)) is not None:
            return need
        plan = _plan(s, home, repo, agent, worktree, agent_home)
        if _tracked(repo, list(plan.files)):
            return unavailable("a lane hook path is tracked by the project: refusing to write it")
        for path, text in plan.files.items():
            _write(path, text)
        laid = GD.lay_mark(GD.mark_path(home, DIR_NAME))
        files, args, argv, matcher = list(plan.files), plan.args, plan.argv, plan.matcher
        note = f"{harness}: a blocking pre-tool hook in the lane home ({s.known})"
    else:
        note = f"{harness}: no hook installed ({s.reason})"
    if git_fallback:
        # Also behind a blocking hook: a shell command carries no path for the pre-tool check.
        githook.install(worktree, agent=agent)
        if s.level == DETECT:
            note = f"{harness}: detection at commit only, not prevention ({s.reason})"
    manifest = {
        "harness": harness, "agent": agent, "level": s.level, "door": s.door, "matcher": matcher,
        "mark_laid": laid,
        "files": [str(f) for f in files], "argv": argv, "worktree": str(worktree),
        "git": git_fallback, "template": PL.digest() if s.consent else "",
    }  # fmt: skip
    _write(home / DIR_NAME / MANIFEST, json.dumps(manifest, indent=2) + "\n")
    return Prepared(s, agent, home, tuple(files), env, args, note)


def watch(home: Path, grace_s: float) -> GD.Watch | None:
    """What tells whether the client runs the blocking hook written under ``home``, or None when the
    lane was given none (`detect`: it was never called guarded). `prepare` writes a manifest for
    every lane, so one that is gone or damaged is no "none": nothing can prove that guard."""
    m = _manifest(Path(home)) or {}
    if m.get("level") == DETECT:
        return None
    laid, matcher = m.get("mark_laid"), m.get("matcher")
    if m.get("level") != PREVENT or type(laid) is not int or not _is_pattern(matcher):
        laid, matcher = None, ""  # every call then counts, and none can prove the guard
    h = harnessreg.get(str(m.get("harness")))
    names = h.mcp.lane_hook_seen_as if h is not None else ()
    return GD.Watch(GD.mark_path(Path(home), DIR_NAME), laid, grace_s, matcher, names)


def _is_pattern(text: Any) -> bool:
    try:
        return isinstance(text, str) and bool(re.compile(text))
    except re.error:
        return False


def listed(home: Path) -> list[Path]:
    """The files the lane's hook config owns (for the lane record), manifest included."""
    m = _manifest(Path(home))
    if m is None:
        return []
    return [*(Path(f) for f in m.get("files", [])), Path(home) / DIR_NAME / MANIFEST]


def remove(home: Path) -> str:
    """Delete what ``prepare`` wrote (and the git hook it installed); one line saying what."""
    home = Path(home)
    m = _manifest(home)
    if m is None:
        return "no lane hook config here"
    done = []
    if m.get("git"):
        done.append(githook.uninstall(Path(m["worktree"])))
    root = home.resolve()
    for f in m.get("files", []):
        if root not in Path(f).resolve().parents:  # a manifest is data: never delete outside home
            done.append(f"refused to remove {f}: not inside the lane home")
            continue
        Path(f).unlink(missing_ok=True)
        done.append(f"removed {f}")
    rmtree_owned(home / DIR_NAME)
    return "; ".join(done) or "removed the lane hook manifest"


_NODE = """const mod = await import(process.argv[2]);
const hooks = await Object.values(mod)[0]({ directory: process.argv[3], worktree: process.argv[3] });
try {
  await hooks["tool.execute.before"]({ tool: "write" }, { args: { filePath: process.argv[4] } });
  process.exit(3);
} catch (e) { process.stderr.write(String(e.message)); process.exit(2); }
"""


def _fire(argv: list[str], agent: str, payload: dict[str, Any]) -> bool | None:
    got = P.capture(
        argv, timeout=60, input=json.dumps(payload), env={**os.environ, "DDFLOW_AGENT": agent}
    )
    return got.returncode == CK_REFUSE and "hook fired" in got.stderr if got.ran else None


def _fire_plugin(m: dict[str, Any]) -> bool | None:
    node = shutil.which("node")
    files = m.get("files") or []
    if not node or not files:
        return None  # JS that was never run proves nothing
    with scratch_dir("ddflow-hookprobe-") as tmp:
        copy = Path(tmp) / "plugin.mjs"  # node reads ESM by extension; kilo (bun) reads .js
        replace_text(copy, Path(files[0]).read_text("utf-8"))
        script = Path(tmp) / "run.mjs"
        replace_text(script, _NODE)
        argv = [node, str(script), copy.as_uri(), m["worktree"], f"{PROBE_DIR}/x"]
        got = P.capture(argv, timeout=60)
    return got.returncode == CK_REFUSE and "hook fired" in got.stderr if got.ran else None


def hook_probe(home: Path) -> Callable[[], bool | None]:
    """The ``hook_probe`` for ``conformance.run``: fires the lane's written hook for the probe
    path (always refused) and passes only when it refuses. None (unavailable) for a ``detect``
    lane, a missing manifest, or a plugin that cannot be run (no node)."""
    home = Path(home)

    def probe() -> bool | None:
        m = _manifest(home)
        if m is None or m.get("level") != PREVENT:
            return None  # a git hook is not a pre-tool hook: it never reaches the 'hook' level
        root = home.resolve()
        files = m.get("files")
        if not isinstance(files, list) or not files or not all(isinstance(f, str) for f in files):
            return False
        for f in files:  # a manifest is data: only a file inside the lane home is ever run
            if root not in Path(f).resolve().parents or not Path(f).is_file():
                return False  # outside the home, or the written config is gone
        if not all(isinstance(m.get(k), str) for k in ("agent", "worktree")):
            return False
        if m.get("door") == "plugin-home":
            return _fire_plugin(m)
        try:
            cfg = Path(m["files"][0])
            cmd = json.loads(cfg.read_text("utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0][
                "command"
            ]
        except (OSError, ValueError, KeyError, IndexError):
            return False
        argv = shlex.split(cmd)  # exactly what the harness would run
        payload = {"tool_name": "Write", "tool_input": {"file_path": f"{PROBE_DIR}/x"},
                   "cwd": m["worktree"]}  # fmt: skip
        return _fire(argv, str(m["agent"]), payload)

    return probe
