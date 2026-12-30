"""The `[test]` section: what `ddflow tests --run` runs and how much of its result is shown.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: When `ddflow tests --run` may run the whole configured command.
WHOLE_SUITE = ("when-unselectable", "allow", "refuse")


@declare("test")
@dataclass
class TestRunCfg:
    """`ddflow tests --run`, `--failed` and `--show`. The answer a model reads is trimmed by
    these; the stored run keeps every failing id and the whole output."""

    __test__ = False  # a config class, not a pytest one

    command: str = knob(
        "",
        doc="The command `ddflow tests --run` runs. Empty (default): the unit_tests gate's (`[gate.unit_tests].command`). Use it where the everyday test run differs from the gate's.",
    )
    whole_suite: str = knob(
        "when-unselectable",
        choices=WHOLE_SUITE,
        strictest=("refuse", "an unknown value runs no whole suite"),
        doc="When `ddflow tests --run` may run the whole command instead of the tests the change reaches. 'when-unselectable' (default): only where ddflow cannot select for this stack (a runner other than pytest, or git cannot say what changed); a change that reaches too much to select is refused. 'allow': also then. 'refuse': never.",
    )
    max_failures: int = knob(
        20,
        doc="Failing tests named in one answer; the rest are counted and `--show` prints them. 0 names none.",
        check=int_at_least(0),
    )
    line_chars: int = knob(
        200,
        doc="Characters of one line of an answer; a longer reason is cut.",
        check=int_at_least(20),
    )
    tail_lines: int = knob(
        30,
        doc="Last lines of output shown when a failing run names no test.",
        check=int_at_least(0),
    )
    max_chars: int = knob(
        4000,
        doc="Characters of one answer (about 1000 tokens of English). A rerun of failures and `--show` may use four times this.",
        check=int_at_least(500),
    )
    keep_runs: int = knob(
        10,
        doc="Stored runs kept per item or tree, under `.ddflow/local/testruns/`.",
        check=int_at_least(1),
    )
    timeout_s: int = knob(
        0,
        doc="Seconds one `ddflow tests --run` may take. 0 (default): the unit_tests gate's limit.",
        check=int_at_least(0),
    )
    rerun_max: int = knob(
        100,
        doc="Most failing test ids `--failed` puts on one command line.",
        check=int_at_least(1),
    )
    detach_after_s: int = knob(
        60,
        doc="Seconds `ddflow tests --run` and `--failed` wait for the run before they answer 'still running' with a run id, the run going on detached (`ddflow tests --show RUN` has the result). It keeps a long run within an agent's and an MCP client's call limit. 0 never detaches: the call takes as long as the run.",
        check=int_at_least(0),
    )
    advise: bool = knob(
        True,
        doc="Whether a subagent's launch brief tells it to run tests with `ddflow tests --run` and `--failed` rather than the runner directly. Advice, never enforced. false: the brief names only the selection.",
    )
    detach_grace_s: int = knob(
        120,
        doc="Seconds past its own time limit before a detached run with no result is given up as 'could not run' (its process may be gone and its pid reused).",
        check=int_at_least(0),
    )
