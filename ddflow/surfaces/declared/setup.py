"""The setup commands, declared once: config, adopt, import and doctor, with the tools of
configure, setup, upgrade and import_verify.

`surfaces/parsers/` registers their command-line halves and `surfaces/tools/` takes their MCP
entries (D-unify 4, B-uni-cmd-migrate.6-rest). `config` and `adopt` are served by tools of other
names (`ddflow_configure`, `ddflow_setup`); `upgrade`'s command line stays hand-written (an
optional value on a flag, a `--confirm` list, a `--restore` that stands alone), its tool is
declared here.
"""

from __future__ import annotations

from ...views.output_caps import from_args as _cap
from ..ifaceview import client_view
from ..registry import Command, Param, by_tool
from ..startcost_texts import start_texts
from ..tools._common import _AGENT_LIST, _api, _configure_reported
from ..vocabulary import sources
from .capflags import capped


def doctor_history_kwargs(a):
    """The `doctor` keyword arguments that decide how history is replayed, from the CLI args.

    `--accept-history`/`--accept-lost-events` and the four `--history-*` words are read the
    same way by the declarative `doctor` command and the rendered `ddflow doctor` surface."""
    return {
        "accept_lost_events": bool(getattr(a, "accept_lost_events", False)),
        "accept_history": bool(getattr(a, "accept_history", False)),
        "fix_stale_globs": bool(getattr(a, "fix_stale_globs", False)),
        "history": (
            str(getattr(a, "history_reason", "") or ""),
            str(getattr(a, "history_note", "") or ""),
            str(getattr(a, "history_only", "") or ""),
            str(getattr(a, "approval", "") or ""),
        ),
    }


def _self_request(a, agent: str = ""):
    """`ddflow_upgrade`'s `self` argument as the self-upgrade request, None without it."""
    mode = str(a.get("self") or "")
    if not mode:
        if a.get("to"):
            raise ValueError("`to` only goes with `self`")
        return None
    if mode not in ("run", "dry-run", "rollback"):
        raise ValueError(f"`self` is run, dry-run or rollback, not {mode!r}")
    return _api().setup.SelfUpgrade(
        target=str(a.get("to") or ""),
        dry_run=mode == "dry-run",
        rollback=mode == "rollback",
        confirm=[str(x) for x in (a.get("confirm") or [])],
        reason=str(a.get("reason") or ""),
        surface="mcp",
        agent=agent,
        approval=str(a.get("approval") or ""),
    )


def _configure_checked(repo, a, agent, called_from=None):
    """Reject a value without its key instead of falling through to a knob listing.

    An explicit ``filter`` remains a read-only query, and ``set`` plus ``value`` remains the
    explicit write, matching the public CLI grammar (B44677c9b88).
    """
    if "value" in a and not a.get("set"):
        raise ValueError("a value alone sets nothing: ddflow config KEY VALUE [--local]")
    return _configure_reported(repo, a, agent, called_from=called_from)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("config",),
        reason="covered by ddflow_configure, which reads and writes the same knobs",
        via=("ddflow_configure",),
        summary="print every knob, its value and its source",
        params=(
            Param("explain", type="boolean"),
            Param("filter", default=""),
            Param("origin", type="boolean"),
            Param(
                "set",
                help="edit one key in place, e.g. --set gate.unit_tests.command 'pytest -q'",
                default="",
            ),
            Param(
                "value",
                help="the value, when --set is used; or `KEY VALUE` with no --set (ddflow config review.max_rounds 0 --local); or `defaults`, to print the packaged default.toml",
                positional=True,
                nargs="*",
                default=[],
            ),
            Param(
                "write",
                type="boolean",
                help="with `defaults`: regenerate the packaged default.toml in ddflow's own source tree",
            ),
            Param(
                "append_toml",
                help="append this TOML to .ddflow/config.toml (validated first)",
                default="",
            ),
            Param(
                "local",
                type="boolean",
                help="write --set/--append-toml to the git-ignored .ddflow/local/config.toml: this machine's endpoints, hosts, key variables and sizing, never committed",
            ),
            Param(
                "approval",
                help="With key and value: an agent's route: 'request' files an operator approval, an approval id applies the edit.",
                default="",
                cli_help="with --set KEY VALUE: an agent's route (`request` files an operator approval to answer anywhere, an approval id applies and records it); a person configures directly",
            ),
        ),
    ),
    Command(
        path=(),
        tool="ddflow_configure",
        prose_reason="prints every knob with its documentation and its source",
        description='Read or write .ddflow/config.toml (WRITES). No arguments: every knob with value, source and meaning. `set` edits one dotted key in place (preferred); `toml` APPENDS a fragment, e.g.\n[gate.unit_tests]\ncommand = "pytest -q -n auto"\n(needs pytest-xdist). The committed file is generic project policy; anything of THIS machine or operator (a reviewer endpoint, a host, a key variable, worker counts) goes with local=true to the git-ignored .ddflow/local/config.toml, read last and never committed. A reviewer there is a `[[reviewer]]` block; `ddflow_reviewers_detect` write=true writes one.',
        kind="config",
        prose=True,
        call=_configure_checked,
        wants_called_from=True,
        # PROSE, and `explain=True`: the string path was `config --explain`, which is
        # every knob with its documentation AND its source. The source is the half an
        # operator debugging a setting cannot do without.
        payload="text",
        params=(
            Param(
                "set",
                help="Dotted key to set, e.g. 'gate.unit_tests.command'. Preferred: it edits in place and works whether or not the section exists.",
                mcp_only=True,
            ),
            Param("value", help="The value for `set`.", mcp_only=True),
            Param(
                "toml",
                help="A whole TOML block to append. Fails if it would duplicate an existing table — use `set` instead then.",
                mcp_only=True,
            ),
            Param("filter", help="Only show knobs whose name contains this.", mcp_only=True),
            Param(
                "origin",
                type="boolean",
                help="With `explain=true`, add each knob's origin (the file and line the winning layer read it from), not only its layer name.",
                mcp_only=True,
            ),
            Param(
                "local",
                type="boolean",
                help="Write `set`/`toml` to the git-ignored .ddflow/local/config.toml instead of the committed config: for this machine's endpoints, hosts, key variables and sizing.",
                mcp_only=True,
            ),
            Param(
                "approval",
                help="Guarded writes: 'request' files an operator approval; their approval id applies it.",
                mcp_only=True,
            ),
            Param(
                "defaults",
                type="boolean",
                help="Print the packaged default.toml (every shipped default and the default workflow) instead of the knobs; cut on a line boundary, its end names `ddflow config defaults` for the whole file.",
                mcp_only=True,
            ),
        ),
    ),
    Command(
        path=("adopt",),
        reason="covered by ddflow_setup",
        via=("ddflow_setup",),
        summary="install ddflow into this project for one or more agents",
        params=(
            Param(
                "agents",  # GENERATED from the registry, never typed. A hand-kept list here drifted the moment
                # `cursor` was added, and `test_every_supported_agent_is_named_where_a_user_would_look`
                # exists because of it: a capability nobody can find is one nobody uses.
                help=f"comma-separated: {_AGENT_LIST()} (default: all)",
                default="",
            ),
            Param("docs", help="where to write the drivers", default="docs/ddflow"),
            Param(
                "launch",
                help="how agents spawn the MCP server: 'auto' prefers uvx for an install from a package index and this installation otherwise; 'docker' needs no Python toolchain at all",
                default="auto",
                choices=("auto", "uvx", "docker", "python"),
            ),
            Param(
                "image",
                help="container image used by --launch docker",
                default="ghcr.io/OWNER/ddflow:latest",
            ),
            Param(
                "refresh_docs",
                type="boolean",
                help="rewrite ONLY the driver docs, the AGENTS.md/CLAUDE.md blocks and the agents' native rules from this ddflow's templates; leaves MCP launches, hooks and command files alone (what `doctor` points to when drivers lag)",
            ),
            Param(
                "plan",
                type="boolean",
                help="with --refresh-docs: report what it would rewrite without writing anything (a diff/plan mode)",
            ),
        ),
    ),
    Command(
        path=(),
        tool="ddflow_setup",
        prose_reason="a checklist of what it wrote and what to do next",
        description="Install ddflow into this repository: creates .ddflow/, writes the driver "
        "and the AGENTS.md section, and registers nothing else. Run this ONCE per "
        "project, then set your test command with ddflow_configure. Safe to re-run "
        "— it updates a managed block and leaves your own prose alone.",
        kind="setup",
        prose=True,
        call=lambda repo, a, agent, called_from=None: _api().adopt_project(
            repo,
            _api().Adoption(
                agents=a.get("agents", "") or "", refresh_docs=bool(a.get("refresh_docs"))
            ),
            agent=agent,
            called_from=called_from,
        ),
        # PROSE: a checklist of what it wrote and what to do next.
        payload="text",
        # Where the server stands decides where the committed files go: a linked
        # worktree's own checkout, not the shared primary (bug B1e7ad10c6c). A foreign
        # `as_agent` is not standing in the connection's tree (B11e4c5a185), so it is
        # asked from the primary, as from a CLI run there -- never the parent's branch.
        wants_called_from=True,
        params=(
            Param(
                "agents",  # GENERATED from the registry. Hand-kept copies of this list have drifted twice; an agent
                # reads this spec to decide what it may pass.
                help="Comma-separated agents to write driver deltas for: "
                f"{_AGENT_LIST()}. Default: all.",
                mcp_only=True,
            ),
            Param(
                "refresh_docs",
                type="boolean",
                help="Rewrite ONLY the driver docs, AGENTS.md/CLAUDE.md blocks and adopted agents' native rules from this ddflow's templates (no MCP, hook or command-file changes), e.g. when ddflow_doctor notes drift. Refused on a never-adopted project.",
                mcp_only=True,
            ),
        ),
    ),
    Command(
        path=(),
        tool="ddflow_upgrade",
        flag_exempt={
            "--dry-run": "the `self` argument is run, dry-run or rollback (tools/list byte budget)",
            "--rollback": "the `self` argument is run, dry-run or rollback (tools/list byte budget)",
            "--yes": 'over MCP the operator\'s consent is confirm ["self"] and reason, as for every confirm',
        },
        description='What upgrading to the running ddflow would change, by category; operator-set values need `confirm`. Writes nothing unless `apply` (`plan` false = all): saves originals, applies, returns the plan left; exit 3 while an item needs `confirm`. Alone: `restore`, `check` (newer release?), `status`, `history`, `self` (confirm ["self"] + reason). `resume` finishes an interrupted apply. Exit 0 up to date, 1 items.',
        wants_progress=True,
        call=lambda repo, a, agent, on_progress=None: _api().upgrade(
            repo,
            plan=a.get("plan") if isinstance(a.get("plan"), bool) else None,
            apply=str(a.get("apply") or ""),
            confirm=[str(x) for x in (a.get("confirm") or [])],
            reason=str(a.get("reason") or ""),
            backup=str(a.get("backup") or ""),
            snapshot=bool(a.get("snapshot")),
            restore=str(a.get("restore") or ""),
            check=bool(a.get("check")),
            selfup=_self_request(a, agent),
            status=bool(a.get("status")),
            history=bool(a.get("history")),
            resume=bool(a.get("resume")),
            on_progress=on_progress,
            agent=agent,
            client_view=client_view(repo),
        ),
        # The plan's fields; an apply also carries what it did (`applied`) and a restore what
        # it put back (`restored`), so the body is the same parsed value as the CLI's `--json`.
        payload=lambda a: (
            _api().setup.UPGRADE_SELF_PAYLOAD
            if a.get("self")
            else _api().setup.UPGRADE_STATUS_PAYLOAD
            if a.get("status")
            else _api().setup.UPGRADE_HISTORY_PAYLOAD
            if a.get("history")
            else _api().setup.UPGRADE_CHECK_PAYLOAD
            if a.get("check")
            else _api().setup.UPGRADE_RESTORE_PAYLOAD
            if a.get("restore")
            else _api().setup.UPGRADE_APPLY_PAYLOAD
            if (a.get("apply") or a.get("plan") is False or a.get("resume"))
            else _api().setup.UPGRADE_PAYLOAD
        ),
        params=(
            Param("plan", type="boolean", help="Dry run (default); false applies.", mcp_only=True),
            Param("apply", help="Categories: all, or a comma list.", mcp_only=True),
            Param(
                "confirm",
                type="array",
                help="apply: keys the operator accepts (needs reason).",
                mcp_only=True,
            ),
            Param("reason", help="Why they accept it.", mcp_only=True),
            Param("backup", help="local, snapshot or none.", mcp_only=True),
            Param("snapshot", type="boolean", help="apply: git snapshot.", mcp_only=True),
            Param("restore", help="Undo: backup name or latest; alone.", mcp_only=True),
            Param("check", type="boolean", help="Newer ddflow out? Alone.", mcp_only=True),
            Param("status", type="boolean", help="Show state.", mcp_only=True),
            Param("history", type="boolean", help="List upgrades.", mcp_only=True),
            Param("resume", type="boolean", help="Finish interrupted.", mcp_only=True),
            Param("self", help="Upgrade ddflow itself: run, dry-run or rollback.", mcp_only=True),
            Param("to", help="With self: the version.", mcp_only=True),
            Param(
                "approval",
                help="With self: a person's approval id (a refusal files it).",
                mcp_only=True,
            ),
        ),
    ),
    Command(
        path=("import",),
        summary="propose the existing project's work, lessons and decisions (exit 2 = nothing)",
        tool="ddflow_import",
        flag_exempt={"--verify": "covered by ddflow_import_verify, its own tool"},
        description="For a project that ALREADY HAS HISTORY and is adopting ddflow now: reads its todo checklists, lessons corpus, ADR files and unmerged branches and proposes them as queue items. Reports by default; writes NOTHING until `apply` is true. Call it right after `ddflow_setup` on any repository that is not brand new. The proposal is a GUESS: the `import-existing-project` prompt walks through fixing it. Exit 2: nothing found.",
        call=lambda repo, a, agent: _api().import_project(
            repo,
            apply=bool(a.get("apply")),
            include_done=bool(a.get("include_done")),
            max_tasks=int(a.get("max_tasks") or 0),
            agent=agent,
        ),
        payload="",
        params=(
            Param(
                "apply",
                type="boolean",
                help="Write the proposal. Default false: look first.",
                cli_help="write them; default is a dry run",
            ),
            Param(
                "verify",
                type="boolean",
                help="report what was already imported and whether it is still true: source drift, vanished source files, and the globs and decisions the import left for a human (exit 1 = findings, 2 = nothing imported)",
                cli_only=True,
            ),
            Param(
                "include_done",
                type="boolean",
                help="Also import already-ticked items as completed. Off by default — a finished history is not a queue, and one real project yielded 3,638 of them.",
                cli_help="also import already-ticked items, as completed. Off by default: a finished history is not a queue.",
            ),
            Param(
                "max_tasks",
                type="integer",
                help="Refuse to propose more tasks than this (default 200).",
                cli_help="refuse to propose more tasks than this. 0 (the default) uses [importer] max_tasks from the config, which ships at 200. A bigger number is usually a whole history rather than a queue.",
                default=0,
            ),
        ),
    ),
    Command(
        path=(),
        tool="ddflow_import_verify",
        description="Was this project's history imported, is that still true, and did anyone FINISH it? Read-only. "
        "STATUS: what carries import provenance. STILL TRUE: whether the sources moved on (what a "
        "re-run would add) or an imported item names a missing file. FINISHED: imported tasks with "
        "no globs (the conflict detector cannot protect them) and phases claiming shipped work "
        "while a task under them is open. Call after any import. Exit 1 = findings; exit 2 = "
        "nothing ever imported. `ddflow_doctor` covers the rest.",
        call=lambda repo, a, agent: _api().import_verify(repo, agent=agent),
        payload="",
        params=(),
    ),
    Command(
        path=("doctor",),
        summary="integrity + health check",
        tool="ddflow_doctor",
        flag_exempt={
            "--upgrade": "the same as `ddflow upgrade`, which is `ddflow_upgrade`",
            "--accept-lost-events": "an explicit, operator-run acknowledgement: not an agent tool",
        },
        prose_reason="a health report written to be read, with remedies in prose",
        description="Integrity and health check: log corruption, dependency cycles, "
        "unknown dependencies, orphaned worktrees, stale index.",
        kind="doctor",
        prose=True,
        call=lambda repo, a, agent: _cap(
            repo,
            _api().doctor(
                repo,
                agent=agent,
                parser=sources()[0],
                tools=sources()[1],
                start_texts=start_texts,
                **doctor_history_kwargs(a),
            ),
            "doctor",
            a,
        ),
        # PROSE, as it has always been: a list of problems with advice attached is
        # what an operator and an agent both want, and `views/human.py` renders it once
        # for both.
        payload="text",
        params=(
            *capped(False),
            Param(
                "upgrade",
                type="boolean",
                help="the upgrade plan instead (the same as `ddflow upgrade`)",
                cli_only=True,
            ),
            Param(
                "accept_lost_events",
                type="boolean",
                help="record the present event counts of the shards that lost events (to a force-push, revert, reset or deletion) as known, clearing that PROBLEM; the log is not touched",
                cli_only=True,
            ),
            Param(
                "accept_history",
                type="boolean",
                help="Acknowledge history that cannot be mended in an append-only log (an event edited by a secret scrub, a Lamport clock regression): records the findings now open as accepted, with who and why (needs a reason). A person accepts directly; an agent passes approval=request, the person answers in chat, and the agent re-runs with the approval id. doctor then reports them as accepted notes; a changed or new finding is a PROBLEM again",
            ),
            Param(
                "fix_stale_globs",
                type="boolean",
                help="rewrite the stale package glob of every unfinished item to its package path (a module that became a package left `x.py` globs covering none of the package's files), and retarget each live lease; B-stale-globs-after-split-wave",
            ),
            Param(
                "history_reason",
                type="string",
                help="why the history is known and accepted (required to accept it)",
            ),
            Param(
                "history_note",
                type="string",
                help="the scrub's commit or a note, recorded with the acceptance",
            ),
            Param(
                "history_only",
                type="string",
                help="accept only these findings: comma-separated event ids or <shard>:<event number> (default: every open one)",
            ),
            Param(
                "approval",
                help="accept_history: an agent's route: 'request' files an operator approval the person answers in chat; the approval id then records the acceptance.",
                default="",
                cli_help="accept-history: an agent's route (`request` files an operator approval to answer in chat, an approval id records the acceptance); a person accepts directly",
            ),
        ),
    ),
)


BY_TOOL = by_tool(COMMANDS)
