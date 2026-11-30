"""The `paths` command: the workflow-path variants (WP-path-variants).

One declaration for the CLI and the MCP entry. The `metrics` view `paths` renders the burst
view; :mod:`..services.metrics.path_variants` is the variant lens (directly-follows, top
variants, overlap, superseded passes, out-of-order) this command renders. Read-only."""

from __future__ import annotations

from ...views.output_caps import from_args as _cap
from ...views.output_caps import paths_token
from ..registry import Command, Param, by_tool
from ..tools._common import _api
from .capflags import capped


def _paths_call(repo, a, agent):
    """The filtered variants answer, bounded by the shared CLI/MCP output caps."""
    match = a.get("match", "") or ""
    out = _api().run_metrics(repo, view="variants", match=match, agent=agent)
    # Declared optional fields must exist even before a cut, or an exit-2 response would
    # look schema-padded and the MCP refusal projection would expose API-only fields.
    out.data.setdefault("truncated", None)
    out.data.setdefault("next", None)
    return _cap(
        repo,
        out,
        paths_token(match, a.get("limit")),
        a,
        refresh_text=_api().variants_text,
    )


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("paths",),
        summary="workflow-path variants: directly-follows, top variants, burst overlap, superseded passes, out-of-order",
        tool="ddflow_paths",
        family="ddflow_view",
        action="paths",
        wire_shape=(["paths"], {}),
        tier="all",
        help_group="view",
        description="The workflow-path variant lens over the event log: the directly-follows gate graph with median gaps, the top ordered gate sequences, the burst overlap (union vs sum), passes superseded by a later tree change, and gates run out of the canonical order.",
        call=_paths_call,
        payload=(
            "now",
            "match",
            "metrics",
            "text",
            "truncated",
            "next",
        ),
        render=lambda out, a: out.data["text"],
        params=(
            Param(
                "match",
                help="Only items whose id contains this text (case-insensitive).",
                cli_help="only items whose id contains this text (case-insensitive)",
                default="",
            ),
            Param(
                "limit",
                type="integer",
                help="Rows per table (default [output].max_rows; 0 = all).",
                cli_help="rows per table (default [output].max_rows; 0 = all)",
                default=None,
            ),
            *capped(True),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
