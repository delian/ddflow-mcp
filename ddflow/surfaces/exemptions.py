"""What each command deliberately does NOT do on the other surface, as declared fields.

`tests/test_mcp_parity.py` used to hold these as six dicts (`NOT_EXPOSED`, `ALIASES`,
`LEAF_NOT_EXPOSED`, `LEAF_VIA`, `FLAG_EXEMPTIONS`, `PROSE_TOOLS`) beside the code they
excuse. They are fields of the command registry now (D-unify, B-uni-cmd-core): a `Command`
carries ``reason`` (why it has no MCP tool of its own), ``via`` (the tool, and the argument
value, that serves it), ``flag_exempt`` (CLI flags its tool omits) and ``prose_reason`` (why
its body is text). The parity test DERIVES its tables from `DECLARATIONS` -- these, and the
commands that moved onto the registry (`surfaces/declared/`, `commands/viewers_*`) with their
own -- so an exemption is declared once, beside a Command.

Each entry carries its reason; the ratchet is that the list may only shrink.
"""

from __future__ import annotations

from .commands import viewers_lists as _lists
from .commands import viewers_search as _search
from .commands import viewers_sessions as _sessions
from .declared import all_commands
from .registry import (
    Command,
    covering_tools,
    declared_words,
    exempt_paths,
    flag_exemptions,
    prose_reasons,
    routed_paths,
)

#: The leaves of `ddflow schedule` (and of its alias `jobs`): CLI-only until the job-authoring
#: work (B-sched-author) gives them ONE action on an existing MCP family. No new always-listed
#: tool (r-feature-four-ways, the tools-list budget); `ddflow_view action=cadence` serves the due
#: passes meanwhile.
_SCHEDULE_LEAVES = (
    ("list",),
    ("show",),
    ("search",),
    ("due",),
    ("tick",),
    ("preview",),
    ("trigger", "list"),
    ("trigger", "show"),
    ("trigger", "evaluate"),
)
_SCHEDULE_REASON = (
    "read verb of the schedule command, CLI-only until B-sched-author adds ONE action on an "
    "existing MCP family (no new always-listed tool); `jobs` is the alias of `schedule`"
)

#: Declarations about commands whose two surfaces differ on purpose. A tool-only entry
#: (`path=()`) says something about an MCP tool whose CLI twin is declared elsewhere.
EXEMPTIONS: tuple[Command, ...] = (
    Command(
        path=("mcp",),
        reason="starts the MCP server itself; exposing it over MCP would be recursive",
    ),
    Command(
        path=("chore",),
        reason="CLI-only by design (D-chore-class): `commit` is a ceremony an agent runs from its "
        "shell, `approve` a person's act; neither is worth tools/list bytes",
    ),
    Command(
        path=("completion",),
        reason="edits the person's own shell startup file (consent: `install --yes`) and prints a "
        "script for their shell; an MCP tool has no shell to activate it in",
    ),
    Command(
        path=("grant",),
        reason="a person's act (DX-operator-grants-recorded): `grant add` is refused under any "
        "agent identity like `approve`, so no tool carries it; `list` goes with it",
    ),
    Command(
        path=("tokens",),
        reason="a person's act (P-remote.auth): a minted secret must not enter an agent's context, "
        "so no tool carries `redeem`, `rotate` or `revoke`; `list` goes with them",
    ),
    Command(
        path=("approvals",),
        reason="a person's act (P-remote-approvals): `approve`, `deny` and `revoke` are refused under "
        "any agent identity, so no tool carries them; an agent asks through its refusals and "
        "`request`, and reads with `list`/`show` (a ddflow_session action later, RA-mcp)",
    ),
    *(Command(path=(word,), reason=_SCHEDULE_REASON) for word in ("schedule", "jobs")),
    *(
        Command(path=(word, *leaf), reason=_SCHEDULE_REASON)
        for word in ("schedule", "jobs")
        for leaf in _SCHEDULE_LEAVES
    ),
    Command(
        path=("plan",),
        reason="its only command, `plan check`, is CLI-only: a pre-filing convenience on a document",
    ),
    Command(
        path=(),
        tool="ddflow_list",
        flag_exempt={
            "--kind": "carried by `sources`: `kind` selects the viewer",
            "--exact": "carried by `mode`=exact",
            "--regex": "carried by `mode`=regex",
        },
    ),
    Command(
        path=(),
        tool="ddflow_identify",
        flag_exempt={
            "--alias": "a shell-side declaration; the MCP connection declares its own name with ddflow_identify",
            "--item": "only meaningful with --alias",
        },
    ),
)

#: Every declaration about the two surfaces' differences: these, and those a migrated command
#: carries itself (D-unify 4: a command moved onto the registry moves its exemption with it).
DECLARATIONS: tuple[Command, ...] = (
    *EXEMPTIONS,
    *all_commands(),
    *_lists.COMMANDS,
    *_sessions.COMMANDS,
    _search.COMMAND,
)

#: The tables `tests/test_mcp_parity.py` checks the surfaces against, derived once.
EXEMPT_PATHS = exempt_paths(DECLARATIONS)
ROUTED_PATHS = routed_paths(DECLARATIONS)
COVERING_TOOLS = covering_tools(DECLARATIONS)
EXEMPT_WORDS = declared_words(DECLARATIONS)
FLAG_EXEMPT = flag_exemptions(DECLARATIONS)
PROSE_REASONS = prose_reasons(DECLARATIONS)
