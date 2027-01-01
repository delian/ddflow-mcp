"""`ddflow away`, declared once: the operator's window in which agents may do named things without
asking (AWY-window). One action on the existing `ddflow_session` family, no new tool."""

from __future__ import annotations

from ..registry import Command, Param, by_tool
from ..tools._common import _api

_VERBS = ("status", "plan", "open", "end")


def _call(repo, a, agent):
    return _api().run_away(
        repo,
        a.get("action") or "status",
        start=a.get("from") or "",
        until=a.get("until") or "",
        length=a.get("for") or "",
        days=a.get("days") or "",
        profile=a.get("profile") or "",
        approval=a.get("approval") or "",
        why=a.get("why") or "",
        agent=agent,
    )


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("away",),
        summary="an away window: what agents may do without asking while you are away; plan, open, end, status",
        tool="ddflow_away",
        family="ddflow_session",
        action="away",
        wire_shape=(["away"], {}),
        tier="all",
        help_group="Doing the work",
        description="Let agents act unasked while the operator is away: plan, open, end it.",
        call=_call,
        payload=("id", "open", "plan", "question", "uses", "text"),
        render=lambda out, _args: out.data.get("text") or out.reason,
        params=(
            Param(
                "action",
                help="Step.",
                cli_help="status (default); plan: what it would allow, writes nothing; open: ask the operator, "
                "or with --approval ID open it; end: end it and its coming nights",
                positional=True,
                nargs="?",
                choices=_VERBS,
                default="status",
            ),
            Param(
                "from",
                metavar="HH:MM",
                help="HH:MM",
                cli_help="when it starts, in your time zone (default: now)",
                default="",
                listed_in_family=False,
            ),
            Param(
                "until",
                metavar="HH:MM",
                help="HH:MM",
                cli_help="when it ends, in your time zone",
                default="",
                listed_in_family=False,
            ),
            Param(
                "for",
                metavar="8h",
                help="8h",
                cli_help="how long it lasts, instead of --until",
                default="",
                listed_in_family=False,
            ),
            Param(
                "days",
                help="daily|mon",
                cli_help="repeat it: daily, or mon,tue,fri (needs --from and --until); once: no repeat",
                default="",
                listed_in_family=False,
            ),
            Param(
                "profile",
                help="Rules.",
                cli_help="conservative or standard (default [away].profile)",
                default="",
                listed_in_family=False,
            ),
            Param(
                "approval",
                help="Ask id.",
                cli_help="open: the id of the question the operator answered",
                default="",
                listed_in_family=False,
            ),
            Param(
                "why",
                help="Why.",
                cli_help="end: why, for the record",
                default="",
                listed_in_family=False,
            ),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
