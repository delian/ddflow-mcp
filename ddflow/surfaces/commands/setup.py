"""`companions`, `config`, `prompts`, `hooks`, `help`, `adopt` — the human surface for
`api.setup`.

`cmd_companions`' renderer is the substantial one, and it is presentation all the way
down: a mark per state, the right remedy per state, and a closing block addressed to the
AGENT because the agent is who reads it. ddflow installs nothing itself — running an
install command on somebody's machine is the operator's decision — but "here is a gap"
without "here is what to do about it" is a report nobody acts on.
"""

from __future__ import annotations

import os
import select
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ...api import setup as A
from ...api import surf_setup as SS
from ...config import RENAMED
from ..context import FAIL, NOTHING, OK, REFUSED, Ctx, _wrap
from ..render import emit_json

_MARKS = {"registered": "[x]", "installed": "[+]", "missing": "[ ]", "unknown": "[?]"}


def _companion_lines(statuses) -> list[str]:
    """One block per companion: what state it is in, and the remedy for that state."""
    lines: list[str] = []
    for st in statuses:
        mark = _MARKS[st.state]
        tag = "" if st.companion.default else "  (opt-in)"
        if not st.companion.is_mcp and st.installed is True:
            mark = "[x]"
        lines.append(f"  {mark} {st.companion.id:<10s} {st.companion.title}{tag}")
        lines.append(f"       gates: {', '.join(st.companion.gates) or '—'}")
        if st.state == "registered":
            # Named when it differs from the id: an operator looking for `codeguide` in
            # `.mcp.json` finds `coding-guides`, and the report must say that is the one.
            lines.append(
                "       registered for: "
                + ", ".join(
                    a
                    if st.registered_as.get(a, st.companion.id) == st.companion.id
                    else f"{a} (as `{st.registered_as[a]}`)"
                    for a in st.registered_in
                )
            )
        elif st.state == "installed" and not st.companion.is_mcp:
            lines.append(
                f"       installed ({st.detail}). A {st.companion.kind} tool — the agent "
                f"shells out to it, so there is nothing to register."
            )
            if st.companion.configure:
                lines.append(f"       -> configure: {st.companion.configure}")
            if st.companion.note:
                lines.append(f"          note: {st.companion.note}")
        elif st.state == "installed":
            lines.append(f"       installed ({st.detail}) but no agent is configured to launch it.")
            lines.append(f"       -> ddflow companions add --id {st.companion.id}")
        elif st.state == "unknown":
            lines.append(f"       not checked ({st.detail}) — re-run without --no-probe")
        else:
            lines.append(f"       not here: {st.detail}")
            lines.append(f"       -> ask the operator, then: {st.companion.install}")
            if st.companion.configure:
                lines.append(f"          then configure: {st.companion.configure}")
            if st.companion.note:
                lines.append(f"          note: {st.companion.note}")
            if st.companion.is_mcp:
                lines.append(f"          then: ddflow companions add --id {st.companion.id}")
            if st.companion.url:
                lines.append(f"          {st.companion.url}")
        if st.companion.why:
            lines.append(f"       {st.companion.why.strip().splitlines()[0]}")
        lines.append("")
    return lines


def _companions_verify(a, c: Ctx) -> int:
    out = A.companions_verify(c.repo, getattr(a, "id", "") or "", agent=c.requested_agent)
    if out.exit == FAIL and "verified" not in out.data:
        print(out.reason, file=sys.stderr)
        return FAIL
    if c.json:
        emit_json(out.body(("verified", "skipped")))
        return out.exit
    marks = {"speaks_mcp": "[x]", "not_mcp": "[!]", "unknown": "[?]"}
    lines = ["MCP companions, launched and asked `initialize`", ""]
    for r in out.data["verified"]:
        lines.append(f"  {marks[r['state']]} {r['id']:<12s} {r['detail']}  ({r['elapsed_s']}s)")
        lines.append(f"       {r['command']}")
    for r in out.data["skipped"]:
        lines.append(f"  [ ] {r['id']:<12s} not launched: {r['reason']}")
    if out.exit != OK:
        lines += ["", out.reason]
    print("\n".join(lines))
    return out.exit


def _companions_list(a, c: Ctx) -> int:
    if getattr(a, "verify", False):
        return _companions_verify(a, c)
    out = A.companions(
        c.repo, no_probe=bool(getattr(a, "no_probe", False)), agent=c.requested_agent
    )
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    if c.json:
        emit_json(out.body(("companions", "gate_coverage", "uncovered_gates")))
        return out.exit
    statuses = out.data["_render"]["statuses"]
    lines = ["Companion tools", "", *_companion_lines(statuses)]
    if out.data["uncovered_gates"]:
        lines += [
            "Gates in this project's task pipeline with no companion behind them:",
            f"  {', '.join(out.data['uncovered_gates'])}",
            "  Not a failure — several of these are judgement an agent does directly.",
            "  It is the list to check when a gate has been passing suspiciously easily.",
            "",
        ]
    if out.exit == NOTHING:
        # Addressed to the AGENT, because the agent is who reads this.
        lines += [
            "WHAT TO DO ABOUT THIS (agent):",
            "  Tell the operator which of these are missing, what each one buys, and",
            "  what installing it would run. If they agree, run the install command",
            "  yourself and then `ddflow companions add --id <id>`. If they decline,",
            "  record the gates it serves as `unavailable` when you reach them — never",
            "  as passed on your own word.",
            "",
        ]
    print("\n".join(lines))
    return out.exit


def _companions_add(a, c: Ctx) -> int:
    out = A.companions_add(
        c.repo,
        A.Registration(
            ids=a.id or "",
            agents=a.agents or "",
            force=bool(a.force),
            dry_run=bool(getattr(a, "dry_run", False)),
        ),
        agent=c.requested_agent,
    )
    if out.exit in (FAIL, NOTHING) and not out.data.get("actions"):
        print(out.reason, file=sys.stderr)
        return out.exit
    if out.exit not in (OK, FAIL):
        print(out.reason, file=sys.stderr)
        return out.exit
    head = (
        "Nothing was written. Show the operator this, and register it only if they agree:\n"
        if out.data["dry_run"]
        else ""
    )
    c.out(
        head + "\n".join(f"  {x}" for x in out.data["actions"]),
        out.body(("actions", "applied", "written", "refused")),
    )
    return out.exit


def cmd_companions(a, c: Ctx) -> int:
    """Which companion MCP servers serve this project's gates, and what is missing.

    Exit 0 when every default companion is registered; exit 2 on a gap — "no data"
    reported as itself, never collapsed into "no problem". Never exits 1 for a gap: a
    missing optional server is something to close, not a failure of this command.
    """
    if a.companions_cmd == "add":
        return _companions_add(a, c)
    return _companions_list(a, c)


def _config_key_value(a) -> tuple[str, str, bool]:
    """(key, value, value_supplied): `--set KEY VALUE`, or `KEY VALUE` with no flag."""
    words = list(getattr(a, "value", None) or [])
    if a.set:
        return a.set, " ".join(words), bool(words)
    if len(words) >= 2:  # noqa: PLR2004 -- KEY VALUE...
        return words[0], " ".join(words[1:]), True
    return "", "", False


def _self_request(a) -> tuple[Any, str]:
    """`(the self-upgrade request, "")` for `--self`, `(None, "")` without it, `(None, why)`
    for `--to`, `--dry-run`, `--rollback` or `--yes` given without `--self`."""
    if not getattr(a, "self", False):
        stray = [
            f
            for f, on in (
                ("--to", getattr(a, "to", "")),
                ("--dry-run", getattr(a, "dry_run", False)),
                ("--rollback", getattr(a, "rollback", False)),
                ("--yes", getattr(a, "yes", False)),
                ("--approval", getattr(a, "approval", "")),
            )
            if on
        ]
        return None, (f"{', '.join(stray)} only go with --self" if stray else "")
    req = A.SelfUpgrade(
        target=a.to,
        dry_run=a.dry_run,
        rollback=a.rollback,
        confirm=["self"] if a.yes else [],
        reason=getattr(a, "reason", "") or "",
        surface="cli",
        approval=getattr(a, "approval", "") or "",
    )
    return req, ""


def _upgrade_payload(a, out, selfup: bool) -> tuple[str, ...]:
    """The fields `ddflow upgrade --json` prints: by the mode asked, else by what came back."""
    if selfup:
        return A.UPGRADE_SELF_PAYLOAD
    for flag, fields in (
        ("status", A.UPGRADE_STATUS_PAYLOAD),
        ("history", A.UPGRADE_HISTORY_PAYLOAD),
        ("check", A.UPGRADE_CHECK_PAYLOAD),
    ):
        if getattr(a, flag, False):
            return fields
    if "restored" in out.data:
        return A.UPGRADE_RESTORE_PAYLOAD
    if "applied" in out.data or getattr(a, "resume", False):
        return A.UPGRADE_APPLY_PAYLOAD
    return A.UPGRADE_PAYLOAD


def cmd_upgrade(a, c: Ctx) -> int:
    """What upgrading would change (the plan; nothing is written), or -- with `--apply` --
    doing it. The plan exits 0 up to date, 1 while it has anything in it; an apply exits 0
    done, 1 a step failed, 2 a step could not run, 3 an item needs `--confirm`."""
    apply = getattr(a, "apply", None)
    selfup, bad = _self_request(a)
    if bad:
        print(bad, file=sys.stderr)
        return REFUSED
    if selfup is not None:
        selfup.agent = c.requested_agent
    out = A.upgrade(
        c.repo,
        plan=True if getattr(a, "plan", False) else None,
        apply=apply or "",
        confirm=getattr(a, "confirm", None) or (),
        reason=getattr(a, "reason", "") or "",
        backup=getattr(a, "backup", "") or "",
        snapshot=bool(getattr(a, "snapshot", False)),
        restore=getattr(a, "restore", None) or "",
        check=bool(getattr(a, "check", False)),
        selfup=selfup,
        status=bool(getattr(a, "status", False)),
        history=bool(getattr(a, "history", False)),
        resume=bool(getattr(a, "resume", False)),
        on_progress=lambda line: print(line, file=sys.stderr, flush=True),
        agent=c.requested_agent,
    )
    if c.json:
        payload = _upgrade_payload(a, out, selfup is not None)
        emit_json(out.body(payload))
    elif out.data.get("text"):
        print(out.data["text"])
    # The reason says what the exit code means; the text already says what was found.
    if out.reason and (out.exit == REFUSED or (not c.json and not out.data.get("text"))):
        print(out.reason, file=sys.stderr)  # a refusal says why even beside a JSON body
    return out.exit


def _names_defaults(a) -> bool:
    """Is this `config defaults`, or a `--write` that only that form takes?"""
    word = not a.set and list(getattr(a, "value", None) or []) == ["defaults"]
    return word or bool(getattr(a, "write", False))


def _config_defaults(a, c: Ctx) -> int:
    """`ddflow config defaults [--write]`: the packaged file, or the file regenerated."""
    write = bool(getattr(a, "write", False))
    if a.set:  # only `--set K V --write` reaches here: `--set K defaults` is a plain write
        print("`config defaults` takes no --set: ddflow config defaults [--write]", file=sys.stderr)
        return FAIL
    if list(getattr(a, "value", None) or []) != ["defaults"]:
        print("--write goes with `defaults`: ddflow config defaults --write", file=sys.stderr)
        return FAIL
    flags = (
        ("--append-toml", a.append_toml),
        ("--filter", a.filter),
        ("--explain", a.explain),
        ("--local", getattr(a, "local", False)),
    )
    if stray := [name for name, given in flags if given]:
        print(f"`config defaults` takes only --write, not {', '.join(stray)}", file=sys.stderr)
        return FAIL
    out = A.configure(c.repo, A.ConfigEdit(defaults=True, write=write), agent=c.requested_agent)
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    c.out(out.data["text"].rstrip("\n"), out.body(("path", "text", "changed")))
    return OK


def _config_read_key(a, c: Ctx) -> int:
    """`ddflow config KEY`: the key's effective value and the layer that set it (B667022a1bb),
    read through the same `config --filter KEY --origin` rows; an unknown key is refused with
    the read route, never answered with nothing."""
    words = list(getattr(a, "value", None) or [])
    asked = words[0] if len(words) == 1 else ""
    # A renamed knob's old spelling reads the current key, as a write of it does.
    want = RENAMED.get(asked, (asked, "", ""))[0] if asked else ""
    if want and not (a.append_toml or a.filter or a.explain):
        edit = A.ConfigEdit(filter=want, origin=True)
        out = A.configure(c.repo, edit, agent=c.requested_agent)
        rows = (
            [r for r in out.data.get("rows", []) if r.get("key") == want] if out.exit == OK else []
        )
        if rows:
            row = rows[0]
            # A file:line names where the value came from only when a file layer won: under
            # an env or default value, the stamped file line is a value that lost.
            won_in_file = str(row.get("source", "")).split(" ")[0] in ("file", "local")
            origin = f"   (from {row['origin']})" if won_in_file and row.get("origin") else ""
            c.out(
                f"{row['key']} = {row['value']!r}   [{row['source']}]{origin}",
                {"key": row["key"], "value": row["value"], "layer": row["source"],
                 "origin": row.get("origin", "") if won_in_file else ""},
            )  # fmt: skip
            return OK
        print(
            f"no config key {asked!r}: `ddflow config --filter {asked}` lists the keys that match, "
            "and `ddflow config KEY VALUE [--local]` sets one",
            file=sys.stderr,
        )
        return FAIL
    print("a value alone sets nothing: ddflow config KEY VALUE [--local]", file=sys.stderr)
    return FAIL


def cmd_config(a, c: Ctx) -> int:
    if _names_defaults(a):
        return _config_defaults(a, c)
    key, value, value_set = _config_key_value(a)
    if getattr(a, "value", None) and not key:
        return _config_read_key(a, c)
    edit = A.ConfigEdit(
        set=key,
        value=value,
        value_set=value_set,
        append_toml=a.append_toml or "",
        filter=a.filter or "",
        explain=bool(a.explain),
        origin=bool(getattr(a, "origin", False)),
        local=bool(getattr(a, "local", False)),
    )
    if (refused := A.refuse_local_from_worktree(c.repo, edit, c._start)) is not None:
        print(refused.reason, file=sys.stderr)
        return refused.exit
    out = A.configure(
        c.repo,
        edit,
        agent=c.requested_agent,
        approval=getattr(a, "approval", "") or "",
        where=c._start,
    )
    if out.exit != OK:  # failed (1), nothing (2) or refused (3): never collapsed into 0
        print(out.reason, file=sys.stderr)
        return out.exit
    # What `[lease] append_only_globs` just made ddflow write (D-shared-globs): a tracked
    # file changed, and the operator commits it with the config.
    added = "".join(
        f"\n  added to .gitattributes: {ln}" for ln in out.data.get("gitattributes_added", [])
    )
    if key:
        # The file written is always named: a write that landed in another checkout than the
        # caller meant read as a success (B542ea15064).
        where = f"   (in {out.data['path']}{', not committed' if out.data.get('local') else ''})"
        note = out.data.get("tree_note", "") + out.data.get("shadow_note", "")
        c.out(
            f"{out.data['key']} = {out.data['literal']}{where}{note}{added}",
            out.body(
                (
                    "key",
                    "value",
                    "path",
                    "local",
                    "gitattributes_added",
                    "effective",
                    "effective_source",
                    "shadowed",
                    "approval",
                )
            ),
        )
        return OK
    if a.append_toml:
        note = out.data.get("tree_note", "")
        c.out(
            f"appended to {out.data['path']}{note}{added}",
            out.body(("path", "gitattributes_added")),
        )
        return OK
    if c.json:
        emit_json(out.body("rows"))
        return OK
    for row in out.data["rows"]:
        origin = f"   (from {row['origin']})" if row.get("origin") else ""
        print(f"{row['key']} = {row['value']!r}   [{row['source']}]{origin}")
        if a.explain and row["doc"]:
            for line in _wrap(row["doc"], 76):
                print(f"    {line}")
    return OK


def cmd_prompts(a, c: Ctx) -> int:
    out = A.prompts(
        c.repo,
        action=a.prompts_cmd or "list",
        name=getattr(a, "name", "") or "",
        force=bool(getattr(a, "force", False)),
        agent=c.requested_agent,
        arg=getattr(a, "arg", None),
    )
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    action = out.data["action"]
    problems = out.data.get("problems") or []
    if action in ("show", "get"):
        for p in problems:
            print(f"note: {p}", file=sys.stderr)
        print(out.data["text"])
        return OK
    if action == "eject":
        for path in out.data["skipped"]:
            print(f"  skipped {path} (exists; --force to overwrite)")
        c.out(
            "\n".join(f"  wrote {w}" for w in out.data["written"])
            + "\n\nThese now take precedence over the shipped defaults. Edit them "
            "freely; they are plain text and are not parsed as code.",
            {"written": out.data["written"]},
        )
        return OK
    rows = out.data["rows"]
    if c.json:
        # The rows stay the document (its shape is what callers parse); what was not
        # loaded goes beside it, where a human or a log still sees it.
        for p in problems:
            print(f"not loaded: {p}", file=sys.stderr)
        emit_json(rows)
        return OK
    # Grouped, because the two kinds are used for entirely different things: a template is
    # machinery (the review prompt, the gate instruction, the MCP handshake) and a command
    # is a workflow an operator invokes. A flat list of eleven names invites
    # `prompts show mcp_instructions` expecting a workflow.
    for title, kind in (("Templates", "template"), ("Workflow commands", "command")):
        members = [t for t in rows if t["kind"] == kind]
        if not members:
            continue
        print(f"{title}:")
        for t in members:
            where = t["path"] or "inline [[macro]] in the .ddflow config"
            print(f"  {t['name']:<24} [{t['source']:<7}] {where}")
        print()
    if problems:
        print("Not loaded:")
        for p in problems:
            print(f"  {p}")
        print()
    print(
        "Edit any of them with `ddflow prompts eject <name>`, which copies the "
        "shipped default into .ddflow/prompts/ where it takes precedence.\n"
        "Read one with `ddflow prompts show <name>`; run a workflow command or macro, "
        "rendered as MCP prompts/get gives it, with `ddflow prompts get <name> "
        "[--arg KEY=VALUE]`."
    )
    return OK


def _hook_stdin(timeout_s: float = 2.0) -> str:
    """The harness's hook JSON, without ever blocking the operator's turn: a terminal or
    a pipe that stays silent is abandoned after `timeout_s`."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        fd = sys.stdin.fileno()
    except Exception:
        return ""
    try:
        chunks: list[bytes] = []
        deadline = time.monotonic() + timeout_s
        while (left := deadline - time.monotonic()) > 0:
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                break
            data = os.read(fd, 65536)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", "replace")
    except Exception:
        # select() takes only sockets on Windows: read chunks in a thread we can abandon,
        # keeping what arrived even if the pipe is never closed.

        got: list[bytes] = []

        def _read() -> None:
            try:
                while chunk := os.read(fd, 65536):
                    got.append(chunk)
            except Exception:
                pass

        t = threading.Thread(target=_read, daemon=True)
        t.start()
        t.join(timeout_s)
        return b"".join(got).decode("utf-8", "replace")


def _run_alias(a) -> tuple[str, str] | None:
    """`(event, harness)` for the old per-event subcommands, which are aliases of
    `hooks run`; None for any other `hooks` subcommand."""
    if a.hooks_cmd == "run":
        return a.hook_event, a.harness
    if a.hooks_cmd == "session-start":
        return "session_start", "claude"
    if a.hooks_cmd == "pre-compact":
        return "pre_compact", "claude"
    if a.hooks_cmd == "prompt":
        return "prompt", "gemini" if getattr(a, "gemini", False) else "claude"
    return None


def cmd_hooks(a, c: Ctx) -> int:
    alias = _run_alias(a)
    if alias is not None:
        # One entry point for every agent. The reply goes to stdout shaped for the agent
        # (Claude Code adds ANY stdout to the model's context; Gemini CLI insists on JSON),
        # a diagnostic goes to stderr, which no agent treats as a decision, and the exit is
        # 0: a hook that fails can block the very turn it observes. The one exception is a
        # refusal under an exit-code dialect (`[hooks] deny = "exit2"`), which exits 2.
        event, harness = alias
        out = A.hooks(
            c.repo,
            action="run",
            agent=c.requested_agent,
            event=event,
            harness=harness,
            stdin=_hook_stdin(),
            dry_run=bool(getattr(a, "dry_run", False)),
        )
        if c.json:
            # The MCP twin's declared payload for `run` (`_HARNESS_PAYLOAD["run"]`), so the
            # two surfaces stay parity-shaped; non-json prints stdout, shaped for the agent.
            # `.get` everywhere: every `_run_hook` path carries result/dry_run, and the
            # defensive reads keep the exit-0 contract even if one ever does not.
            c.out(
                "",
                {
                    "stdout": out.data["stdout"],
                    "note": out.data["note"],
                    "result": out.data.get("result"),
                    "dry_run": bool(out.data.get("dry_run")),
                },
            )
        elif out.data["stdout"]:
            print(out.data["stdout"])
        if out.data["note"] and not c.json:
            print(out.data["note"], file=sys.stderr)
        return A.refusal_exit(harness, out.data)
    harness = getattr(a, "harness", "") or ""
    out = A.hooks(
        c.repo,
        action=a.hooks_cmd or "status",
        force=bool(getattr(a, "force", False)),
        harness=harness if harness not in ("claude", "gemini") else "",
        claude=bool(getattr(a, "claude", False)) or harness == "claude",
        msg_file=getattr(a, "msg_file", "") or "",
        agent=c.requested_agent,
        gemini=bool(getattr(a, "gemini", False)) or harness == "gemini",
        where=c._start,
    )
    if a.hooks_cmd in ("check-commit", "check-msg"):
        # The MESSAGE is the product here, and it goes to stderr because a commit hook's
        # output is diagnostics, not data.
        if out.data["message"]:
            print(out.data["message"], file=sys.stderr)
        return out.exit
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    c.out(
        out.data["message"],
        out.body(("installed", "policy", "session_hook", "trailer_hook")),
    )
    return out.exit


def help_topics() -> list[str]:
    """The topic names, read from the one place that defines them.

    A function, not a module constant, so the parser reads it when it is built.
    """

    return SS.help_topics()


def cmd_help(a, c: Ctx) -> int:
    """`ddflow help [topic]` — what this is, what it can do, what the workflow is.

    Not argparse's `--help`, which lists 43 subcommands alphabetically and explains
    neither what any of them is for nor which to reach for first.
    """
    # The tool registry is handed IN: `services/` sits below `surfaces/`. Function-local
    # because the parser is rebuilt on every invocation and must not drag it along.
    from ..mcp import TOOLS

    out = A.help_topic(c.repo, topic=a.topic or "", tools=TOOLS, agent=c.requested_agent)
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    c.out(out.data["text"], out.body(("topic", "text", "topics")))
    return OK


def cmd_adopt(a, c: Ctx) -> int:
    out = A.setup(
        c.repo,
        A.Adoption(
            agents=a.agents or "",
            docs=a.docs,
            launch=a.launch or "",
            image=a.image or "",
            refresh_docs=bool(getattr(a, "refresh_docs", False)),
            plan=bool(getattr(a, "plan", False)),
        ),
        agent=c.requested_agent,
        called_from=c.called_from,
    )
    if out.exit == FAIL and not out.data.get("actions"):
        print(out.reason, file=sys.stderr)
        return FAIL
    # A REFUSAL with actions is a partial adoption: everything else WAS written, so init
    # and the report still happen -- and then the exit code says it is not done.
    # `setup` already wrote the init files -- the same call `ddflow_setup` makes -- so
    # only the report is left. `_report_init` lives HERE, not in `cli`, because reaching
    # back up into the surface this module was extracted out of would recreate the
    # module-level cycle `test_no_mutually_importing_pair_has_a_module_level_edge` forbids.
    init = _report_init(c, Path(out.data.get("tree") or c.repo), quiet=c.json)
    c.out(
        out.data["text"],
        {
            **out.body(("actions", "agents", "companions_ready", "companions_absent")),
            **(init or {}),
        },
    )
    if (
        out.exit != OK
    ):  # a failure (1) or a refusal (3): the rest was written, the exit says not done
        print(out.reason, file=sys.stderr)
        return out.exit
    return OK


# -- parser ----------------------------------------------------------------------------


def cmd_init(a, c: Ctx) -> int:
    """`ddflow init`. The writes are `api.setup.init_project`'s; this only reports them."""
    out = A.init_project(c.repo, agent=c.requested_agent, called_from=c.called_from)
    return _report_init(c, Path(out.data["tree"]))


def _report_init(c: Ctx, tree: Path | None = None, *, quiet: bool = False) -> int | dict:
    """What `init` and `adopt` print after the init files exist: where, and what to commit.

    Presentation only. The files themselves are written below the surfaces
    (`services.adopt.init_files`), because a write that lives here is a write the MCP
    `ddflow_setup` never makes -- which is how bug B185ec008b4 happened.
    """
    # `tree` is where `adopt` wrote: the caller's own checkout (bug Bfeb62112d9).
    tree = tree or c.repo
    d = tree / ".ddflow"
    cfgp = d / "config.toml"
    c.store.rebuild(c.log)
    # Setup touches TRACKED files (.gitignore, .gitattributes, AGENTS.md). Leaving them
    # uncommitted makes the primary checkout dirty, and `ddflow merge` then refuses --
    # correctly, but with a message about "modified tracked files" that gives no hint
    # the cause was ddflow's own setup two commands ago. Say so here instead.
    touched = [
        rel
        for rel in (
            ".gitignore",
            ".gitattributes",
            ".ddflow",
            "AGENTS.md",
            "CLAUDE.md",
            "docs/ddflow",
        )
        # An unreadable status counts as touched: the hint is only advice to commit.
        if (tree / rel).exists() and SS.tree_is_dirty(tree, rel)
    ]
    commit_hint = ""
    if touched:
        commit_hint = (
            "\n\n  Setup changed these files — commit them before your first merge, or "
            "this\n  checkout stays dirty and `ddflow merge` will refuse:\n"
            f"    git add {' '.join(touched)} && git commit -m 'ddflow: adopt'"
        )
    # The rules surface, REPORTED not written. `init` creates `.ddflow/`; writing prose into
    # someone's AGENTS.md is `adopt`'s job and needs to be asked for, because the file is
    # theirs and usually has their own content in it. Reporting it here is what stops a
    # repo sitting "initialised" with an agent that has no project rules — which nothing
    # noticed before, since adoption is judged by the config file alone.
    drift = SS.rules_needing_attention(tree)
    rules_hint = ""
    if drift:
        rules_hint = (
            "\n\n  "
            + "\n  ".join(r.render() for r in drift)
            + (
                "\n  `ddflow adopt` writes it — only the block between the DDFLOW markers, "
                "leaving your own prose alone."
            )
        )
    text = (
        f"Initialised ddflow in {d}\n"
        f"  config: {cfgp}\n"
        f"  Next: `ddflow phase add P1 --title 'First phase'`" + commit_hint + rules_hint
    )
    body = {"root": str(d), "config": str(cfgp), "rules_drift": [r.state for r in drift]}
    if quiet:  # `adopt --json`: the caller folds this into its one document
        return {**body, "report": text}
    c.out(text, body)
    return OK
