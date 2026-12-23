"""Prepare and start a lane of ANY harness whose descriptor has a ``[headless]`` launch template
(XA-lane-generic-prepare).

``lanes.launch`` used to start opencode and kilo only: their argv, provider block, MCP entry and
hook plugin were code. This module is the one place that decides how a harness is launched:

* a harness with a REGISTERED extension (``register``: opencode and kilo, whose private provider
  block and hook plugin are special-case code) keeps that path, byte for byte;
* any other harness is launched by the generic ``prepare`` from its descriptor
  (``services/harnessreg``): the argv template, model/effort/max-turns/MCP/resume flags and the
  ``[autonomy]`` profile come from ``[headless]`` through ``lane_driver.spec_from_headless``; the
  lane gets a private HOME, the route's served model and key NAME, a ddflow MCP entry written in
  the descriptor's own ``[mcp].shape`` to a private file the ``mcp_flag`` names, its instruction
  text in front of the prompt, the lane hook (``swarm.lanehooks``) the descriptor can host, and
  the E5 stream rules of the project's ``[lanes].stream_rules_dir``.

A fact the descriptor does not carry stays ``unavailable`` and refuses the launch with the exact
call that supplies it (no flag for model, no ``mcp_flag``, no autonomy profile, an unreadable
stream-rules file); nothing is guessed and nothing is written to the project. No model is
reached here: the binary and the driver are the caller's.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters import env as ENV
from ...adapters import toml as TOML
from ...adapters.fs import is_executable_file
from ...adapters.registry import Registry
from ...config import Config
from ...infra import fsio
from .. import harnessreg as HR
from .. import lane_iolog_view as IV
from .. import mcpconfig, modelreg
from .. import streams as ST
from .. import tmproot as TR
from .. import tmpspill as TS
from ..engines import stream_map
from ..engines.safety import EngineError
from ..harnessv2 import Autonomy, DescriptorError
from ..lane_driver import LaunchSpec, Result, lane_options, spec_from_headless, unavailable
from ..lane_headless import TRANSPORT as HEADLESS_TRANSPORT
from ..lane_headless import ProcessHeadless
from ..swarm import conformance as cf
from ..swarm import lanehooks as LH
from . import auth as AU
from . import codex_exec as CE
from . import endpoint as E
from . import home_config as HC
from . import isolation as ISO
from . import mcp_timeout as MT
from . import opencode as OC
from .auth import AuthError

#: The private files of a generic lane, under ``<home>/<PRIVATE_DIR>``.
PRIVATE_DIR = "ddflow-lane"
MCP_FILE = "mcp.json"
#: MCP shapes that are one JSON document a ``--mcp-config``-style flag can be given.
JSON_SHAPES = (
    mcpconfig.SHAPE_MCP_SERVERS,
    mcpconfig.SHAPE_SERVERS,
    mcpconfig.SHAPE_COPILOT,
    mcpconfig.SHAPE_MCP_DOT_SERVERS,
    mcpconfig.SHAPE_OPENCODE,
)
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class PrepareRequest:
    """Everything a prepare needs; the same call for a registered extension and the generic path."""

    harness: str
    cat: modelreg.Catalog
    route: str
    repo: Path
    worktree: Path
    home: Path
    agent: str
    prompt: str
    item: str = ""
    state: Any = None
    model: str = ""
    cfg: Config = field(default_factory=Config)
    binary: OC.Binary | None = None
    template: Any = None  #: the approved ``launch_template.Template`` (autonomy/effort/max_turns)
    session: str = ""  #: resume this agent session ([headless].resume_flag); "" = a fresh run


@dataclass(frozen=True)
class Prep:
    """A prepared generic lane: what ``launch`` starts. Same attributes ``launch`` reads of
    ``opencode.LanePrep`` (``binary``, ``spec``, ``hooks``, ``endpoint``, ``home``, ``level``)."""

    binary: OC.Binary
    spec: LaunchSpec
    hooks: LH.Prepared
    endpoint: E.Prepared | None
    home: Path
    notes: tuple[str, ...] = ()
    #: The model the lane was told to serve ("" = the agent's own default): what the launcher
    #: declares as the lane's author (B0275e90828).
    model: str = ""

    @property
    def level(self) -> str:
        return self.hooks.level


@dataclass(frozen=True)
class Extension:
    """How one harness is selected, prepared, cleaned up and graded."""

    transport: str
    select: Callable[[str, Path | None], OC.Binary | Result]
    prepare: Callable[[PrepareRequest], Any]
    cleanup: Callable[[Path], str]
    conformance: Callable[..., cf.Report]


def not_ended(report: str) -> tuple[str, ...]:
    """What an ``Extension.cleanup`` report says was NOT ended (a part of the lane may still
    run): the report's own structured ``not_ended``, never read out of its prose; () when the
    cleanup reports none."""
    return tuple(getattr(report, "not_ended", ()))


#: The special-case prepares by harness id (opencode and kilo); a harness not here is generic.
EXTENSIONS: Registry[Extension] = Registry("lane prepare extension", replace=True)


def is_registered(harness: str) -> bool:
    return harness in EXTENSIONS


def _load(root: Path | None) -> tuple[tuple[HR.Harness, ...], str]:
    """The descriptors ``root`` sees, or why they could not be read (a malformed override)."""
    try:
        return HR.load_in(root), ""
    except DescriptorError as e:
        return (), str(e)


def descriptor(harness: str, root: Path | None = None) -> HR.Harness | None:
    """The descriptor of ``harness`` as the project ``root`` sees it (shipped set plus its
    ``.ddflow/harnesses.d`` overrides)."""
    return next((h for h in _load(root)[0] if h.id == harness), None)


def why_not(harness: str, root: Path | None = None) -> str:
    """Why ``harness`` cannot be launched, naming the call that fixes it, or "" when it can."""
    if harness in EXTENSIONS:
        return ""
    over = f".ddflow/harnesses.d/{harness}.toml"
    found, broken = _load(root)
    if broken:
        return f"a harness descriptor cannot be read ({broken}): fix that file, then re-run"
    h = next((d for d in found if d.id == harness), None)
    if h is None:
        return (
            f"no harness descriptor for {harness!r}: add {over} "
            "(docs/ddflow/adding-a-harness.md) with a [headless] launch template, "
            "or pick one of `ddflow harness list`"
        )
    hl = h.headless
    if hl is None or not hl.argv:
        return (
            "its descriptor has no [headless] launch template: add one (argv, model_flag, "
            f"mcp_flag, autonomy) to {over}; `ddflow harness show {harness}` prints what it records"
        )
    if hl.none:
        return "its descriptor says [headless] none = true: it has no unattended mode to launch"
    if not hl.autonomy:
        return (
            "its [headless] names no autonomy profile: an unattended lane would stall at the "
            f"first permission prompt; set autonomy to a profile id of [autonomy].profiles in {over}"
        )
    if h.mcp.config_file:  # the door is a config file in the lane's own home (HR-lane-mcp-inject)
        return ""
    if not has_mcp_flag(hl):
        return (
            "its [headless] has no mcp_flag (and no {mcp_config} in argv) and its [mcp] has no "
            "config_file: the lane could not reach the ddflow MCP server; add mcp_flag to "
            f"[headless], or config_file, config_format, config_key and home_env to [mcp], in {over}"
        )
    if h.mcp.shape not in JSON_SHAPES:
        return (
            f"its MCP shape {h.mcp.shape!r} is not a JSON file an mcp flag can be given: "
            f"set [mcp].shape to one of {list(JSON_SHAPES)} in {over}"
        )
    return ""


def has_mcp_flag(hl: Any) -> bool:
    """True when the agent is given its MCP config at launch: a flag, or a ``{mcp_config}`` slot."""
    return bool(hl.mcp_flag or "{mcp_config}" in hl.argv)


def template_gaps(harness: str, t: Any, root: Path | None = None) -> list[str]:
    """What the template asks of the descriptor that it does not carry: an autonomy profile it
    lacks, an effort or max-turns value with no flag. Each names the key to add. Judged only
    for a descriptor-driven harness (a registered extension refuses these fields itself)."""
    h = descriptor(harness, root)
    if harness in EXTENSIONS or h is None or h.headless is None:
        return []
    hl, over = h.headless, f".ddflow/harnesses.d/{harness}.toml"
    out = []
    profiles = h.autonomy.profiles if h.autonomy and not h.autonomy.none else {}
    if getattr(t, "autonomy", "") and t.autonomy not in profiles:
        out.append(
            f"autonomy profile {t.autonomy!r} is not in the descriptor's [autonomy] ({over})"
        )
    for field_name, flag, ph in (
        ("effort", hl.effort_flag or hl.effort_suffix, "{effort}"),
        ("max_turns", hl.max_turns_flag, "{max_turns}"),
    ):
        if getattr(t, field_name, None) and not flag and ph not in hl.argv:
            out.append(f"{field_name} is set but [headless] has no {field_name}_flag ({over})")
    return out


def resolve(harness: str, root: Path | None = None) -> Extension | Result:
    """The extension that launches ``harness``: its registered one, else the generic one when
    its descriptor allows it, else an ``unavailable`` Result naming the next call."""
    ext = EXTENSIONS.get(harness)
    if ext is not None:
        return ext
    if why := why_not(harness, root):
        return unavailable(f"harness {harness!r} cannot be launched: {why}")
    return GENERIC


def _env_name(harness: str) -> str:
    """The variable-name part of ``DDFLOW_<NAME>_BIN``: a harness id may hold ``-``."""
    return harness.upper().replace("-", "_")


def _which(name: str, path: str | None = None) -> str | None:
    """The first executable ``name`` in ``path`` (default: the process PATH); a name holding a
    separator is tested as a path. An empty ``path`` finds nothing."""
    if "/" in name:
        candidates = [Path(name)]
    else:
        search = (ENV.DEFAULT.get("PATH") or "") if path is None else path
        candidates = [Path(d) / name for d in search.split(ENV.PATH_SEP) if d]
    return next((str(c) for c in candidates if is_executable_file(c)), None)


def select_binary(
    harness: str,
    root: Path | None = None,
    *,
    which: Callable[..., str | None] | None = None,
    version: Callable[[str], str] = OC._version,
    environ: Mapping[str, str] | None = None,
) -> OC.Binary | Result:
    """The harness's executable: ``DDFLOW_<ID>_BIN``, then the command its argv names on PATH,
    then the usual extra directories; with its version when it can be read."""
    h = descriptor(harness, root)
    if h is None or h.headless is None or not h.headless.argv:
        return unavailable(why_not(harness, root) or f"no launch command for {harness!r}")
    environ = ENV.DEFAULT.snapshot() if environ is None else environ
    which = which or _which
    command = h.headless.argv[0]
    dirs = ENV.PATH_SEP.join(str(Path(d).expanduser()) for d in OC.EXTRA_DIRS)
    override = environ.get(OC.ENV_PATTERN.format(_env_name(harness)), "")
    if (override == "~" or override.startswith("~/")) and environ.get("HOME"):
        override = environ["HOME"] + override[1:]  # the HOME of the mapping given, not ours
    elif override.startswith("~"):  # no HOME in the mapping: the process's own, as expanduser
        override = str(Path(override).expanduser())
    path = environ.get("PATH")
    found = (
        (which(override) if override else None)
        or (which(command, path=path) if path is not None else which(command))
        or (which(command, path=dirs) if dirs else None)
    )
    if not found:
        return unavailable(
            f"{command!r} is not installed (PATH, {list(OC.EXTRA_DIRS)}): install it or set "
            f"{OC.ENV_PATTERN.format(_env_name(harness))} to its executable"
        )
    found = str(Path(found).absolute())
    v = version(found)
    return OC.Binary(harness, found, v, bool(v))


def instructions(agent: str, item: str, worktree: Path, *, ask_wait_s: int = 90) -> str:
    """The lane's own instructions (identity, worktree, lease): the text every lane gets (one
    template); a generic lane reads it in front of its prompt."""
    return OC.instructions(agent, item, worktree, ask_wait_s=ask_wait_s)


def stream_rules(
    harness: str, repo: Path, cfg: Config
) -> tuple[tuple[stream_map.Rule, ...], str] | Result:
    """``(rules, note)`` from the project's ``<[lanes].stream_rules_dir>/<harness>.toml``
    (``[[rule]]`` tables), else the harness's PACKAGED file (``services/streams``), or an
    ``unavailable`` Result naming the file when it cannot be read. No file is no rules and a note
    that says so."""
    if not _ID.fullmatch(harness):
        return unavailable(f"harness id {harness!r} cannot name a stream rules file")
    file = Path(repo) / cfg.lanes.stream_rules_dir / f"{harness}.toml"
    packaged = False
    if not file.is_file():  # a project file replaces the packaged one; none of either is no rules
        shipped = ST.packaged_path(harness)
        if shipped is None:
            return (), f"stream rules: none ({file} does not exist), so the lane reports no events"
        file, packaged = shipped, True
    try:
        doc = ST.read(file)
        rules = stream_map.parse_rules(doc.get("rule", []))
    except (OSError, UnicodeDecodeError, TOML.TomlError, EngineError) as e:
        return unavailable(f"stream rules {file}: {e}")
    return rules, f"stream rules: {len(rules)} from {'packaged ' if packaged else ''}{file.name}"


def _mcp_file(r: PrepareRequest, shape: str, home: Path, mcp: HR.Mcp) -> Path:
    """The private JSON file the descriptor's ``mcp_flag`` is given: the ddflow MCP server in
    the descriptor's own shape, with the lane's identity, spawned in the lane's WORKTREE (the
    shared event log resolves from it; B7d091d0f35)."""
    # the command every lane runs for its ddflow server, from its one definition
    argv = OC.mcp_entry(r.repo, r.agent, worktree=r.worktree)["command"]
    data: dict[str, Any] = {}
    entry = {"command": argv[0], "args": argv[1:], "env": {"DDFLOW_AGENT": r.agent}}
    mcpconfig.place_server(
        data, shape, "ddflow", MT.with_approval(mcp, MT.with_timeout(mcp, entry))
    )
    target = home / PRIVATE_DIR / MCP_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    fsio.atomic_write(target, json.dumps(data, indent=2) + "\n", mode=0o600)
    return target


def _home_config(
    r: PrepareRequest, mcp: HR.Mcp, home: Path, route: dict[str, str | None] | None = None
) -> dict[str, str]:
    """The agent's own home with ddflow's MCP entry in its config file, as the one variable that
    points the agent there (``{}`` for an agent given its MCP config at launch). The directory is
    inside the lane's private files, so ``cleanup`` removes it with the lane."""
    if not mcp.config_file:
        return {}
    argv = OC.mcp_entry(r.repo, r.agent, worktree=r.worktree)["command"]
    own = {key: HC.scalar(value) for key, value in mcp.server_settings.items()}
    ours = {"command": argv[0], "args": argv[1:], "env": {"DDFLOW_AGENT": r.agent}}
    written = MT.with_approval(mcp, MT.with_timeout(mcp, ours))  # every key ddflow writes
    if taken := sorted(set(own) & set(written)):
        raise HC.HomeConfigError(
            f"[mcp].server_settings may not name {', '.join(taken)}: ddflow writes "
            f"{'them' if len(taken) > 1 else 'it'} itself"
        )
    entry = {**written, **own}
    return {mcp.home_env: str(HC.write(mcp, home / PRIVATE_DIR, entry, route=route))}


def _route_args(h: HR.Harness, ep: Any, t: Any) -> dict[str, Any]:
    """The per-lane values the descriptor lets a template and a route fill: the turn cap (the template's,
    else the descriptor's default, so an agent whose own default is unlimited is never uncapped) and the
    route's endpoint URL, handed over only to an agent with a ``base_url_flag``."""
    hl = h.headless
    return {
        "max_turns": getattr(t, "max_turns", 0) or hl.max_turns_default,
        # the endpoint fills base_url_flag or a {base_url} argv word (endpoint_gap names the others)
        "base_url": ep.base_url
        if ep is not None and (hl.base_url_flag or "{base_url}" in hl.argv)
        else "",
    }


def _auth(r: PrepareRequest) -> tuple[Any, Any, tuple[str, ...] | None] | Result:
    """``(endpoint, key, login files)``: the template's route (none for a harness login that
    names no route; a harness login may still name one, for its model and URL) and the consented
    login files (``None`` for a route template), or why the lane cannot start."""
    login = _login_files(r)
    if isinstance(login, Result):
        return login
    if login is not None and not r.route:
        return None, None, login
    ep = E.resolve(r.cat, r.route, r.model, require_tools=False)
    if isinstance(ep, Result):
        return ep
    key = E.resolve_key(ep) if ep.api_key_env else None
    if ep.api_key_env and not key:
        return unavailable(key.reason or f"no API key: set ${ep.api_key_env} in the environment")
    return ep, key, login


def _moved_home(mcp: HR.Mcp) -> dict[str, str]:
    """{the user-home directory the agent's home variable moves: where it is in the lane's home}."""
    if not (mcp.user_home and mcp.config_file):
        return {}
    return {mcp.user_home.removeprefix("~/"): f"{PRIVATE_DIR}/{HC.HOME_DIR}"}


def _autonomy(r: PrepareRequest, h: HR.Harness) -> tuple[Any, str, str] | Result:
    """``(autonomy profiles, the profile to use, launch note)``. A ``full_access`` template
    replaces the profile with the harness's sandbox-off flags, only in a linked git worktree."""
    profile = getattr(r.template, "autonomy", "") or h.headless.autonomy
    if not getattr(r.template, "full_access", False):
        return h.autonomy, profile, ""
    flags = CE.FULL_ACCESS_FLAGS.get(r.harness)
    if flags is None:
        return unavailable(f"full_access is not supported for harness {r.harness!r}")
    where = Path(r.worktree).resolve()
    if not Path(r.worktree).is_absolute():
        return unavailable(f"full_access needs an absolute worktree path, not {str(r.worktree)!r}")
    if not CE.is_linked_worktree(where):
        return unavailable(f"full_access is only allowed inside a git worktree, not {where}")
    note = f"full_access: {r.harness}'s own sandbox is OFF, in worktree {where}"
    return Autonomy(profiles={CE.FULL_ACCESS: flags}), CE.FULL_ACCESS, note


def _place_login(
    r: PrepareRequest, home: Path, login: tuple[str, ...] | None, mcp: HR.Mcp
) -> str | Result:
    """The launch note of the read-only login copies placed in ``home`` ("" for none). A route
    template still clears the copies an earlier harness-login launch left in a reused home."""
    if login is None:
        try:
            AU.remove(home, home / PRIVATE_DIR)
        except AuthError as e:
            return unavailable(f"earlier login copies in the lane's home cannot be removed: {e}")
        return ""
    try:
        placed = AU.place(home, home / PRIVATE_DIR, login, _real_home(), _moved_home(mcp))
    except AuthError as e:
        return unavailable(f"login pass-through for {r.harness}: {e}")
    return AU.note(r.harness, placed)


def _route_values(ep: Any, key: Any, r: PrepareRequest) -> dict[str, Any]:
    """The served model and the key's ``env``/``secret_env``; a harness login with no route
    serves the template's model (or the agent's own default) and hands over no key."""
    if ep is None:
        return {"model": r.model or getattr(r.template, "model", ""), "env": {}, "secret_env": {}}
    names = _key_names(r)
    return {
        "model": ep.model,
        "env": E.launch_env(ep, key, names),
        "secret_env": E.secret_env(ep, key, names),
    }


def _key_names(r: PrepareRequest) -> tuple[str, ...]:
    """The agent's own key variables (``[headless].key_env``), from the descriptor ``r`` sees."""
    h = descriptor(r.harness, r.repo)
    return tuple(h.headless.key_env) if h is not None and h.headless is not None else ()


def _route_env(h: HR.Harness, ep: Any) -> dict[str, str]:
    """The non-secret route values a route lane sets: the endpoint under ``base_url_env`` and
    the descriptor's fixed ``lane_env`` ({} for a harness login with no route)."""
    hl = h.headless
    if ep is None:
        return {}
    out = dict(hl.lane_env)
    if hl.base_url_env and ep.base_url:
        out[hl.base_url_env] = ep.base_url
    return out


def _route_slots(h: HR.Harness, ep: Any) -> dict[str, str | None] | None:
    """The values a ``[mcp].config_route`` setting is filled from (``None`` without a route).
    A slot holding ``None`` drops the settings naming it: a keyless route hands no key over."""
    if ep is None:
        return None
    slots: dict[str, str | None] = {"base_url": ep.base_url or ""}
    if h.headless.key_env:
        slots["key_env"] = h.headless.key_env[0] if ep.api_key_env else None
    return slots


def endpoint_gap(h: HR.Harness, ep: Any) -> str:
    """Why the route's endpoint cannot reach the agent, naming the descriptor keys to add, or "".
    It is carried by ``[headless].base_url_flag`` (or a ``{base_url}`` argv word),
    ``base_url_env``, or a ``{base_url}`` setting in ``[mcp].config_route``; never dropped."""
    if ep is None or not ep.base_url:
        return ""
    hl = h.headless
    in_config = any("{base_url}" in v for v in h.mcp.config_route.values())
    if hl.base_url_flag or "{base_url}" in hl.argv or hl.base_url_env or in_config:
        return ""
    over = f".ddflow/harnesses.d/{h.id}.toml"
    return (
        # named by route, never by address: this refusal is stored in the lane's end record
        f"route {ep.route}'s endpoint has no way to reach {h.id}: add [headless] base_url_env "
        f"(the variable the agent reads its endpoint from), base_url_flag, or a {{base_url}} "
        f"setting in [mcp].config_route, in {over}; it is never dropped silently"
    )


def _real_home() -> Path:
    """The operator's home (the ``env`` port's ``HOME``), which a pass-through only READS;
    ``AuthError`` when it is unset (it is never guessed)."""
    home = ENV.DEFAULT.get("HOME") or ""
    if not home:
        raise AuthError("HOME is not set, so the operator's login files cannot be found")
    return Path(home)


def _login_files(r: PrepareRequest) -> tuple[str, ...] | Result | None:
    """The consented login files of a ``harness_login`` template, ``None`` for a route template,
    or an ``unavailable`` Result naming the call that fixes it (no list, no consent)."""
    if getattr(r.template, "auth", AU.ROUTE) != AU.HARNESS_LOGIN:
        return None
    files = AU.files_for(r.cfg.lanes.auth, r.harness)
    v = AU.consent(r.state, r.harness, files)
    if not v.ok:
        return unavailable(f"login pass-through refused: {v.why}")
    return files


def _mcp_door(
    r: PrepareRequest, h: HR.Harness, home: Path, route: dict[str, str | None] | None = None
) -> tuple[str, dict[str, str]] | Result:
    """How the lane reaches the ddflow MCP server: ``(the file an mcp flag is given, the variable
    that points the agent at its private home)``. An agent given its MCP config at launch gets the
    file and no variable; one with a home config door gets the variable and no file."""
    mcp_file = _mcp_file(r, h.mcp.shape, home, h.mcp) if has_mcp_flag(h.headless) else None
    try:
        agent_home = _home_config(r, h.mcp, home, route)
    except HC.HomeConfigError as e:
        return unavailable(str(e))
    return str(mcp_file or ""), agent_home


def lane_tmp_env(repo: Path, cfg: Config, lane: str) -> dict[str, str]:
    """The lane's OWN temp folder as ``TMPDIR``, ``TMP``, ``TEMP`` (and pytest's temp root),
    made now: a lane never inherits the launcher's spill env, whatever ``[lanes].pass_env``
    lets through (TMP-root)."""
    return TR.lane_env(repo, cfg, lane)


def spill_note(repo: Path, cfg: Config, harness: str) -> str:
    """The honest note for a harness whose tool-output spill the lane temp root cannot hold."""
    return TS.gap(cfg, harness, TR.is_system(repo, cfg))


def prepare(r: PrepareRequest) -> Prep | LH.Consent | Result:
    """Write the generic lane's private files and return the launch. ``Consent`` (the hook
    needs a person's approval) or an ``unavailable`` Result means no model was reached and
    the lane must not start; some files may remain under ``home``: ``cleanup`` removes them."""
    why = why_not(r.harness, r.repo)
    h = descriptor(r.harness, r.repo)
    if why or h is None or h.headless is None:
        return unavailable(f"harness {r.harness!r} cannot be launched: {why}")
    b = r.binary or select_binary(r.harness, r.repo)
    if isinstance(b, Result):
        return b
    got_rules = stream_rules(r.harness, r.repo, r.cfg)
    if isinstance(got_rules, Result):
        return got_rules
    rules, rules_note = got_rules
    got_auth = _auth(r)
    if isinstance(got_auth, Result):
        return got_auth
    ep, key, login = got_auth
    if gap := endpoint_gap(h, ep):
        return unavailable(f"harness {r.harness!r} cannot be launched on route {r.route!r}: {gap}")
    got_autonomy = _autonomy(r, h)
    if isinstance(got_autonomy, Result):
        return got_autonomy
    autonomy, profile, sandbox_note = got_autonomy
    home = Path(r.home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    login_note = _place_login(r, home, login, h.mcp)
    if isinstance(login_note, Result):
        return login_note
    own_home = home / PRIVATE_DIR / HC.HOME_DIR if h.mcp.config_file else None
    hooks = LH.prepare(
        r.repo, r.worktree, home, r.harness, r.agent, state=r.state, agent_home=own_home
    )
    if not isinstance(hooks, LH.Prepared):
        return hooks
    if getattr(r.template, "full_access", False) and hooks.level != LH.PREVENT:
        return unavailable(f"full_access needs the lane's blocking hook: {hooks.note}")
    try:
        tmp_env = lane_tmp_env(r.repo, r.cfg, r.agent)
    except TR.TmpError as e:
        return unavailable(str(e))
    door = _mcp_door(r, h, home, _route_slots(h, ep))
    if isinstance(door, Result):
        return door
    mcp_config, agent_home = door
    text = instructions(r.agent, r.item, r.worktree, ask_wait_s=r.cfg.agent.ask_wait_s)
    OC.write_instructions(home, text)
    t = r.template
    hl = replace(
        h.headless,
        argv=(b.path, *h.headless.argv[1:]),
        autonomy=profile,
    )
    opts = lane_options(r.cfg)
    env_in = ISO.inherited(r.cfg, r.repo, opts.pop("pass_env"))
    pass_env = tuple(dict.fromkeys((*env_in.names, "PATH")))  # the binary needs PATH
    spec = spec_from_headless(
        r.agent,
        hl,
        autonomy=autonomy,
        stream_rules=rules,
        effort=getattr(t, "effort", ""),
        **_route_args(h, ep, t),
        **_route_values(ep, key, r),
        mcp_config=mcp_config,
        session=r.session,
        cwd=str(r.worktree),
        prompt=f"{text}\n{r.prompt}",
        fixed_env={
            **_route_env(h, ep),
            **hooks.env,
            **tmp_env,
            **agent_home,
            **MT.launch_env(h.mcp),
        },
        home=home,
        pass_env=pass_env,
        io_log=IV.for_launch(r.repo, r.cfg, r.agent),
        **opts,
    )
    if isinstance(spec, Result):
        return spec
    spec = replace(spec, argv=(*spec.argv, *hooks.args))
    fact = h.facts.get("headless.argv", {}).get("s", "unrecorded")
    notes = tuple(
        n
        for n in (
            f"headless.argv fact: {fact}",
            rules_note,
            hooks.note,
            login_note,
            sandbox_note,
            env_in.note,
            spill_note(r.repo, r.cfg, r.harness),
        )
        if n
    )
    return Prep(b, spec, hooks, None, home, notes, _route_values(ep, key, r)["model"])


def cleanup(home: Path) -> OC.CleanupReport:
    """Remove the hook files and git hook ``prepare`` installed and the lane's private files
    (the home itself is the caller's). What could not be removed is the report's ``not_ended``."""
    out = LH.remove(Path(home))
    private = Path(home) / PRIVATE_DIR
    try:
        AU.remove(Path(home), private)  # the read-only login copies, before their manifest goes
    except AuthError as e:  # the manifest stays: it is the only record of the copies to remove
        kept = f"login copies not removed, {private} kept: {e}"
        return OC.CleanupReport((out, kept), (kept,))
    if private.is_dir():
        fsio.rmtree_owned(private)
    return OC.CleanupReport((out,))


def conformance(
    prep: Prep, params: cf.Params, *, revoke: Callable[[], None] | None = None, lane: str = ""
) -> cf.Report:
    """Grade the lane (SW-conformance levels 1 to 7) with its own hook probe. Pass a stub
    binary in tests; a real model is never reached unless the caller does."""
    return cf.run(
        lane or prep.spec.name,
        ProcessHeadless(),
        prep.spec,
        params,
        hook_probe=LH.hook_probe(prep.home),
        revoke=revoke,
    )


GENERIC = Extension(
    transport=HEADLESS_TRANSPORT,
    select=select_binary,
    prepare=prepare,
    cleanup=cleanup,
    conformance=conformance,
)


def _opencode_prepare(r: PrepareRequest) -> Any:
    # A route whose tool_call is only `unverified` must still launch (Bc64f9048f5): the launch
    # is the live probe that verifies it, so tool calls are not REQUIRED to be verified here.
    return OC.prepare(
        r.cat,
        r.route,
        repo=r.repo,
        worktree=r.worktree,
        home=r.home,
        agent=r.agent,
        prompt=r.prompt,
        item=r.item,
        state=r.state,
        model=r.model,
        binary=r.binary,
        require_tools=False,
        cfg=r.cfg,
        session=r.session,
        descriptor=descriptor(r.harness, r.repo),
    )


def _opencode_select(harness: str, root: Path | None) -> OC.Binary | Result:
    return OC.select((harness,))


for _name in OC.BINARIES:  # the opencode family keeps its provider block and hook plugin
    EXTENSIONS.register(
        Extension(
            transport=OC.TRANSPORT,
            select=_opencode_select,
            prepare=_opencode_prepare,
            cleanup=OC.cleanup,
            conformance=OC.conformance,
        ),
        name=_name,
    )
