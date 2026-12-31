"""Shared helpers and wire-shape tables for the tests/test_api_layer_*.py modules."""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow import api
from ddflow.api.dispatch import _render as _render_dispatch
from ddflow.core.clock import epoch
from ddflow.surfaces.declared import all_commands
from ddflow.surfaces.mcp import TOOLS

OK, FAIL, NOTHING, REFUSED = 0, 1, 2, 3

#: Which measured keys each tool may have, BY TOOL: two runs of the same command cannot
#: agree on a wall-clock reading, so the comparison must not either. `bisect` records
#: each run's wall time and `rebuild` its total, and under suite load the two surfaces
#: round them differently (0.0 vs 0.01), failing a parity test on a float no caller can
#: rely on (bug Ba0904a2430). Scoped by tool on purpose: a tool that later adds a
#: CONTRACT field named `seconds` must not stop being compared (roborev on 3ea8143b).
_MEASURED_KEYS = {
    "ddflow_bisect": frozenset({"seconds"}),
    "ddflow_rebuild": frozenset({"seconds"}),
    # Ages are measured against the clock of each call.
    "ddflow_lanes": frozenset({"now", "for_s", "heartbeat_age_s", "since"}),
    "ddflow_metrics": frozenset({"now"}),
    # `now` is wall-clock at each call; the two surfaces run at different moments.
    "ddflow_paths": frozenset({"now"}),
    "ddflow_delta": frozenset({"now"}),
    # `now` is read at each call and the text prints it in its first line
    "ddflow_coordinator_report": frozenset({"now", "text"}),
    # built over "since the last report", which each surface reads at its own moment
    "ddflow_status_report": frozenset({"now", "since", "sections", "text"}),
    # live host readings, sampled once per surface; the level is derived from them
    # (bug B577ed97ae2). `cpu_cores` and the key set stay compared.
    "ddflow_resources": frozenset(
        {
            "cpu_pct",
            "psi_cpu",
            "psi_io",
            "psi_mem",
            "mem_available_pct",
            "disk_used_pct",
            "inode_used_pct",
            "pids_used_pct",
            "fd_used_pct",
            "level",
            "signal",
            "hint",
        }
    ),
}
_MEASURED = "\x00measured"


def _without_measured(value, measured=frozenset()):
    """`value` with every measured key's value replaced, every key KEPT.

    The replacement keeps the VALUE'S TYPE (`(_MEASURED, "float")`), so a real `None`
    against a float still fails, and keeping the key means a missing run or an added
    field still compares unequal.
    """
    if isinstance(value, dict):
        return {
            key: (
                (_MEASURED, type(item).__name__)
                if key in measured
                else _without_measured(item, measured)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_measured(item, measured) for item in value]
    return value


#: tool -> the key that holds an ABSOLUTE time read from the clock of the call plus a
#: configured span (a dispatch action's `deadline_at` is `now + [lease].ttl_s`). The two
#: surfaces are called one after the other, so the later reading is larger by the seconds
#: between the calls, and the same number is printed again in the body's text
#: (B4a595b2f2d). Not a measured key: masking it would stop comparing the span, the one
#: thing the field carries. The caller MEASURES how long its two calls took together and
#: passes it (`apart_s`): no fixed allowance, so a span that differs by more than the calls
#: really took still fails.
_ABSOLUTE_TIME_KEYS = {
    "ddflow_dispatch": "deadline_at",
    "ddflow_digest": "since",  # now less one day, as text (B-digest-wire-test-crosses-a-second)
}
_NUMBER = re.compile(r"(\d+)")


def _dispatch_text(body):
    """A dispatch body's `text` as the product renders it from the body's own fields."""
    return _render_dispatch(
        body["starts"], body["moves"], body["chains"]["chains"], body["actions"]
    )


#: tool -> (key, how the product derives that string from the REST of the body). A string
#: that prints a row's clock reading outside the row is never edited number by number: it is
#: derived again from the aligned fields, and only when the body's own string was exactly
#: that derivation to begin with.
_DERIVED_TEXT = {"ddflow_dispatch": ("text", _dispatch_text)}
#: tool -> the row's OWN string fields that print its absolute time (an unavailable action's
#: `question` says "manually before <deadline>"). No other string of a row is ever touched:
#: an id, an item, an owner or a next call that differs is a disagreement.
_ROW_PRINTS = {"ddflow_dispatch": frozenset({"question"})}


#: A clock reading as text, to the second and no finer: `2026-12-30T17:35:26Z`.
_ISO_SECOND = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _whole_seconds(value) -> int | None:
    """A clock reading as whole epoch seconds, a number or text to the second; None for else, a
    date that does not exist among it."""
    if type(value) is int:
        return value
    if type(value) is not str or not _ISO_SECOND.fullmatch(value):
        return None
    read = epoch(value, default=math.nan)
    return None if math.isnan(read) else int(read)


def _clock_pair(ours, theirs, key, bound):
    """(later, earlier) when the two rows hold ONE clock-derived time read ``bound`` whole
    seconds apart at most, else None. A row whose time is FIXED is never one: an operator
    question's deadline is its approval's `expires_at`, the same on every call."""
    a, b = ours.get(key), theirs.get(key)
    seconds = [_whole_seconds(x) for x in (a, b)]
    fixed = any((row.get("approval") or {}).get("expires_at") for row in (ours, theirs))
    ok = (
        None not in seconds
        and type(a) is type(b)
        and not fixed
        and 0 < seconds[0] - seconds[1] <= bound
    )
    return (a, b) if ok else None


def _reprint(ours, theirs, pair):
    """``theirs`` with the earlier number of ``pair`` replaced by the later one wherever
    ``ours`` prints the later one at the same position; the rest of the string is untouched."""
    a, b = _NUMBER.split(ours), _NUMBER.split(theirs)
    if len(a) != len(b):
        return theirs
    later, earlier = (str(n) for n in pair)
    return "".join(  # odd places are the numbers
        x if i % 2 and (x, y) == (later, earlier) else y
        for i, (x, y) in enumerate(zip(a, b, strict=True))
    )


def _on_one_clock(tool, later, earlier, apart_s):
    """``earlier`` as it would read had its call read ``later``'s clock.

    ``apart_s`` is the measured time from just before the earlier call to just after the
    later one. The bodies carry whole seconds, so two readings inside that window differ by
    at most ``ceil(apart_s)``; 0 allows no difference. The two bodies are walked TOGETHER,
    row by row, never by value:

    * a row's clock-derived time (`_clock_pair`) that is behind the same row's in ``later``
      by no more than that is replaced by it, and so is that pair of numbers where the
      row's strings that print it do (`_ROW_PRINTS`), and no other string of the row;
    * no string outside a row is edited. The one that prints the rows (`_DERIVED_TEXT`) is
      derived again from the aligned fields, provided ``earlier``'s was exactly the
      derivation of its own fields.

    Everything else is left alone, so the comparison that follows still fails on it: a
    fixed deadline, a value that is no integer, a time ahead of the later call's, a pair
    further apart than the calls were, a text that is not what its fields render.
    """
    key = _ABSOLUTE_TIME_KEYS.get(tool)
    if key is None:
        return earlier
    bound, moved, prints = math.ceil(apart_s), [], _ROW_PRINTS.get(tool, frozenset())

    def align(ours, theirs):
        if isinstance(ours, dict) and isinstance(theirs, dict):
            own = _clock_pair(ours, theirs, key, bound)
            moved.extend([own] if own else [])
            return {k: field(ours, k, v, own) for k, v in theirs.items()}
        if isinstance(ours, list) and isinstance(theirs, list) and len(ours) == len(theirs):
            return [align(x, y) for x, y in zip(ours, theirs, strict=True)]
        return theirs

    def field(ours, k, value, own):
        if k not in ours:
            return value
        if own and k == key:
            return ours[k]
        if own and k in prints and isinstance(value, str) and isinstance(ours[k], str):
            return _reprint(ours[k], value, own)
        return align(ours[k], value)

    aligned = align(later, earlier)
    if not moved:
        return earlier
    name, derive = _DERIVED_TEXT.get(tool, ("", None))
    try:
        if derive and earlier.get(name) == derive(earlier):
            aligned[name] = derive(aligned)
    except (AttributeError, KeyError, TypeError):
        pass  # a body without the fields the text is derived from: its text stays as it is
    return aligned


def _differing_paths(tool, a, b, apart_s=0, at="$"):
    """Where the two bodies differ once they are on one clock and the measured keys are
    masked: the paths, not the bodies, because a failure that prints two long bodies cuts
    off before the difference. Same arguments as `_surfaces_agree`."""
    if tool:
        b = _on_one_clock(tool, a, b, apart_s)
    a, b = (_without_measured(x, _MEASURED_KEYS.get(tool, frozenset())) for x in (a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        out = [f"{at}.{k} (only one surface has it)" for k in sorted(set(a) ^ set(b))]
        for k in sorted(set(a) & set(b)):
            out += _differing_paths("", a[k], b[k], at=f"{at}.{k}")
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [
            p
            for i, (x, y) in enumerate(zip(a, b, strict=True))
            for p in _differing_paths("", x, y, at=f"{at}[{i}]")
        ]
    return [] if a == b else [f"{at}: {a!r} != {b!r}"[:300]]


def _surfaces_agree(tool, a, b, apart_s=0):
    """The parity comparison, in ONE place so the regression test exercises the same
    call the migrated-tool test runs, not a copy of it (roborev on 3ea8143b). ``a`` is the
    body of the LATER call, ``b`` of the earlier one, ``apart_s`` the measured seconds
    between them (`_on_one_clock`); 0, the default, allows no clock difference at all."""
    measured = _MEASURED_KEYS.get(tool, frozenset())
    b = _on_one_clock(tool, a, b, apart_s)
    return _without_measured(a, measured) == _without_measured(b, measured)


#: Tools still dispatched by flattening arguments to argv. May only ever DECREASE.
#: Raising it means a new tool was added on the path this layer exists to replace.
ARGV_TOOLS_CEILING = 0


def _typed() -> list[str]:
    return sorted(n for n, s in TOOLS.items() if "api" in s)


def _argv_only() -> list[str]:
    """Tools that actually flatten to argv — keyed on the `argv` entry, NOT on the
    absence of `api`.

    The difference is not cosmetic. A third dispatch kind exists (`identify`, which
    mutates the connection and calls neither layer), and "not typed" counted it as a
    string-path tool — which would have forced the ceiling UP to admit a tool that does
    not use the string path at all. A ratchet you raise to accommodate something it was
    never measuring has stopped measuring anything.
    """
    return sorted(n for n, s in TOOLS.items() if "argv" in s)


# -- B37: one answer, two presentations -------------------------------------------------


#: MCP tool -> the CLI argv whose `--json` output it must reproduce EXACTLY.
#: Every migration adds a row. The point is that a tool's wire shape is a CONTRACT its
#: consumers depend on, and B37 exists to remove a duplicated rendering, not to redefine
#: contracts -- `ddflow_loops` silently went from a JSON array to an object and broke two
#: demo scenarios before this existed.
#: tool -> (the CLI argv whose `--json` body it must reproduce, the MCP arguments).
#:
#: Both halves are needed because the two surfaces take their input differently: the
#: CLI puts an id in argv, the MCP call puts it in `arguments`. The first version of
#: this map carried argv only and called every tool with `{}`, which silently made any
#: tool REQUIRING an argument fail with "missing required argument" instead of
#: comparing anything — a shape test that never reached the shape.
MIGRATED_WIRE_SHAPES: dict[str, tuple[list[str], dict[str, object]]] = {
    "ddflow_loops": (["loops"], {}),
    "ddflow_health": (["health"], {}),
    "ddflow_watch": (["watch", "--pid", "999999"], {"pid": 999999}),
    "ddflow_docs": (["docs", "check"], {"verb": "check"}),
    "ddflow_record": (["record", "risk", "list"], {"args": ["risk", "list"]}),
    "ddflow_progress": (["progress"], {}),
    "ddflow_decision_list": (["decision", "list"], {}),
    "ddflow_decision_show": (["decision", "show", "D1"], {"id": "D1"}),
    "ddflow_decision_applicable": (["decision", "applicable", "T1"], {"id": "T1"}),
    "ddflow_workflow": (["workflow"], {}),
    "ddflow_workflow_state": (["workflow", "state"], {}),
    "ddflow_verify": (["verify", "T1"], {"id": "T1"}),
    "ddflow_verify_filed": (["verify-filed", "T1"], {"ids": "T1"}),
    "ddflow_ci": (["ci", "status"], {"action": "status"}),
    "ddflow_bug_file_tasks": (["bug", "file-tasks"], {}),
    "ddflow_bug_search": (["bug", "search", "fixture"], {"text": "fixture"}),
    "ddflow_status": (["status"], {}),
    "ddflow_onboard": (["onboard"], {}),
    "ddflow_export": (["export"], {}),
    "ddflow_rebuild": (["rebuild"], {}),
    "ddflow_show": (["show", "T1"], {"id": "T1"}),
    "ddflow_recover": (["recover"], {}),
    # Text-bodied: their CLI form has no `--json` either, so the comparison is
    # document against document.
    "ddflow_doctor": (["doctor"], {}),
    "ddflow_board": (["board"], {}),
    "ddflow_replay": (["replay"], {}),
    "ddflow_render": (["render", "--show", "board"], {"show": "board"}),
    "ddflow_gate_status": (["gate", "status", "T1"], {"id": "T1"}),
    "ddflow_gate_list": (["gate", "list"], {}),
    "ddflow_queue": (["queue", "status"], {"action": "status"}),
    "ddflow_next": (["next"], {}),
    # timeout 0: the question without the sleep, so both surfaces answer the same moment.
    "ddflow_wait": (["wait", "--timeout", "0"], {"timeout": 0}),
    "ddflow_brief": (["brief"], {}),
    "ddflow_history": (["history"], {}),
    # limit 50: the CLI default; over MCP the default is the bounded 25.
    "ddflow_list": (["task", "list"], {"kind": "task", "limit": 50}),
    "ddflow_phase_status": (["phase", "status", "P1"], {"id": "P1"}),
    "ddflow_lesson_search": (["lesson", "search", "x"], {"query": "x"}),
    "ddflow_lesson_verify": (["lesson", "verify"], {}),
    "ddflow_memory_list": (["memory", "list"], {}),
    "ddflow_job_list": (["job", "list"], {}),
    "ddflow_recall": (["recall", "x"], {"query": "x"}),
    "ddflow_similar": (["similar", "x"], {"text": "x"}),
    "ddflow_dupes": (["dupes"], {}),
    "ddflow_reviewers_list": (["reviewers", "list"], {}),
    "ddflow_cleanup": (["cleanup"], {}),
    "ddflow_cadence": (["cadence"], {}),
    "ddflow_lanes": (["lanes"], {}),
    "ddflow_probe": (["probe", "x"], {"id": "x"}),
    "ddflow_metrics": (["metrics"], {}),
    # The fixture repository has no suite, so this is the exit-2 body; the OK body is compared
    # against the CLI's in tests/test_prose_pins.py.
    "ddflow_pins": (["pins", "README.md"], {"document": "README.md"}),
    # The fixture's only change is uncommitted setup, so this compares the no-test body.
    "ddflow_tests": (["tests"], {}),
    # Without `write` it only proposes, so both surfaces see the same repository.
    "ddflow_precommit": (["precommit"], {}),
    "ddflow_import_verify": (["import", "--verify"], {}),
    "ddflow_companions": (["companions", "list"], {}),
    # A command that cannot be spawned makes the result deterministic on both surfaces
    # (state `unavailable`, one run that could not be made); a real run would not be.
    "ddflow_bisect": (
        ["bisect", "tests/t.py::t", "--cmd", "no-such-runner-xyz {tests}"],
        {"victim": "tests/t.py::t", "cmd": "no-such-runner-xyz {tests}"},
    ),
    # Verifying SPAWNS the servers, and the fixture's cache says the shipped ones are
    # installed, so a default run would start real `npx`/`docker` children whose timings
    # differ between the two calls. Naming a cli companion launches nothing: both surfaces
    # report the same `skipped` list and exit 2.
    "ddflow_companions_verify": (["companions", "--verify", "--id", "optmem"], {"id": "optmem"}),
    # The plan only reads, so both surfaces see the same project.
    "ddflow_upgrade": (["upgrade"], {}),
    "ddflow_hooks": (["hooks", "status"], {}),
    "ddflow_help": (["help"], {}),
    "ddflow_prompts": (["prompts", "list"], {}),
    "ddflow_configure": (["config", "--explain"], {}),
    # Nothing runs there, so both surfaces say so and exit 2.
    "ddflow_gate_cancel": (
        ["gate", "cancel", "T1", "unit_tests"],
        {"id": "T1", "gate": "unit_tests"},
    ),
    "ddflow_gate_verify": (
        ["gate", "verify", "T1", "unit_tests"],
        {"id": "T1", "gate": "unit_tests"},
    ),
    "ddflow_pr_status": (["pr", "status"], {}),
    "ddflow_pr_sync": (["pr", "sync"], {}),
    "ddflow_version_show": (["version", "show"], {}),
    # --dry-run writes nothing, so both surfaces see the same state.
    "ddflow_version_cut": (["version", "cut", "--dry-run"], {"dry_run": True}),
    "ddflow_flow_show": (["flow", "show"], {}),
    "ddflow_promote_status": (["promote", "status"], {}),
    "ddflow_rule_inventory": (["rule", "inventory"], {}),
    "ddflow_rule_list": (["rule", "list"], {}),
    "ddflow_rule_search": (["rule", "search", "test"], {"query": "test"}),
    "ddflow_rule_sync": (["rule", "sync"], {}),
    "ddflow_rule_show": (["rule", "show", "r-test"], {"id": "r-test"}),
    "ddflow_session_inbox": (["session", "inbox"], {}),
}
# A new command declares its own row (`Command.wire_shape`) instead of editing this table.
MIGRATED_WIRE_SHAPES.update(
    {c.tool: c.wire_shape for c in all_commands() if c.tool and c.wire_shape}  # type: ignore[misc]
)

#: Migrated tools whose body CANNOT be compared by invoking both surfaces, because
#: invoking them twice is not the same as invoking them once.
#:
#: They WRITE. The second call sees the state the first produced, and where the id is
#: auto-generated it is content-addressed with a nanosecond stamp, so the two bodies
#: differ by construction. Listing them here — rather than letting them fall out of the
#: map unnoticed — is what keeps `test_every_typed_tool_has_a_wire_shape_row` honest:
#: an unlisted tool is a missing contract, and a listed one is a deliberate exemption
#: with a reason. Each still needs its own behavioural test.
#: Migrated tools whose body is a DOCUMENT rather than JSON, on both surfaces and before
#: the migration too — their argv form carries no `--json`. Compared text-to-text; parsing
#: them as JSON is what the first version of the comparison did, and it reported a
#: markdown board as "no JSON body".
TEXT_BODIED = {
    "ddflow_brief",
    # The sites a forbidden pattern reappeared at ARE the finding (B20): a caller reads
    # which, rather than parsing how many.
    "ddflow_lesson_verify",
    "ddflow_configure",
    "ddflow_reviewers_list",
    "ddflow_doctor",
    "ddflow_gate_status",
    "ddflow_gate_list",
    "ddflow_board",
    "ddflow_replay",
    "ddflow_render",
}

WRITES_NOT_COMPARABLE = {
    # Commits the shards: a second call finds nothing uncommitted and exits 2. Pinned by
    # tests/test_checkpoint.py.
    "ddflow_checkpoint",
    # Many edits / a fold in one transaction: a second call finds nothing to do. Pinned by
    # tests/test_batch_fold.py.
    "ddflow_batch",
    "ddflow_task_fold",
    "ddflow_rename",  # a second call finds the old id abandoned; tests/test_rename_item.py
    "ddflow_promote_add",
    # Reads or WRITES the forge (a reply, a resolve); pinned by tests/test_review_threads.py.
    "ddflow_pr_threads",
    "ddflow_promote_deployed",  # appends a deploy record each call; pinned by tests/test_environments.py
    "ddflow_flow_choose",
    "ddflow_update",
    # Releases held work: a second call finds nothing blocked and exits 2. Its behaviour
    # is pinned by tests/test_import_fidelity.py.
    "ddflow_unblock",
    # Each call records a new memory under a content-addressed id / forgets one.
    "ddflow_memory_add",
    "ddflow_memory_forget",
    # Records an observation the FIRST time it sees a change: the second surface sees
    # none. Its row compared two empty results (roborev 829); pinned by
    # tests/test_external_deps.py instead.
    "ddflow_external_sync",
    # Launch a process / register one / end one: none can be invoked twice identically.
    "ddflow_job_run",
    "ddflow_job_add",
    "ddflow_job_end",
    "ddflow_setup",
    "ddflow_workflow_pipeline",
    "ddflow_workflow_gate",
    "ddflow_workflow_drop",
    "ddflow_decision_add",
    "ddflow_decision_supersede",
    "ddflow_gate_run",
    "ddflow_gate_record",
    "ddflow_gate_skip",
    "ddflow_phase_add",
    # Writes an `item.completed`: a second call finds the phase already closed and is
    # refused, so invoking it twice is not the same as invoking it once.
    "ddflow_phase_close",
    # Writes a `phase.completed` retire: a second call finds the phase already done.
    "ddflow_phase_complete",
    # Writes a `phase.need_lifted`: a lift then an undo is not the same as one call, and a second
    # lift finds the edge already gone and is refused.
    "ddflow_phase_lift",
    "ddflow_task_add",
    "ddflow_split",
    # Settles a contest: a second call finds nothing contested and is refused (exit 3).
    "ddflow_resolve",
    "ddflow_claim",
    "ddflow_heartbeat",
    "ddflow_release",
    # Commit, pause and release: a second call finds nothing held.
    "ddflow_pause",
    "ddflow_stop",
    "ddflow_complete",
    "ddflow_abandon",
    "ddflow_remove",
    "ddflow_block",
    "ddflow_merge",
    "ddflow_lesson_add",
    "ddflow_link",
    "ddflow_research_add",
    "ddflow_bug_found",
    "ddflow_bug_fixed",
    "ddflow_bug_invalid",
    # Closes a bug / cuts a suggestion onto another agent's tip: the first call changes
    # the state the second would again; pinned by tests/test_bug_duplicate.py and
    # tests/test_suggest.py.
    "ddflow_bug_duplicate",
    "ddflow_suggest",
    "ddflow_session_start",
    "ddflow_session_prompt",
    "ddflow_session_note",
    "ddflow_session_end",
    # ask/message/withdraw write (file a request, send a lane message, take an ask back), so
    # a second call differs by construction. message still has its CLI twin (`session
    # message`); ask/asks/withdraw declare `path=()` (folded into `ddflow_session` by D-RA-6;
    # the CLI face is `approvals list`, a different shape), so no CLI argv exists there for a
    # `MIGRATED_WIRE_SHAPES` row — the no-CLI-argv ground alone exempts the read `asks`. Shapes
    # pinned by tests/test_approvals_mcp.py and tests/test_wake_reasons.py.
    "ddflow_session_ask",
    "ddflow_session_asks",
    "ddflow_session_message",
    "ddflow_session_withdraw",
    "ddflow_review",
    "ddflow_review_triage",
    "ddflow_reviewers_detect",
    "ddflow_import",
    "ddflow_companions_add",
    "ddflow_rule_add",
    "ddflow_rule_edit",
    "ddflow_rule_remove",
    # Restarts / ends THIS server (re-exec in place, or end the process): invoking it twice
    # is not the same as invoking it once — the second call finds the server already
    # re-exec'd/ended — and its CLI twin runs in a separate process whose hosting detects
    # differently, so the two surfaces cannot be invoked identically. Pinned by
    # tests/test_mcp_lifecycle.py instead. (B-mcp-server-lifecycle)
    "ddflow_restart",
    "ddflow_kill",
    # Creates the durable work directory on first use (`created` is True once, then False), so
    # the second surface's body differs by construction; the list form answers 'nothing' with a
    # refusal block on MCP only. Pinned by tests/test_workdir_durable.py. (B733a792c10)
    "ddflow_work_path",
}


def _pipeline(repo):
    return api.workflow_show(repo).data["task_pipeline"]
