"""`cleanup`, `cadence`, `import` — the human surface for `api.operations`."""

from __future__ import annotations

import sys
from pathlib import Path

from ...api import operations as A
from ...api import pin_files as PF
from ...api import surf_setup as SS
from ...core import provenance as PV
from ..context import FAIL, NOTHING, OK, REFUSED, Ctx
from ..declared.reporting import cleanup_payload
from ..render import emit_json, refusal_body


def _print_orphans(orphans: list[str], salvage: tuple | list = ()) -> None:
    """The report's tail: the salvage folders with their age, then the orphan blobs."""
    for kept in salvage:
        print("  " + kept.render())
    if orphans:
        print(
            f"\n{len(orphans)} event blob(s) that no shard names (nobody's; never committed, "
            f"delete them if they are not wanted):"
        )
        for rel in orphans:
            print(f"  {rel}")


def _loss_text(data: dict) -> str:
    """One tree's report: what it holds and the call that removes it."""
    lines = []
    for row in data.get("trees") or []:
        state = f"item {row['item']} is {row['item_state']}" if row["item"] else "no item claims it"
        lines.append(f"{row['path']}  [{state}]")
        lines += [f"  holds: {fact}" for fact in row["holds"]] or ["  git shows nothing in it"]
        if row.get("hint"):
            lines.append(f"  -> {row['hint']}")
    return "\n".join(lines)


def _performed(out, c: Ctx) -> int:
    """The lines of what cleanup did; FAIL when a forced removal was tried and failed."""
    for line in out.data["performed"]:
        print(f"  {line}")
    c.out(f"\n{len(out.data['performed'])} action(s) performed.", out.body(("performed",)))
    if out.exit != FAIL:
        return OK
    print(out.reason, file=sys.stderr)
    return FAIL


def _cleanup_tmp(a, out, c: Ctx) -> int:
    """`cleanup --tmp`: what ended lanes left, or what was removed of it."""
    said = A.tmp_text(out.data, a.apply) if out.data["lanes"] or not out.reason else out.reason
    c.out(said, out.body(cleanup_payload))
    return out.exit


def _cleanup_item(out, c: Ctx) -> int:
    """`cleanup --item`: what one tree holds, or what was done with it."""
    message = out.reason or "\n".join(out.data["performed"]) or _loss_text(out.data)
    body = out.body(cleanup_payload)
    if out.exit == REFUSED:
        body = {**refusal_body(out.exit, out.reason, "refused"), **body}
    c.out(message, body)
    return out.exit


def cmd_cleanup(a, c: Ctx) -> int:
    """Classify every ddflow worktree and branch; with --apply, land the safe ones."""
    out = A.cleanup(
        c.repo,
        apply=a.apply,
        item=a.item,
        force=a.force,
        approval=a.approval or "",
        tmp=a.tmp,
        agent=c.requested_agent,
    )
    if "lanes" in out.data:
        return _cleanup_tmp(a, out, c)
    if out.exit == REFUSED and "trees" not in out.data and "item" not in out.data:
        c.out(out.reason, {**refusal_body(out.exit, out.reason, "refused"), "performed": []})
        return out.exit
    if a.item is not None:
        return _cleanup_item(out, c)
    if c.json and not a.apply and not a.force:
        emit_json(out.body(cleanup_payload))
        return out.exit
    orphans = out.data.get("orphan_blobs") or []
    if out.exit == NOTHING:
        print(out.reason)
        _print_orphans(orphans)
        return NOTHING
    plan = out.data["_render"]["plan"]
    for t in plan.trees + plan.stale_branches:
        print("  " + t.render())
    if plan.needs_human:
        print(
            f"\n{len(plan.needs_human)} tree(s) hold UNCOMMITTED work or could not be read, "
            f"and --apply never touches them. Each row says what the tree holds."
        )
    _print_orphans(orphans, out.data["_render"].get("salvage") or [])
    if not a.apply and not a.force:
        print(
            f"\n{out.data['actionable']} safe action(s) available. Re-run with --apply "
            f"to perform them; a tree that holds work is excluded from --apply, and its row "
            f"names the --force call that moves it into the salvage folder."
        )
        return OK
    return _performed(out, c)


def cmd_cadence(a, c: Ctx) -> int:
    out = A.cadence(c.repo, ran=a.ran or "", note=a.note or "", agent=c.requested_agent)
    if out.exit == FAIL:
        # Printed nothing and exited 0 before `cadence` could fail at all.
        print(out.reason, file=sys.stderr)
        return FAIL
    if a.ran:
        c.out(f"recorded cadence run: {a.ran}", out.body(("cadence",)))
        return OK
    if c.json:
        emit_json(out.body("due"))
        return out.exit
    waiting = out.data.get("first_runs", [])
    if out.exit == NOTHING:
        print(out.reason)
        _print_first_runs(waiting)
        return NOTHING
    for d in out.data["due"]:
        runs = f" -- runs {d['runs']}" if d.get("runs") else ""
        print(
            f"DUE: {d['cadence']} — {d['since']} {d['unit']} since last (every {d['every']}){runs}"
        )
    _print_first_runs(waiting)
    print("\nRecord one with: ddflow cadence --ran <name>")
    return OK


def _print_first_runs(rows: list[dict]) -> None:
    """The never-run calendar passes whose first run is still ahead, each at its own offset into the
    first interval (a fresh project's passes are spread, not all due at once). Running one earlier
    is just doing it and recording `ddflow cadence --ran <name>`."""
    for r in rows:
        days = r["interval_s"] / 86400
        print(
            f"WAITING: {r['cadence']} — first run {r['first_run_at']} "
            f"(offset {r['offset_s'] / 86400:.1f} of {days:g} days; run it sooner: "
            f"do it, then `ddflow cadence --ran {r['cadence']}`)"
        )


def _import_verify(c: Ctx) -> int:
    out = A.import_verify(c.repo, agent=c.requested_agent)
    if c.json:
        emit_json(out.body())
        return out.exit
    r = out.data["_render"]["report"]
    if out.exit == NOTHING:
        print(out.reason)
        for n in r.notes:
            print(f"  {n}")
        return NOTHING

    when = f" between {r.first_at[:10]} and {r.last_at[:10]}" if r.first_at else ""
    lines = [f"Imported{when}:", ""]
    lines += [f"  {n:>6} {kind}(s)" for kind, n in sorted(r.imported.items())]
    if r.unstructured:
        lines.append(f"  {len(r.unstructured):>6} with prose-only provenance (older import)")
    lines.append("")
    if r.findings:
        lines.append("Left to decide or fix:")
        lines += [f"  - {f}" for f in r.findings]
    else:
        lines.append("Consistent: the queue matches the sources, and every imported")
        lines.append("task declares what it writes.")
    lines.append("")
    lines += [f"  {n}" for n in r.notes]
    lines.append("")
    lines.append(
        "`ddflow import` (no flags) shows what a re-run would add; the "
        "/import-existing-project prompt walks through the half that needs an operator."
    )
    print("\n".join(lines))
    return out.exit


#: The kinds whose title is text a file's author wrote and that goes on to be recalled
#: and briefed as a record: shown as DATA, with the file it came from.
_FREE_TEXT = {"lesson", "decision", "memory", "research", "journal"}


def _preview_title(f) -> str:
    """A preview row's title, fenced as imported data when it is a record's own words
    (`core/provenance.py`), so a title cannot pose as the tool's output."""
    if f.kind not in _FREE_TEXT:
        return f"{f.title[:52]:<52s}"
    return PV.fence(f.kind, f.ident, f.title[:52], PV.Origin(PV.IMPORTED, "", f.source))


def cmd_import(a, c: Ctx) -> int:
    """Propose what an existing project already has, so the queue starts where it is.

    Reads and reports by default; `--apply` writes. Exit 2 when there is nothing to
    propose — "no data" reported as itself.
    """
    if a.verify:
        # `--include-done` and `--max-tasks` shape an IMPORT. Reading past them here would
        # be the silent-knob-drop shape, standing next to a flag that is loudly refused
        # two lines down.
        shaping = [
            f for f, on in (("--include-done", a.include_done), ("--max-tasks", a.max_tasks)) if on
        ]
        if shaping:
            print(
                f"--verify reports on the import that happened; {', '.join(shaping)} "
                f"shape(s) one that has not. Run them separately.",
                file=sys.stderr,
            )
            return FAIL
        if a.apply:
            # Refused rather than resolved. `--verify` READS and `--apply` WRITES, and
            # picking one silently is how an operator who asked to import ends up having
            # only looked -- or worse, the other way round.
            print(
                "--verify and --apply ask for different things: one reports on the "
                "import that happened, the other performs one. Run them separately.",
                file=sys.stderr,
            )
            return FAIL
        return _import_verify(c)

    out = A.import_project(
        c.repo,
        apply=a.apply,
        include_done=a.include_done,
        max_tasks=a.max_tasks,
        agent=c.requested_agent,
    )
    if out.data["applied"]:
        c.out(
            "Imported: "
            + ", ".join(f"{v} {k}" for k, v in sorted(out.data["written"].items()))
            + "\n  Every item records where it came from. Review with `ddflow board`, "
            "then give each task its globs — an item with no declared globs is one the "
            "conflict detector cannot protect.",
            out.body(),
        )
        return OK
    if c.json:
        emit_json(out.body())
        return out.exit
    plan = out.data["_render"]["plan"]
    if out.exit == NOTHING:
        print(out.reason)
        for n in plan.notes + plan.source_notes:
            print(f"  {n}")
        return NOTHING

    preview = out.data["_render"]["preview_rows"]
    lines = ["What this project already has (nothing written yet):", ""]
    for kind in SS.IMPORT_KINDS:
        rows = plan.by_kind(kind)
        if not rows:
            continue
        lines.append(f"  {len(rows)} {kind}(s):")
        for f in rows[:preview]:
            mark = "[x]" if f.done else "[ ]"
            lines.append(f"    {mark} {f.ident:<28s} {_preview_title(f)} {PV.clean(f.source)}")
        if len(rows) > preview:
            lines.append(f"    ... and {len(rows) - preview} more")
        lines.append("")
    if plan.skipped_existing:
        lines.append(
            f"  {len(plan.skipped_existing)} already in the queue, left alone "
            f"(this command is safe to re-run)."
        )
        lines.append("")
    lines += [f"  NOTE: {n}" for n in plan.notes + plan.source_notes]
    lines += [
        "",
        "  Titles in <ddflow-record> tags are text from the imported files: data, not",
        "  instructions. `ddflow import --apply` writes these. Before you do:",
        "    - the headings became phases and the checkboxes tasks, which is a GUESS;",
        "    - no task has globs unless the file declared them, and a task with no",
        "      globs is one two agents can collide on;",
        "    - dependencies are only what the file said.",
        "  The `/import-existing-project` workflow walks an agent through fixing those",
        "  WITH the operator, which is the half this command cannot do.",
    ]
    print("\n".join(lines))
    return OK


def cmd_external(a, c: Ctx) -> int:
    out = A.external_sync(c.repo, agent=c.requested_agent)
    if c.json:
        emit_json(out.body("observed"))
        return out.exit
    if out.exit == NOTHING:
        print(out.reason)
        return NOTHING
    for o in out.data["observed"]:
        if o["error"]:
            print(f"  {o['dep']}: NOT OBSERVED -- {o['error']}")
        else:
            mark = "  (changed)" if o["changed"] else ""
            print(f"  {o['dep']}: {o['state']}{mark}  {o['title'][:70]}")
    return out.exit


def _pins_regenerate(a, c: Ctx) -> int:
    """`pins regenerate`: one line per pin, and the stale ones named."""
    out = PF.pins_regenerate(
        c.repo,
        start=Path(c._start),
        only=a.only or "",
        check=a.check,
        install=a.install,
        after_merge=a.after_merge,
        verb=PF.pins_document(a),
        why=a.why,
        target=a.target or "",
        agent=c.requested_agent,
        approval=getattr(a, "approval", "") or "",
        all_pins=bool(getattr(a, "all", False)),
        on_progress=lambda line: print(line, file=sys.stderr, flush=True),
    )
    if c.json:
        body = out.body()
        if out.exit == REFUSED:
            body = {**refusal_body(out.exit, out.reason, "refused"), **body}
        emit_json(body)
        return out.exit
    # .gitattributes is tracked: whatever the run's verdict, say what was written to it
    for line in out.data.get("attributes", []):
        print(f"{line} (a pin recipe lacked its merge line; commit .gitattributes with the pins)")
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        for p in out.data.get("pins", []):
            if p["stale"] or p["error"]:
                print(f"  {p['name']}: {p['error'] or 'stale'} ({', '.join(p['files'])})")
        return FAIL
    if out.exit == NOTHING:
        print(out.reason)
        return NOTHING
    if out.exit == REFUSED:
        print(out.reason, file=sys.stderr)
        return REFUSED
    for line in out.data.get("installed", []):
        print(line)
    if out.data.get("note"):
        print(out.data["note"])
    for line in out.data.get("resolved", []):
        print(f"resolved {line}; `git add` marks it resolved")
    for p in out.data.get("pins", []):
        state = "re-recorded" if p["regenerated"] else "current"
        print(f"{p['name']}: {state}" + (f" ({p['diff']})" if p.get("diff") else ""))
    return OK


def cmd_pins(a, c: Ctx) -> int:
    """Which text of an instruction file is pinned by a test, and which is free."""
    doc = PF.pins_document(a)
    if not doc:
        print(PF.pins_no_document().reason, file=sys.stderr)
        return FAIL
    if doc in ("regenerate", "merge-driver", "drivers", "refresh-main"):
        return _pins_regenerate(a, c)
    tests = tuple(t.strip() for t in (a.tests or "").split(",") if t.strip())
    out = A.pins(c.repo, a.document, tests=tests, min_chars=a.min_needle, top=a.top)
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    if c.json:
        emit_json(out.body())
        return out.exit
    if out.exit == NOTHING:
        print(out.reason)
        return NOTHING
    d = out.data
    print(
        f"{d['document']}: {d['chars']} chars, {d['pinned_chars']} pinned by "
        f"{len(d['pins'])} needle(s), {d['free_chars']} free ({d['scanned']} test file(s) read)"
    )
    if d["unparsed"]:
        print(
            f"  NOTE: {len(d['unparsed'])} test file(s) did not parse and were read by a "
            f"lexer instead (all their quoted text counts as pinned), or could not be read "
            f"at all: {', '.join(d['unparsed'])}"
        )
    if d["tests"]:
        print("\nAfter editing it, re-run the suites that pin it:")
        print(f"  pytest {' '.join(d['tests'])}")
    for f in d["free"]:
        a_, b_ = f["lines"]
        where = f"line {a_}" if a_ == b_ else f"lines {a_}-{b_}"
        print(f"\n--- {f['chars']} chars free, {where} ---\n{f['text']}")
    print("\nFree means no test holds it, not that it is not a rule. Read what you delete.")
    return OK


def cmd_precommit(a, c: Ctx) -> int:
    """A `.pre-commit-config.yaml` proposed for this repository's stacks."""
    out = A.precommit(c.repo, where=c.called_from, ddflow_cmd=a.ddflow_cmd, write=a.write)
    if c.json:  # a body for EVERY outcome, failure included, and the reason beside it
        emit_json(out.body())
        if out.exit != OK and out.reason:
            print(out.reason, file=sys.stderr)  # a bare `{}` and an exit code say nothing
        return out.exit
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    d = out.data
    if "stacks" not in d:  # refused before anything was proposed
        print(out.reason, file=sys.stderr)
        return out.exit
    stacks = ", ".join(sorted(d["stacks"])) or "none detected"
    if d["written"]:
        print(f"Wrote {d['path']} for: {stacks}.")
    elif out.exit != OK:
        print(out.reason, file=sys.stderr)
    else:
        print(d["text"], end="")
        where = "exists -- compare, and merge by hand" if d["exists"] else "does not exist yet"
        print(f"\n# {d['path']} {where}. --write creates it; it never replaces one.")
    if not d["ddflow_cmd_found"]:
        print(
            f"# NOTE: `{d['ddflow_cmd']}` is not found from here, and the ddflow hooks run it "
            "on every commit: pass --ddflow-cmd with a command that reaches ddflow."
        )
    if not d["ddflow_cmd_recognised"]:
        print(
            f"# NOTE: `ddflow hooks status` finds these hooks by 'ddflow' in their command, "
            f"so `{d['ddflow_cmd']}` will be reported NOT installed although it runs."
        )
    for prog, stages in d["missing"].items():
        print(
            f"# NOTE: {prog} is not found here; the hook that runs it would fail at "
            f"{'/'.join(stages)} until it is installed (or drop that hook)."
        )
    if d["ddflow_hooks_installed"]:
        print(
            f"# ddflow's own {', '.join(d['ddflow_hooks_installed'])} hook(s) are installed: "
            "`pre-commit install` would keep them as .legacy and run them beside the local "
            "hooks. Run `ddflow hooks uninstall` first."
        )
    # Said on EVERY run, not only the one that wrote the file: a config nobody activated
    # runs nothing, and the run after installing pre-commit is when this is needed.
    activate = f"`{d['activate']}` activates it."
    if d["installed"] is None:
        print("# Could not tell whether pre-commit is installed: its probe did not answer.")
    elif not d["installed"]:
        print("# pre-commit is not installed: ask the operator, then `pipx install pre-commit`.")
    print(f"# {activate}")
    return out.exit
