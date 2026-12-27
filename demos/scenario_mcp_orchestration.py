"""Scenario 5 — a whole multi-phase project, agents driving it over MCP.

This is the scenario the others are pieces of. Two agents, each a separate MCP client
process, build a real Python library across two dependent phases: they bootstrap the
project, configure it, discover a local reviewer, fill the queue, fan out on independent
tasks, run real tests, get refused by the enforcement hook, merge, and close both phases
— every agent operation through JSON-RPC, because that is the surface an agent actually
uses. The one exception is the operator's: setting a gate command, which an agent may not
do, runs the CLI from a shell with no agent marker.

The invented project is `taskmetrics`: parse duration strings, compute statistics, and
render a report. It is chosen so the dependency graph is real rather than decorative —

    P1  core
        T1 parse   (taskmetrics/parse.py)      independent
        T2 stats   (taskmetrics/stats.py)      independent
        T3 cli     (taskmetrics/cli.py)        needs T1 AND T2
    P2  report     needs P1
        T4 render  (taskmetrics/report.py)

— so the run must show T1 and T2 going out in parallel, T3 withheld until both land,
and P2 withheld until P1 closes. The code is small but genuinely functional, and every
test that runs is a real test of real behaviour.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from harness import McpClient, Scenario
from orchestration_data import (
    CLI_PY,
    CLI_TEST,
    PARSE_PY,
    PARSE_TEST,
    SCAFFOLD,
    STATS_PY,
    STATS_TEST,
    _commit_in,
)

ROOT = Path(__file__).resolve().parents[1]


def run(sc: Scenario) -> None:
    sc.head("SCENARIO 5 — a two-phase project agents over MCP, one operator CLI write")
    sc.make_repo("taskmetrics", SCAFFOLD)
    alpha = McpClient(sc.repo, ROOT, agent="alpha")
    beta = McpClient(sc.repo, ROOT, agent="beta")

    try:
        # -- 1. bootstrap ---------------------------------------------------------
        sc.step("Agent ALPHA connects to a repository that has never seen ddflow")
        init = alpha.initialize()
        sc.check("the handshake succeeds", init["serverInfo"]["name"] == "ddflow")
        sc.check(
            "the server tells an unadopted repo to run setup FIRST",
            "does not use ddflow yet" in init["instructions"]
            and "ddflow_setup" in init["instructions"],
        )
        # Asserted on INTENT, not on a phrase. This text is
        # `templates/prompts/mcp_instructions.md` now — a project may rewrite it
        # wholesale — so pinning its exact wording would make an operator's edit look
        # like a regression. What must survive any rewording is the instruction itself:
        # do not start talking about a work queue nobody asked for.
        told = init["instructions"].lower()
        sc.check(
            "and does not nag a project that never asked for it",
            "has not asked" in told and ("carry on" in told or "say nothing" in told),
            init["instructions"][-300:],
        )

        sc.step("ALPHA bootstraps the project over MCP")
        out, code = alpha.tool("ddflow_setup", agents="claude")
        sc.check("ddflow_setup succeeded", code == 0, out[-300:])
        sc.check("it created the queue directory", (sc.repo / ".ddflow").is_dir())
        sc.check(
            "it wrote the per-project instructions into AGENTS.md",
            "ddflow:begin rules/work-queue" in (sc.repo / "AGENTS.md").read_text(),
        )
        sc.check(
            "it installed the enforcement hook",
            (sc.repo / ".git" / "hooks" / "pre-commit").exists(),
        )
        sc.git("add", "-A")
        sc.git("-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "ddflow: adopt")

        sc.step("ALPHA configures the project through MCP; the operator sets the gate command")
        # A gate command is code ddflow runs, so only the operator may set it.
        _, code = alpha.tool(
            "ddflow_configure", set="gate.unit_tests.command", value="python3 -m pytest tests/ -q"
        )
        sc.check("an agent may not set a gate command", code == 3, f"exit {code}")
        sc.operator_gate_command("unit_tests", "python3 -m pytest tests/ -q")
        alpha.tool("ddflow_configure", set="enforce.commit_without_lease", value="block")
        # A CI runner has no model server, so CI always takes the no-reviewer path below.
        # The pre-push hook sets DDFLOW_DEMO_NO_REVIEWER to take that same path on a machine
        # that has one: there, a real review costs minutes that depend on how busy the
        # server is (89 s to 240 s for this scenario alone), and it is not what CI checks.
        if os.environ.get("DDFLOW_DEMO_NO_REVIEWER", "").lower() in ("1", "true", "yes"):
            detected = "discovery skipped: DDFLOW_DEMO_NO_REVIEWER is set"
        else:
            detected, _ = alpha.tool("ddflow_reviewers_detect", write=True)
        has_reviewer = "family" in detected
        sc.note(
            f"reviewer discovery: {detected.strip().splitlines()[0][:90]}"
            if has_reviewer
            else "no local model server found; the critic gate "
            "will report UNAVAILABLE, which is the point"
        )
        listed, _ = alpha.tool("ddflow_reviewers_list")
        if has_reviewer:
            sc.check(
                "the discovered reviewer is registered and declares its family",
                "alibaba" in listed or "family" in listed or "critic" in listed,
                listed[:200],
            )

        # After a fresh setup the instructions must stop asking for what is now set.
        init2 = McpClient(sc.repo, ROOT, agent="probe")
        try:
            text = init2.initialize()["instructions"]
        finally:
            init2.close()
        sc.check(
            "the instructions now point at ddflow_brief, not setup",
            "ddflow_brief" in text and "does not use ddflow yet" not in text,
        )
        sc.check(
            "and no longer ask for a test command",
            "No test command is configured" not in text,
            text[-300:],
        )

        # -- 2. fill the queue ----------------------------------------------------
        sc.step("Build a two-phase queue with real dependencies")
        alpha.tool(
            "ddflow_phase_add",
            id="P1",
            title="Core",
            body="Duration parsing, statistics, and a CLI over both.",
        )
        alpha.tool(
            "ddflow_phase_add",
            id="P2",
            title="Reporting",
            needs="P1",
            body="Markdown report built on the core.",
        )
        for tid, title, needs, globs in [
            ("P1.T1", "duration parser", "", "taskmetrics/parse.py,tests/test_parse.py"),
            ("P1.T2", "summary statistics", "", "taskmetrics/stats.py,tests/test_stats.py"),
            ("P1.T3", "command line", "P1.T1,P1.T2", "taskmetrics/cli.py,tests/test_cli.py"),
            ("P2.T4", "markdown report", "P1", "taskmetrics/report.py,tests/test_report.py"),
        ]:
            alpha.tool(
                "ddflow_task_add",
                id=tid,
                phase=tid.split(".")[0],
                title=title,
                needs=needs,
                globs=globs,
            )

        sc.step("The brief is what an agent reads instead of the rule files")
        brief, _ = alpha.tool("ddflow_brief", phase="P1")
        sc.check("it names what is ready", "P1.T1" in brief and "P1.T2" in brief)
        sc.check("it explains what is blocked and why", "Blocked" in brief and "P1.T3" in brief)
        sc.check(
            "it stays inside its token budget",
            len(brief) // 4 <= 1400,
            f"{len(brief) // 4} approx tokens",
        )

        # -- 3. fan out -----------------------------------------------------------
        sc.step("Ask what may start — two independent tasks, one blocked")
        plan = alpha.jtool("ddflow_next", phase="P1")
        ready = sorted(r["id"] for r in plan["ready"])
        sc.check("T1 and T2 are offered together", ready == ["P1.T1", "P1.T2"], str(ready))
        blocked = {b["item"]: b for b in plan["blocked"]}
        sc.check(
            "T3 is withheld on its dependencies",
            blocked["P1.T3"]["reason"] == "deps"
            and sorted(blocked["P1.T3"]["waiting_on"]) == ["P1.T1", "P1.T2"],
            json.dumps(blocked.get("P1.T3")),
        )
        sc.check(
            "the critical path is reported as two deep",
            len(plan["critical_path"]) >= 2,
            str(plan["critical_path"]),
        )

        sc.step("ALPHA and BETA claim one task each, simultaneously")
        a_claim = alpha.jtool(
            "ddflow_claim", id="P1.T1", globs="taskmetrics/parse.py,tests/test_parse.py"
        )
        b_claim = beta.jtool(
            "ddflow_claim", id="P1.T2", globs="taskmetrics/stats.py,tests/test_stats.py"
        )
        wt_a, wt_b = Path(a_claim["worktree"]), Path(b_claim["worktree"])
        sc.check("each agent got its own worktree", wt_a != wt_b)
        sc.check(
            "both are real git checkouts", (wt_a / ".git").exists() and (wt_b / ".git").exists()
        )
        sc.check(
            "the claim records the holder",
            a_claim["holder"] == "alpha" and b_claim["holder"] == "beta",
            f"{a_claim['holder']} / {b_claim['holder']}",
        )

        sc.step("A third agent tries to take a task whose files overlap ALPHA's")
        alpha.tool(
            "ddflow_task_add",
            id="P1.T9",
            phase="P1",
            title="parser tweak",
            globs="taskmetrics/parse*.py",
        )
        gamma = McpClient(sc.repo, ROOT, agent="gamma")
        try:
            gamma.initialize()
            msg, code = gamma.tool("ddflow_claim", id="P1.T9")
            sc.check(
                "the claim is refused (exit 3), not silently allowed",
                code == 3,
                f"exit {code}: {msg[:200]}",
            )
            sc.check(
                "the refusal names the overlap and the holder",
                "overlaps" in msg and "alpha" in msg,
                msg[:200],
            )
            sc.check(
                "the refusal names an alternative the agent could take instead",
                "could take instead" in msg or "P1.T" in msg,
                msg[:250],
            )
        finally:
            gamma.close()

        # -- 4. implement ---------------------------------------------------------
        sc.step("Both agents write real code in their own worktrees")
        sc.write("taskmetrics/parse.py", PARSE_PY, repo=wt_a)
        sc.write("tests/test_parse.py", PARSE_TEST, repo=wt_a)
        sc.write("taskmetrics/stats.py", STATS_PY, repo=wt_b)
        sc.write("tests/test_stats.py", STATS_TEST, repo=wt_b)

        sc.step("The enforcement hook refuses a commit ALPHA has not claimed")
        (wt_a / "taskmetrics" / "stats.py").write_text("# poaching beta's file\n")
        subprocess.run(
            ["git", "-C", str(wt_a), "add", "taskmetrics/stats.py"], check=True, timeout=120
        )
        r = subprocess.run(
            ["git", "-C", str(wt_a), "commit", "-m", "poach"],
            capture_output=True,
            text=True,
            env={**__import__("os").environ, "DDFLOW_AGENT": "alpha"},
            timeout=180,
        )
        sc.check("git refused the commit", r.returncode != 0)
        sc.check(
            "and said which agent holds the file",
            "beta" in r.stderr and "STOP" in r.stderr,
            r.stderr[:300],
        )
        subprocess.run(
            ["git", "-C", str(wt_a), "reset", "-q", "HEAD", "taskmetrics/stats.py"],
            check=True,
            timeout=120,
        )
        (wt_a / "taskmetrics" / "stats.py").unlink()

        sc.step("Each agent commits only what it holds — now allowed")
        _commit_in(sc, wt_a, "P1.T1: duration parser")
        _commit_in(sc, wt_b, "P1.T2: summary statistics")
        sc.check(
            "both worktrees have exactly one new commit",
            sc.git("rev-list", "--count", "main..HEAD", repo=wt_a) == "1"
            and sc.git("rev-list", "--count", "main..HEAD", repo=wt_b) == "1",
        )

        # -- 5. gates -------------------------------------------------------------
        sc.step("Run the real test suites through MCP")
        # By default a gate never starts a whole suite unasked: PARTIAL, the rest is owed.
        out, code = alpha.tool("ddflow_gate_run", id="P1.T1", gate="unit_tests")
        sc.check(
            "unasked, unit_tests leaves the whole suite to the scheduled run",
            code == 2 and "PARTIAL" in out.upper() and '"deferred":true' in out.replace(" ", ""),
            out[-400:],
        )
        sc.operator_config("gates.unit_tests_scope", "full")  # the operator asks for it
        for agent, item in ((alpha, "P1.T1"), (beta, "P1.T2")):
            out, code = agent.tool("ddflow_gate_run", id=item, gate="unit_tests")
            sc.check(
                f"{item}: the real pytest run passed",
                code == 0 and "PASSED" in out.upper(),
                out[-400:],
            )
        status_a, _ = alpha.tool("ddflow_gate_status", id="P1.T1")
        sc.check("the gate status shows unit_tests ticked", "[x] unit_tests" in status_a, status_a)

        sc.step("Run the configured cross-family critic on ALPHA's diff")
        review_out, review_code = alpha.tool(
            "ddflow_review",
            id="P1.T1",
            intent="Parse human duration strings like '1h30m' into seconds, rejecting "
            "anything not fully consumed by the token pattern.",
        )
        if has_reviewer:
            sc.check(
                "the critic ran and recorded a verdict (0=clean, 1=findings, "
                "3=partial, 2=unavailable)",
                review_code in (0, 1, 2, 3),
                f"exit {review_code}",
            )
            sc.note(f"critic: {review_out.strip().splitlines()[-1][:110]}")
        else:
            sc.check(
                "with no reviewer configured it records UNAVAILABLE, not a pass",
                review_code == 2,
                review_out[:200],
            )
        st = alpha.jtool("ddflow_show", id="P1.T1")
        critic = st["gates"].get("critic", {})
        sc.check(
            "whatever happened, the critic outcome is recorded honestly",
            critic.get("outcome") in ("passed", "failed", "partial", "unavailable"),
            json.dumps(critic)[:250],
        )

        sc.step("Completion is refused until the remaining gates are satisfied")
        msg, code = alpha.tool("ddflow_complete", id="P1.T1", model="claude-opus-5")
        sc.check(
            "exit 3, with every unmet condition listed at once",
            code == 3,
            f"exit {code}: {msg[:200]}",
        )

        sc.step("Record the agent gates, then merge and complete")
        for agent, item, reviewer_model in (
            (alpha, "P1.T1", "qwen3-local"),
            (beta, "P1.T2", "gemini-2.5-pro"),
        ):
            for gate in ("research", "rules", "implement", "standards", "bug_hunt", "dedupe"):
                agent.tool(
                    "ddflow_gate_record", id=item, gate=gate, outcome="passed", evidence="checked"
                )
            agent.tool(
                "ddflow_gate_record",
                id=item,
                gate="rubber_duck",
                outcome="passed",
                evidence="no findings",
                model=reviewer_model,
            )
            # `gates.require_outcome`: a gate left silent blocks completion. There is no
            # critic endpoint in this invented project, so it is recorded as
            # UNAVAILABLE — which is the whole distinction, since "nobody ran it" and
            # "it found nothing" must not arrive looking the same.
            agent.tool(
                "ddflow_gate_record",
                id=item,
                gate="critic",
                outcome="unavailable",
                reason="no critic endpoint is configured in this demo repository",
            )
            out, code = agent.tool("ddflow_merge", id=item)
            sc.check(f"{item} merged cleanly", code == 0, out[:300])
            out, code = agent.tool("ddflow_complete", id=item, model="claude-opus-5")
            sc.check(f"{item} completed", code == 0, out[:300])

        sc.check(
            "both modules are on the main branch",
            "parse_duration" in sc.git("show", "main:taskmetrics/parse.py")
            and "summarise" in sc.git("show", "main:taskmetrics/stats.py"),
        )

        # -- 6. the dependent task unblocks --------------------------------------
        sc.step("T3 was blocked on T1 AND T2 — it must now be ready")
        plan = alpha.jtool("ddflow_next", phase="P1")
        ready = sorted(r["id"] for r in plan["ready"])
        sc.check(
            "T3 became ready the moment its last dependency landed", "P1.T3" in ready, str(ready)
        )
        sc.note(
            "Nothing told ddflow to unblock it — readiness is computed from the "
            "log, so it cannot drift from what actually shipped."
        )

        sc.step("ALPHA builds the CLI on top of both modules")
        claim = alpha.jtool(
            "ddflow_claim", id="P1.T3", globs="taskmetrics/cli.py,tests/test_cli.py"
        )
        wt_c = Path(claim["worktree"])
        sc.check(
            "the new worktree already contains its dependencies' code",
            (wt_c / "taskmetrics" / "parse.py").exists()
            and (wt_c / "taskmetrics" / "stats.py").exists(),
        )
        sc.write("taskmetrics/cli.py", CLI_PY, repo=wt_c)
        sc.write("tests/test_cli.py", CLI_TEST, repo=wt_c)
        _commit_in(sc, wt_c, "P1.T3: command line")
        out, code = alpha.tool("ddflow_gate_run", id="P1.T3", gate="unit_tests")
        sc.check(
            "the WHOLE suite passes in the new worktree — all three modules",
            code == 0 and "PASSED" in out.upper(),
            out[-500:],
        )
        for gate in ("research", "rules", "implement", "standards", "bug_hunt", "dedupe"):
            alpha.tool("ddflow_gate_record", id="P1.T3", gate=gate, outcome="passed", evidence="ok")
        alpha.tool(
            "ddflow_gate_record",
            id="P1.T3",
            gate="rubber_duck",
            outcome="passed",
            evidence="checked",
            model="gemini-2.5-pro",
        )
        alpha.tool(
            "ddflow_gate_record",
            id="P1.T3",
            gate="critic",
            outcome="unavailable",
            reason="endpoint busy with another review",
        )
        alpha.tool("ddflow_merge", id="P1.T3")
        out, code = alpha.tool("ddflow_complete", id="P1.T3", model="claude-opus-5")
        sc.check(
            "T3 completes, with the unavailable critic recorded as a GAP",
            code == 0 and "critic" in out,
            out[:300],
        )

        # -- 7. close the phase, unblock the next --------------------------------
        sc.step("P2 depends on P1 — it must still be blocked until P1 closes")
        plan = alpha.jtool("ddflow_next", phase="P2")
        sc.check("P2's task is withheld while P1 is open", not plan["ready"], str(plan["ready"]))

        sc.step("The speculative task from step 8 is dropped, not left dangling")
        out, code = alpha.tool(
            "ddflow_abandon", id="P1.T9", reason="the conflict probe did not become real work"
        )
        sc.check("it can be abandoned with a recorded reason", code == 0, out[:200])
        plan = alpha.jtool("ddflow_next", phase="P1")
        sc.check(
            "and is not offered again, nor listed as blocked",
            "P1.T9" not in [r["id"] for r in plan["ready"]]
            and "P1.T9" not in [b["item"] for b in plan["blocked"]],
            str(plan),
        )

        sc.step("Close phase P1 through its own pipeline")
        alpha.tool(
            "ddflow_gate_record",
            id="P1",
            gate="research",
            outcome="passed",
            evidence="scoped up front",
        )
        out, code = alpha.tool("ddflow_gate_run", id="P1", gate="unit_tests")
        sc.check("the phase-level suite runs against the merged result", code in (0, 2), out[-300:])
        for gate in ("tasks", "bug_hunt", "dedupe", "live_test", "corrections", "merge"):
            alpha.tool(
                "ddflow_gate_record", id="P1", gate=gate, outcome="passed", evidence="phase pass"
            )
        out, code = alpha.tool(
            "ddflow_gate_skip",
            id="P1",
            gate="docs",
            reason="Documentation work is outside the scope of this lifecycle scenario.",
        )
        sc.check("the docs gate is explicitly skipped", code == 0, out[:200])
        # phase_full_suite defaults to "require": record a full-suite pass on the merged tree
        # so the default close check stays exercised end to end (B7f54dbf1e3).
        sc.ddflow("ci", "run", "--full", "--command", "python3 -m pytest tests/ -q")
        out, code = alpha.tool("ddflow_complete", id="P1", model="claude-opus-5")
        sc.check("phase P1 completes once every task is done", code == 0, out[:300])

        sc.step("Now P2 unblocks")
        plan = alpha.jtool("ddflow_next", phase="P2")
        sc.check(
            "P2.T4 became available when its phase dependency closed",
            [r["id"] for r in plan["ready"]] == ["P2.T4"],
            str(plan),
        )

        # -- 8. the record ---------------------------------------------------------
        sc.step("The live CLI actually works — a green suite is a different claim")
        r = subprocess.run(
            ["python3", "-m", "taskmetrics.cli", "1h30m", "45m"],
            cwd=str(sc.repo),
            capture_output=True,
            text=True,
            timeout=120,
        )
        sc.check("the merged CLI runs end to end", r.returncode == 0, r.stderr[:300])
        sc.check("and computes the right answer", "total  8100s" in r.stdout, r.stdout)

        sc.step("The board, the log, and the reconstruction all agree")
        board, _ = alpha.tool("ddflow_board")
        sc.check(
            "the board shows P1 fully done",
            "3/3 tasks" in board or "4/4 tasks" in board,
            board[:600],
        )
        doctor, dcode = alpha.tool("ddflow_doctor")
        sc.check("doctor reports a healthy log", dcode == 0, doctor[-400:])
        log = "\n".join(p.read_text() for p in (sc.repo / ".ddflow" / "events").glob("*.jsonl"))
        sc.check(
            "the committed log carries NO absolute paths — it is portable to "
            "another checkout, a container, or a teammate",
            '"worktree":"/' not in log.replace(" ", ""),
        )
        sc.check(
            "every agent wrote its own shard, so two agents never conflict",
            len(list((sc.repo / ".ddflow" / "events").glob("*.jsonl"))) >= 2,
            str([p.name for p in (sc.repo / ".ddflow" / "events").glob("*")]),
        )

        sc.step("Nothing looped, and the work done is accounted for")
        loops, lcode = alpha.tool("ddflow_loops")
        sc.check(
            "a healthy project reports NO loops (exit 2 = nothing to report)",
            lcode == 2,
            loops[:300],
        )
        prog = alpha.jtool("ddflow_progress")
        by_item = {r["item"]: r for r in prog}
        sc.check(
            "every completed task records exactly one attempt and one commit",
            all(
                by_item[t]["attempts"] == 1 and by_item[t]["commits"] == 1
                for t in ("P1.T1", "P1.T2", "P1.T3")
            ),
            json.dumps([by_item[t] for t in ("P1.T1", "P1.T2", "P1.T3")]),
        )
        sc.check(
            "the two agents are recorded as the holders",
            by_item["P1.T1"]["holders"] == ["alpha"] and by_item["P1.T2"]["holders"] == ["beta"],
            json.dumps([by_item["P1.T1"], by_item["P1.T2"]]),
        )
        sc.check(
            "held time is measured to COMPLETION, not to now",
            all(0 < by_item[t]["held_seconds"] < 3600 for t in ("P1.T1", "P1.T2")),
            json.dumps({t: by_item[t]["held_seconds"] for t in ("P1.T1", "P1.T2")}),
        )

        sc.step("A deliberately circular plan is caught before anyone works it")
        alpha.tool("ddflow_phase_add", id="PX", title="circular")
        alpha.tool(
            "ddflow_task_add",
            id="X.A",
            title="ring member X.A",
            phase="PX",
            needs="X.C",
            allow_unknown_needs=True,
            globs="x/a",
        )
        alpha.tool(
            "ddflow_task_add",
            id="X.B",
            title="ring member X.B",
            phase="PX",
            needs="X.A",
            globs="x/b",
        )
        alpha.tool(
            "ddflow_task_add",
            id="X.C",
            title="ring member X.C",
            phase="PX",
            needs="X.B",
            globs="x/c",
        )
        loops, lcode = alpha.tool("ddflow_loops")
        # `jtool`: `loops` exits 1 when it finds something, so its reason is a second
        # content block and the joined text is not JSON.
        found = alpha.jtool("ddflow_loops")
        cyc = [f for f in found if f["kind"] == "dependency_cycle"]
        sc.check("the cycle is detected", cyc, loops[:300])
        sc.check(
            "and is BLOCKING — nothing in the ring can ever start",
            cyc[0]["severity"] == "block",
            json.dumps(cyc[0]),
        )
        sc.check(
            "the finding names the ring so it can be broken",
            "->" in cyc[0]["detail"],
            cyc[0]["detail"][:200],
        )
        nxt = alpha.jtool("ddflow_next", phase="PX")
        sc.check(
            "and the scheduler offers none of the ring",
            not nxt["ready"] and len(nxt["cycles"]) == 1,
            json.dumps(nxt)[:300],
        )
        for t in ("X.A", "X.B", "X.C"):
            alpha.tool("ddflow_remove", id=t, reason="circular plan, rewritten")
        alpha.tool("ddflow_remove", id="PX", reason="circular plan, rewritten")

        sc.step("The whole project reconstructs from the log alone")
        _, _ = alpha.tool("ddflow_board")
        replay = subprocess.run(
            ["python3", "-m", "ddflow", "--repo", str(sc.repo), "replay"],
            capture_output=True,
            text=True,
            timeout=300,
            env={**__import__("os").environ, "PYTHONPATH": str(ROOT)},
        )
        sc.check("replay produces the reconstruction brief", replay.returncode == 0)
        for fragment in ("P1.T1", "P1.T3", "Duration parsing", "Reporting"):
            sc.check(f"it carries {fragment!r}", fragment in replay.stdout, replay.stdout[:300])
    finally:
        alpha.close()
        beta.close()
