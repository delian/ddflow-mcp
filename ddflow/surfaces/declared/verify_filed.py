"""`ddflow verify-filed`, declared once: read what a report says was filed back from the state.

An action of the `doctor` family on the MCP side (no tool of its own in the default list),
a verb of its own on the command line. Rule r-never-trust-reports."""

from __future__ import annotations

from ..registry import Command, Param
from ..tools._common import _api


def _call(repo, a, agent):
    ids = a.get("ids") or []
    tag = a.get("tag") or []
    return _api().verify_filed_check(
        repo,
        ids=[ids] if isinstance(ids, str) else list(ids),
        manifest=a.get("manifest", "") or "",
        kind=a.get("kind", "") or "",
        phase=a.get("phase", "") or "",
        tags=[tag] if isinstance(tag, str) else list(tag),
        agent=agent,
    )


def _text(out, a) -> str:
    return out.data.get("text", "")


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("verify-filed",),
        summary="check what a report says was filed: ids or a manifest (kind, phase, needs, tags) against the state; OK, MISSING or WRONG each",
        tool="ddflow_verify_filed",
        via=("ddflow_verify_filed",),
        tier="all",
        family="ddflow_doctor",
        action="verify_filed",
        description=(
            "Read back records a report claims were filed. Give ids, or a TOML/JSON manifest "
            "of expected records (id, kind, phase, needs, tags incl. wave:N). Each is OK, "
            "MISSING or WRONG with the field, expected and found. Exit 0 all OK, 1 some "
            "missing or wrong, 2 could not run, 3 refused."
        ),
        call=_call,
        payload=("counts", "records", "text"),
        render=_text,
        params=(
            Param(
                "ids",
                help="Record ids that must exist (comma separated in one string, or a list).",
                cli_help="record ids that must exist",
                positional=True,
                nargs="*",
                default=[],
            ),
            Param(
                "manifest",
                help="Path of a TOML or JSON manifest of expected records.",
                cli_help="a TOML or JSON file of expected records ([defaults] and [[record]])",
                default="",
            ),
            Param("kind", help="With ids: the kind each must be.", default=""),
            Param("phase", help="With ids: the phase each must be under.", default=""),
            Param(
                "tag",
                help="With ids: a tag each must carry (repeatable).",
                cli_help="with ids: a tag each must carry (repeatable)",
                repeat=True,
            ),
        ),
    ),
)
