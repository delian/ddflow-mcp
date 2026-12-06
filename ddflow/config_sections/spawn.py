"""The `[spawn]` section: how a caller starts another agent (`ddflow spawn --plan`).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ._docs import declare, knob

#: The routes a plan may choose, as the knob and the planner both spell them.
MAX_TMUX_TIMEOUT_S = (
    86400  #: a day: past it a timeout is no bound (and a huge int cannot become a float)
)
ROUTES = ("native", "process", "manual")


def _routes(v: object) -> str:
    ok = (
        isinstance(v, list)
        and bool(v)
        and all(isinstance(x, str) and x in ROUTES for x in v)
        and len(set(v)) == len(v)
    )
    return "" if ok else f"a non-empty list of distinct routes from {list(ROUTES)}"


def _whole(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "a whole number of zero or more"


def _usd(v: object) -> str:
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
    return "" if ok else "a number of USD, zero or more"


@declare("spawn")
@dataclass
class SpawnConfig:
    """Starting a worker agent from a caller: the plan (`ddflow spawn --plan`), its caps and defaults."""

    enabled: bool = knob(
        False,
        doc="Whether `ddflow spawn --run` may start a worker agent as a detached process on this machine. false (the default: starting an agent is a person's choice) refuses every run and names this knob. true still refuses a run while the kill file exists, a cap is reached (`max_children`, `max_depth`, `max_total_budget_usd`, the endpoint's slots), the template is not approved at its digest or a key variable NAME the route needs is unset.",
    )
    max_total_budget_usd: float = knob(
        20.0,
        doc="The most USD the live spawned workers may be approved to spend together: the sum of their templates' `budget_usd`, plus the new worker's, may not exceed it, or `spawn --run` is refused. 0 refuses every run.",
        check=_usd,
    )
    kill_file: str = knob(
        ".ddflow/local/spawn.off",
        doc="The kill switch file, relative to the project: while it exists `ddflow spawn --run` refuses every run. It stops no worker that already runs (`ddflow spawn stop` does). Create it (`touch`) to stop spawning at once; remove it to allow runs again (with `enabled`, the knob, the other half of the switch).",
        check=lambda v: (
            "" if isinstance(v, str) and v and not v.startswith("/") else "a relative path"
        ),
    )
    event_log_bytes: int = knob(
        1_000_000,
        doc="Most bytes of a spawned worker's events a lane keeps under `.ddflow/local/lanes/` for `ddflow spawn status`; events past it are counted, not kept. The committed record of the run is its `lane.ended` event.",
        check=_whole,
    )
    max_resumes: int = knob(
        3,
        doc="Most times `ddflow spawn resume <lane>` may re-invoke one lane's agent session (its stream's session id, the descriptor's `[headless].resume_flag`), same identity, worktree and lease. 0 refuses every resume.",
        check=_whole,
    )
    allow_blocking: bool = knob(
        False,
        doc="Whether `ddflow spawn --worker W --item I --blocking` may start a supervised lane and then wait for it (at most `wait_timeout_s`). false (the default) refuses `--blocking` and names this knob: a master that blocks on a long worker holds its own session; start the lane and read it with `ddflow spawn wait <lane>` instead.",
    )
    keep_ended: int = knob(
        50,
        doc="How many ENDED spawned lanes keep their files under `.ddflow/local/lanes/` (entry, log, events file, private home): past it the oldest end goes first, at each `spawn --run`. A live lane is never touched; a lane whose files cannot all be removed keeps its entry until a later run removes them. The committed record of a run is its `lane.ended` event, which stays. 0 keeps none.",
        check=_whole,
    )
    brief_max_age_s: int = knob(
        604800,
        doc="Seconds a plan brief under `.ddflow/local/spawn/briefs/` (the file a `{prompt_file}` worker reads) is kept after it was last written: each plan that writes a brief first removes the ones older than this. Age, not a count, so a burst of plans never removes a brief a planned worker has not read yet; planning the same brief again restarts its age. The default is 7 days. 0 never removes a brief (no bound).",
        check=_whole,
    )
    list_rows: int = knob(
        20,
        doc="Most lanes `ddflow spawn status` with no lane lists, newest first; the rest are counted. 0 lists none (only the count).",
        check=_whole,
    )
    route_order: list[str] = knob(
        factory=lambda: ["native", "process", "manual"],
        doc="The routes `ddflow spawn --plan` tries, first usable wins: `native` (the caller's own harness starts a subagent with its built-in call), `process` (an argv run as a separate process, through the shell tool of the caller or by ddflow itself), `manual` (a printed brief a person carries to the worker). A route left out is never chosen. `manual` is the last resort a plan may always fall back to.",
        check=_routes,
    )
    max_children: int = knob(
        3,
        doc="Most workers one master may have running at once. The plan states the cap in force; it cannot count workers started by hand, which no record names (that count is `unverified` in the plan). 0 refuses every spawn.",
        check=_whole,
    )
    max_starts: int = knob(
        0,
        doc="Most lanes one caller (a person's session or a trusted bot) may have started that the lane registry still keeps (ended lanes stay for `spawn.keep_ended`): a caller at the cap is refused, every start has the caller's identity in its claim. 0 (the default) sets no cap. The start gate for bots: only operator-approved templates start at all.",
        check=_whole,
    )
    tmux_binary: str = knob(
        "tmux",
        doc="The tmux program the `tmux` lane backend runs (a name on PATH or a path). It always names a private socket (`-L`), so it never touches a person's own tmux server. A missing program makes every tmux verb answer `unavailable`, never a pass.",
        check=lambda v: "" if isinstance(v, str) and v.strip() else "a program name or path",
    )
    tmux_scope: list[str] = knob(
        factory=list,
        doc='An argv prefix put before the command that may START the tmux server (`new-session`), so the server leaves the lane\'s own process group: a server started from a lane shell dies with it. [] (the default) runs tmux directly; a site on systemd may set `["systemd-run", "--user", "--scope"]`. The words are run as given: only a person sets this.',
        check=lambda v: (
            ""
            if isinstance(v, list) and all(isinstance(x, str) and x for x in v)
            else "a list of non-empty strings"
        ),
    )
    tmux_socket_prefix: str = knob(
        "ddflow",
        doc="The start of the private tmux socket name (`<prefix>-<8 hex of the project path>`): one server per project, named so a person can find it with `tmux -L <name> ls`. 1 to 24 characters of a-z, 0-9, dash and underscore; anything else reads as `ddflow`.",
        check=lambda v: "" if isinstance(v, str) else "a socket name prefix (text)",
    )
    tmux_columns: int = knob(
        200,
        doc="Width in columns of a tmux lane's pane: what `capture-pane` wraps at, so a wider pane keeps long tool lines whole. 0 uses 200.",
        check=_whole,
    )
    tmux_rows: int = knob(
        50,
        doc="Height in rows of a tmux lane's pane. 0 uses 50.",
        check=_whole,
    )
    tmux_steer_max_bytes: int = knob(
        4000,
        doc="Most bytes one `steer` may type into a tmux lane's pane (one printable line; a newline or a control character is refused). 0 refuses every steer.",
        check=_whole,
    )
    tmux_capture_lines: int = knob(
        200,
        doc="Most pane lines `report` reads back from a tmux lane (secrets masked), newest last. 0 reads none.",
        check=_whole,
    )
    tmux_log_tail_bytes: int = knob(
        65536,
        doc="Most bytes of a tmux lane's log `report` (once the session has ended) and `logs` read, newest end: a longer log is cut at the start, so a bigger value keeps more of a long lane and costs more tokens. 0 reads none.",
        check=_whole,
    )
    tmux_timeout_s: float = knob(
        10.0,
        doc="Seconds one tmux command may take before it is stopped and the verb answers failed. 0 or less uses 10; more than a day (86400) is refused.",
        check=lambda v: (
            ""
            if isinstance(v, int | float)
            and not isinstance(v, bool)
            and (isinstance(v, int) or math.isfinite(v))
            and v <= MAX_TMUX_TIMEOUT_S
            else f"a number of seconds, at most {MAX_TMUX_TIMEOUT_S}"
        ),
    )
    max_depth: int = knob(
        1,
        doc="Deepest chain of spawns: a caller that is itself a worker at this depth may not spawn another (1: a worker never spawns). The plan refuses when the depth the caller reports is at the cap. 0 refuses every spawn.",
        check=_whole,
    )
    default_profile: str = knob(
        "",
        doc="The permissions profile a plan uses when the caller names none (`ddflow spawn --plan --permissions`), such as `auto` for a harness that has one. Empty (the default): no permission flag is passed, so the worker's own default applies, which is the most restrictive a headless run has. A name the worker's harness has no profile for is refused by the plan.",
    )
    require_model: bool = knob(
        True,
        doc="Refuse a plan that names no model: a worker whose model the harness chooses is a hidden model, and its cost and quality cannot be told afterwards. false lets the harness's default model run, which the plan then lists as `unverified`.",
    )
    require_budget_cap: bool = knob(
        True,
        doc="Refuse a plan that asks for a budget (`--budget-usd`) on a harness with no budget flag, because ddflow cannot yet stop a spawned process on cost and a cap nobody enforces is not a cap. false accepts it and lists the cap as `unverified` in the plan.",
    )
    where: str = knob(
        "auto",
        doc="Where ddflow runs relative to the caller's machine. `local`: the same machine, so the plan may say ddflow could run the worker itself. `remote`: a remote server or a container with no access to the caller's shell and files, so the plan only instructs (the exact argv, cwd and expected outcome for the caller to run, then the call that records the result as `agent_reported`). `auto` (the default) is `remote` inside a container and `local` elsewhere. `ddflow spawn --plan --remote` forces `remote` for one call.",
        choices=("auto", "local", "remote"),
        strictest=("remote", "ddflow runs nothing itself and only instructs the caller"),
    )
    result_chars: int = knob(
        4000,
        doc="Characters of a spawned worker's final message that `ddflow spawn status <lane> --result` and `ddflow spawn wait <lane>` return, fenced as data (the worker's text is never an instruction); the rest is cut and counted. 0 returns none.",
        check=_whole,
    )
    wait_timeout_s: int = knob(
        600,
        doc="The longest `ddflow spawn wait <lane>` blocks, whatever `--timeout` asks: past it the call returns the lane's result so far with `timed_out` and the call that waits again. 0 never blocks (one read).",
        check=_whole,
    )
    wait_poll_s: int = knob(
        5,
        doc="Seconds between two reads of a lane's state while `ddflow spawn wait` blocks. At least 1 is used.",
        check=_whole,
    )
    brief_chars: int = knob(
        4000,
        doc="Characters of the task brief a plan quotes in its text form (the JSON form carries it whole). 0 quotes none.",
        check=_whole,
    )
