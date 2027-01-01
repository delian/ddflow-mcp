"""Configuration: read every knob with its source, or change one.

A config append is validated against the MERGED text, not against what is already on
disk. Validating the state you are replacing has checked nothing.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...config import RENAMED, SECTION_CLASSES, ReviewConfig, is_source_tree, repairing
from ...core import outcome as O
from ...core.handlers.asks import asks_of
from ...infra import tomlcfg as TC
from ...infra import worktree as W
from ...services import approval as AP
from ...services import configcommit as CC
from ...services import configwrite as CW
from ...services.approvals import class_states as APCS
from ...services.approvals import consume as CN
from ...services.approvals.canon import Canon
from ...services.config_shadow import shadow_report
from ...views import default_toml as D
from ...views import human
from .. import mcp_snapshot
from .._base import _load
from ..knowledge import session_note
from .config_landing import Plan, Spent, land, not_the_operators
from .config_landing import plan as landing_plan


@dataclass
class ConfigEdit:
    """One config change, or a read. `set`+`value` OR `append_toml`, never both.

    `local` sends the change to the git-ignored `.ddflow/local/config.toml`: this
    machine's endpoints, hosts, keys' variable names and sizing. Without it the change
    goes to the committed `.ddflow/config.toml`, which every clone receives.

    `defaults` reads the packaged `default.d/` instead of any project file, and `write`
    with it regenerates that file in ddflow's own source tree.
    """

    set: str = ""
    value: str = ""
    append_toml: str = ""
    filter: str = ""
    explain: bool = False
    origin: bool = False
    local: bool = False
    defaults: bool = False
    write: bool = False
    #: Whether a `set` operation explicitly supplied a value. `value=""` is a real write
    #: (clear a string knob), distinct from a lone key used as a read.
    value_set: bool = False


def _set_value(key: str, value: str) -> object:
    """Keep text for a string-declared knob; let other knobs spell their TOML type."""
    current = RENAMED.get(key, (key, "", ""))[0]
    section, _, knob = current.partition(".")
    cls = SECTION_CLASSES.get(section)
    declared = cls.__dataclass_fields__.get(knob) if cls else None
    return value if declared and declared.type in (str, "str") else CW.Spelled(value)


def _packaged_defaults(repo: Path, write: bool) -> O.Outcome:
    """`config defaults`: the packaged file, or with ``write`` the file regenerated.

    Only a source tree inside ``repo``: a worktree's `ddflow` on PATH is the primary's code,
    so its templates are another tree's, and an installed ddflow's are not a checkout at all,
    even in a `.venv` under the repository.
    """
    path = D.PACKAGED_DIR
    if not write:
        text = D.current()
        if not text:
            return O.failed("config", f"{path} is missing: this ddflow is damaged", text="")
        return O.ok("config", path=str(path), text=text)
    if not (is_source_tree(path) and path.resolve().is_relative_to(Path(repo).resolve())):
        return O.refused(
            "config",
            f"{path} is not this repository's source: run `python -m ddflow.views.default_toml` "
            "from the source tree it belongs to",
            path=str(path),
            text="",
        )
    changed = D.write()
    return O.ok(
        "config",
        path=str(path),
        changed=changed,
        text=f"{path}: {'rewritten' if changed else 'current'}",
    )


def _said(added: list[str]) -> str:
    if not added:
        return ""
    return "\nadded to .gitattributes (tracked -- commit it with the config):\n" + "\n".join(
        f"  {ln}" for ln in added
    )


def _extra_keys(cfg) -> set[str]:
    """The keys `[enforce].machine_local_keys` adds to the machine-local classification.

    Read through the attribute directly, not `getattr(..., None)`: the dead-knob ratchet
    (tests/test_ratchet_no_dead_knobs.py) is a NAME-based scan and cannot see a read that
    spells the knob as a `getattr` string literal, so it would report a knob that this very
    function consumes as dead (bug B21ec47765c). ``config.enforce`` is an `EnforceConfig`
    dataclass with `machine_local_keys` defaulting to ``[]``, so the attribute is always present.
    """
    return set(cfg.enforce.machine_local_keys)


def _default_layer(cfg, edit: ConfigEdit) -> str:
    """The layer ``edit`` writes to: the one it names, except that a machine-local key or
    a reviewer/companion-only TOML document without one defaults to the local layer
    (DX-machine-local-keys: how many workers THIS machine runs, and which reviewers and
    endpoints serve it, are not the next machine's answers). `[enforce].machine_local_keys`
    extends the shipped classification held in `services.configwrite`."""
    if edit.local:
        return "local"
    if edit.set:
        return CW.machine_local_layer(_extra_keys(cfg), edit.set) or "file"
    if not edit.append_toml:
        return "file"
    try:
        tables = set(tomllib.loads(edit.append_toml))
    except tomllib.TOMLDecodeError:
        tables = set()
    return "local" if CW.machine_local_tables(_extra_keys(cfg), tables) else "file"


def _with_origins(cfg, rows, origin: bool, *, root):
    """``rows`` with each row's ``origin`` (file:line) added from ``cfg.origins``.

    Origins are stamped on demand here, not in `Config.load`: the load path must not parse
    the files a second time for a hook that never asks for origin (the load budget)."""
    if not origin:
        return rows
    if not cfg.origins and root is not None:
        cfg._record_origins(TC.layer_path(root, "file"))
        cfg._record_origins(TC.layer_path(root, "local"))
    for row in rows:
        row["origin"] = cfg.origins.get(
            row["key"], cfg.origins.get(row["key"].partition(".")[0], "")
        )
    return rows


def _rows(cfg, explained, origin: bool, *, root):
    """The `config` read rows, with origin attached when asked (kept out of `configure`, whose
    complexity budget is already at its ceiling)."""
    rows = [{"key": k, "value": v, "source": s, "doc": d} for k, v, s, d in explained]
    return _with_origins(cfg, rows, origin, root=root)


def refuse_local_from_worktree(
    repo: Path, edit: ConfigEdit, where: Path | None
) -> O.Outcome | None:
    """Refuse a `--local` write a linked worktree asked for, naming the shared layer.

    The machine-local layer (`.ddflow/local/config.toml`) is read from the PRIMARY checkout:
    `Config.load` resolves `--repo <worktree>` and a worktree cwd to the primary -- the shared
    event-log root -- so a lane writing `--local` from its own tree changes the file every
    other lane reads (bug B6cf0b2a732). Writing the WORKTREE's own `.ddflow/local/config.toml`
    instead would write a file nothing reads, which is worse than an error, so the write is
    refused rather than pointed anywhere else.

    Only the EXPLICIT `--local` write is judged here: it names the target in the command
    line, so the refusal names what it would change. ``where`` is the caller's own start
    (`--repo` / `DDFLOW_REPO` / cwd), the surface passes it so this does not run for a bare
    in-process `configure` call that has no caller location.
    """
    if not edit.local or where is None:
        return None
    # Only an actual WRITE is judged: ``set`` reads with no ``value`` (a lone key, or
    # ``--explain``/``--origin``) write nothing. ``append_toml`` names its text, a write.
    if not edit.append_toml and not (edit.set and (edit.value_set or edit.value != "")):
        return None
    try:
        primary = W.repo_root(repo).resolve()
    except W.GitError:
        return None
    tree = W.files_tree(primary, where)
    if tree == primary:
        return None
    return O.refused(
        "config",
        "--local writes the machine-local layer, which resolves to the PRIMARY checkout's "
        f"shared {TC.layer_path(repo, 'local')} (read by every worktree); writing it from "
        f"the linked worktree {tree} would change every other lane. Run the command "
        "from the primary checkout to set it, or drop --local for the committed "
        ".ddflow/config.toml.",
        key=edit.set,
        rows=[],
        text="",
    )


def _config_refused(why: str, **data: Any) -> O.Outcome:
    return O.refused("config", why, rows=[], text="", **data)


@dataclass(frozen=True)
class _Target:
    """Where one config write lands: the layer, and the checkout holding its file."""

    layer: str
    #: The checkout written: the caller's own tree for the committed layer
    #: (`infra.worktree.files_tree`), the primary for the machine-local one.
    tree: Path
    #: ``tree`` as the log stores a worktree path; "" for the primary checkout.
    label: str


def _target(repo: Path, layer: str, where: Path | None) -> _Target:
    """The checkout ``layer``'s file is written in for a caller standing at ``where``.

    The committed layer reaches the project through the caller's branch, so it is the
    caller's own checkout (B542ea15064); the machine-local layer is one per machine, read
    from the primary by every worktree, and stays there."""
    tree = Path(repo) if layer == "local" else W.files_tree(repo, where)
    if tree.resolve() == Path(repo).resolve():
        return _Target(layer, Path(repo), "")
    return _Target(layer, tree, W.store_path(repo, tree))


def _edit_of(edit: ConfigEdit) -> CW.Edit:
    """The writer's edit for ``edit``. What a person typed: `5` and `true` are literals
    unless the knob declares text."""
    if edit.set:
        return CW.SetPairs([(edit.set, _set_value(edit.set, edit.value))])
    return CW.AppendText(edit.append_toml)


def _write_refused(error: str, edit: ConfigEdit) -> O.Outcome:
    """The outcome of a write the writer refused or could not make: nothing was written."""
    # A key that is not plain (D-plain-keys) is refused, not failed: exit 3.
    done = O.refused if isinstance(error, CW.KeyRefused) else O.failed
    if edit.set:
        return done("config", error, key=edit.set, value=edit.value, rows=[], text="")
    return done("config", error, path="", rows=[], text="")


def _approval_stamp(
    log,
    cfg,
    state,
    edit: ConfigEdit,
    target: _Target,
    approval: str,
    marked: bool,
    lands: Plan | None = None,
) -> Spent:
    """The refusal, or the stamp and the use of the operator's approval of this write, which with
    ``lands`` is committed to main at once."""
    if not marked:
        return Spent(
            _config_refused(
                "--approval is an agent's route; a person configures it directly",
                key=edit.set or "append-toml",
                value=edit.value,
            )
        )
    if cfg.sources.get("agent.id") == "derived":
        return Spent(
            _config_refused(
                "config approval requires a named agent. Set --agent or DDFLOW_AGENT to your "
                "own identity and use it for both the request and the later application.",
                key=edit.set or "append-toml",
            )
        )
    # A config approval may loosen a check, so only the agent that asked spends it: stricter
    # than the general rule that an approval binds the command. Refused before it is used.
    row = asks_of(state).get(approval) or {}
    asker = row.get("requested_by", "")
    why = ""
    if asker and asker != log.agent_id:
        why = (
            f"{approval} was requested by {asker}, not {log.agent_id}: request your "
            "own with `--approval request`"
        )
    elif lands is not None:
        why = not_the_operators(row)
    if why:
        return Spent(_config_refused(f"refusing: {why}", key=edit.set, value=edit.value))
    approval_target = edit.set or edit.append_toml
    canon = Canon(
        verb="config.set",
        agent=log.agent_id,
        item=edit.set or "append-toml",
        target=edit.value if edit.set else approval_target,
        # The checkout is bound twice over: in the state digest, and as an argument the
        # person reads in the request. An approval for one checkout is not one for another.
        # So is the commit to main: an approval that did not say it is none for it.
        args={
            **({APCS.CONFIG_SET_TREE: target.label} if target.label else {}),
            **(lands.args() if lands is not None else {}),
        },
        state=APCS.config_set_state(
            edit.set or "append-toml", approval_target, target.layer, target.label
        ),
    )
    decision = CN.operator_gate(
        log, cfg, canon, approval_id=approval, extra=lands.evidence if lands is not None else None
    )
    if not decision.ok:
        # `approval` is truthy and `auto` defaults True, so `operator_gate` never returns
        # the unprefixed "to ask the operator" steering message: every refusal is already
        # prefixed here -- adding "refusing: " stacked it
        # (B-config-phase-doubled-refusing-prefix).
        return Spent(_config_refused(decision.message, key=edit.set, value=edit.value))
    return Spent(stamp=decision.stamp, use=decision.use)


def _landing(repo: Path, cfg, edit: ConfigEdit, target: _Target) -> Plan | str | None:
    """The commit to main this approved write is made with, why it cannot be made now, or None for
    a write that is none of main's (`configcommit.applies`), or adds a block and no one setting."""
    if not edit.set or target.layer != "file" or target.label or not CC.applies(repo, cfg):
        return None
    dry = CW.apply_edit(
        repo, _edit_of(edit), layer="file", dry_run=True, approved=True, tree=target.tree
    )
    if dry.error:
        return str(dry.error)
    return landing_plan(repo, edit.set, CW._literal(_set_value(edit.set, edit.value)), dry.text)


def _tree_note(target: _Target) -> str:
    """What a committed write in a linked worktree means here: nothing, until it lands."""
    if not target.label:
        return ""
    return (
        f"\n  written in the linked worktree {target.label}: commit it on that branch; "
        "it takes effect when the branch lands"
    )


def _tree_data(target: _Target) -> dict[str, str]:
    """The worktree fields of a write's answer; none for a write in the primary."""
    if not target.label:
        return {}
    return {"tree": target.label, "tree_note": _tree_note(target)}


def _set_knob(
    repo: Path,
    edit: ConfigEdit,
    *,
    defaulted: bool,
    target: _Target,
    person: bool,
    stamp: dict[str, Any],
    agent: str,
) -> O.Outcome:
    layer = target.layer
    res = CW.apply_edit(
        repo,
        _edit_of(edit),
        layer=layer,
        person=person,
        approved=bool(stamp),
        agent=agent,
        tree=target.tree,
    )
    if res.error:
        return _write_refused(res.error, edit)
    literal = CW._literal(_set_value(edit.set, edit.value))
    shadow = shadow_report(repo, edit.set, layer)
    # The file the writer wrote, never one computed beside it: the two disagreed (B542ea15064).
    written = str(res.path)
    return O.ok(
        "config",
        key=edit.set,
        value=edit.value,
        literal=literal,
        path=written,
        local=layer == "local",
        **_tree_data(target),
        rows=[],
        gitattributes_added=res.attributes_added,
        text=f"{edit.set} = {literal}  ({written})"
        + _tree_note(target)
        + (
            f"\n  machine-local key {edit.set}: this machine's own answer, defaulted "
            f"to the local layer; [enforce].machine_local_keys extends which keys do"
            if defaulted
            else ""
        )
        + shadow["shadow_note"]
        + _said(res.attributes_added),
        **shadow,
        **({"approval": stamp} if stamp else {}),
    )


def _append_blocks(
    repo: Path,
    edit: ConfigEdit,
    *,
    defaulted: bool,
    target: _Target,
    person: bool,
    stamp: dict[str, Any],
    agent: str,
) -> O.Outcome:
    # Validated BEFORE writing: an agent composing TOML gets a parse error back as a
    # readable message instead of leaving the project with a config no later command
    # can load.
    layer = target.layer
    res = CW.apply_edit(
        repo,
        _edit_of(edit),
        layer=layer,
        person=person,
        approved=bool(stamp),
        agent=agent,
        tree=target.tree,
    )
    if res.error:
        return _write_refused(res.error, edit)
    return O.ok(
        "config",
        path=str(res.path),
        appended=True,
        local=layer == "local",
        **_tree_data(target),
        rows=[],
        gitattributes_added=res.attributes_added,
        text=f"appended to {res.path}"
        + _tree_note(target)
        + (
            "\n  machine-local document (reviewer/companion blocks): this machine's own "
            "reviewers and endpoints, defaulted to the local layer; [enforce]."
            "machine_local_keys extends which keys do"
            if defaulted
            else ""
        )
        + _said(res.attributes_added),
    )


def _unwritable(repo: Path, edit: ConfigEdit, target: _Target, agent: str) -> O.Outcome | None:
    """Why this write would be refused even WITH the operator's approval, or None.

    Asked before an approval is requested or spent: a single-use approval must not be
    spent on a write that then does not land, and a person must not be asked to approve one
    that never could (B542ea15064). A dry run of the very write, so the two cannot differ."""
    res = CW.apply_edit(
        repo,
        _edit_of(edit),
        layer=target.layer,
        approved=True,
        agent=agent,
        tree=target.tree,
        dry_run=True,
    )
    return _write_refused(res.error, edit) if res.error else None


def _change(
    repo: Path,
    edit: ConfigEdit,
    loaded: tuple[Any, Any, Any],
    layer: str,
    *,
    where: Path | None,
    agent: str,
    approval: str,
) -> O.Outcome:
    """Write ``edit``: a person's as it is, an agent's with the operator's ``approval``."""
    log, cfg, state = loaded
    # Asked once, and only for a write: it decides both the approval route and the guards.
    marked = bool(AP.agent_marker(agent))
    target = _target(repo, layer, where)
    # Machine-local keys (parallelism, reviewers, companions) default to the local layer:
    # this machine's own answer must not reach the committed file silently (DX-machine-local-keys).
    defaulted = not edit.local and layer == "local"
    lands = None
    if approval:
        if marked and (unwritable := _unwritable(repo, edit, target, agent)) is not None:
            return unwritable
        lands = _landing(repo, cfg, edit, target) if marked else None
        if isinstance(lands, str):  # said before anybody is asked, or an approval is used
            return _config_refused(f"refusing: {lands}", key=edit.set, value=edit.value)

    def write(stamp: dict[str, Any]) -> O.Outcome:
        return (_set_knob if edit.set else _append_blocks)(
            repo,
            edit,
            defaulted=defaulted,
            target=target,
            person=not marked,
            stamp=stamp,
            agent=agent,
        )

    def spend() -> Spent:
        return _approval_stamp(log, cfg, state, edit, target, approval, marked, lands)

    if approval and lands is not None and approval != CN.REQUEST:
        done = land(
            repo,
            cfg,
            lands,
            approval,
            again=lambda: _landing(repo, cfg, edit, target) or "main is not for this write",
            spend=spend,
            write=write,
            give_back=lambda use, why: CN.give_back(log, approval, use, why=why),
        )
    else:
        spent = spend() if approval else Spent(stamp={})
        if spent.refused is not None:  # an Outcome that refused is falsy
            return spent.refused
        done = write(spent.stamp or {})
    if done:  # the MCP shim reads its settings from there: the next connection has them
        mcp_snapshot.refresh_limits(repo)
    return done


@repairing()
def configure(
    repo: Path,
    edit: ConfigEdit | None = None,
    *,
    agent: str = "",
    approval: str = "",
    where: Path | None = None,
) -> O.Outcome:
    """Read every knob with its source, or change one.

    A named agent may drive a change through an operator's approval (verb config.set): with
    `--approval request` it files the request the operator answers anywhere, with
    `--approval ID` it applies the change and records the approval. A person configures
    directly and is unchanged. An append is validated against the MERGED text — see the
    module docstring for why validating what is already on disk checks nothing.

    ``where`` is the caller's own location (`--repo` / `DDFLOW_REPO` / cwd): the committed
    layer is written in that checkout, the primary or a linked worktree of it, and the
    answer names the file. Without it (a bare in-process call) that is ``repo``.
    """

    edit = edit or ConfigEdit()
    if edit.defaults:
        return _packaged_defaults(repo, edit.write)
    log, cfg, state = _load(repo, agent)
    layer = _default_layer(cfg, edit)
    if edit.set or edit.append_toml:
        return _change(
            repo, edit, (log, cfg, state), layer, where=where, agent=agent, approval=approval
        )

    explained = cfg.explain()
    if edit.filter:
        explained = [(k, v, s, d) for k, v, s, d in explained if edit.filter in k]
    rows = _rows(cfg, explained, edit.origin, root=repo)
    out = O.ok(
        "config", rows=rows, explain=edit.explain, origin=edit.origin, filter=edit.filter, text=""
    )
    out.data["text"] = human.render(out)
    return out


_BUDGET_KNOBS = ("review.max_rounds", "review.on_exceed", "review.delta_default")


def _budget_keys(edit: ConfigEdit) -> list[str]:
    """The `review.*` knobs this edit sets, parsed (not substring-matched): quoting,
    spacing and a commented-out header do not change what TOML says."""

    def norm(k: str) -> str:
        return ".".join(seg.strip().strip("\"'") for seg in k.split("."))

    # `configure` applies `set` and returns; an `append_toml` beside it is never written
    # (the probe is in tests/test_review_budget.py), so only the one that IS applied counts.
    if edit.set:
        return [k for k in _BUDGET_KNOBS if norm(edit.set) == k]
    try:
        table = tomllib.loads(edit.append_toml).get("review")
    except tomllib.TOMLDecodeError:
        return []
    if not isinstance(table, dict):
        return []
    return [f"review.{k}" for k in table if f"review.{k}" in _BUDGET_KNOBS]


def report_budget_change(
    repo: Path, edit: ConfigEdit, out: O.Outcome, *, agent: str = ""
) -> O.Outcome:
    """Tell the operator when an AGENT (the MCP surface) changed the review budget.

    The cap and what happens past it are the operator's to approve (`approvals.config_guard`,
    Qc2b66dc53e); whatever change of the budget does go through is never silent.
    The change is returned as a NOTE and recorded as a session note the operator reads
    in `session show` and the brief; a per-item exception is `ddflow review --force
    --reason`, which is recorded on the gate instead.
    """
    if out.exit != O.OK:
        return out
    touched = _budget_keys(edit)
    if not touched:
        return out

    default = ReviewConfig()
    local = bool(out.data.get("local", edit.local))
    layer = "machine-local (.ddflow/local)" if local else "shared (.ddflow/config.toml)"
    revert = "; ".join(
        f"`ddflow config --set {k} {str(getattr(default, k.split('.')[1])).lower()}"
        f"{' --local' if local else ''}`"
        for k in touched
    )
    note = (
        f"NOTE FOR THE OPERATOR: the review budget was changed over MCP "
        f"({', '.join(touched)}; {layer} layer). Shipped default: {default.max_rounds} full "
        f"rounds per gate, on_exceed = {default.on_exceed!r}, delta_default = "
        f"{str(default.delta_default).lower()}. If you did not ask for this, "
        f"revert it with {revert}. Recorded as a session note."
    )

    session_note(repo, "", note, agent=agent)
    out.data["text"] = (out.data.get("text") or "") + "\n" + note
    return out
