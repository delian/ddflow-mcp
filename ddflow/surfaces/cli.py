"""The ddflow command line — the portable surface every agent can drive.

Design commitments, each of which exists so that ANY agent (or a human, or CI) can use
this without special support:

* **Everything is available as a subprocess call.** MCP is an optional convenience
  layer over the same functions, never a requirement. An agent with nothing but a shell
  can run the entire workflow.
* **``--json`` on every read command.** Agents parse; humans read. Offering both from
  one code path stops the two drifting.
* **A uniform exit vocabulary:** ``0`` healthy · ``1`` real failure · ``2`` could not
  run / nothing to do · ``3`` coordination refused. ``2`` is never collapsed into ``0``.
  "Nothing is ready" and "everything is fine" are different facts and an agent that
  cannot tell them apart will invent work.
* **Refusals name the alternative.** A command that says no says what to do instead;
  that is the difference between a blocked agent and a re-ordered one.
"""

# the names imported below are read as `cli.X` by the parsers and tests (tests/test_foreign_worktree_import.py, tests/test_update_edit_parity.py)
# ruff: noqa: F401

from __future__ import annotations

import argparse
import sys
from contextlib import nullcontext

from ..api import cap_blas_threads, deleted_cwd
from ..api import items as A_ITEMS
from ..api import loops as _loops
from ..api import progress as _progress
from ..api import surf_setup as SS
from ..api.controllers import scope_of as controller_scope_of
from ..api.guard_launch import guard_foreign_launch
from ..api.refs import provide_upgrade_vocabulary
from ..api.tmp_scope import scope_of as tmp_scope_of
from ..api.waves_auto import scope_of
from ..config_sections._layers import tolerating_conflicts
from ..core import clock
from ..core import progress as PR
from ..core.model import fold
from . import oneshot
from .cli_commands import cmd_approve, cmd_item_update, cmd_loops, cmd_progress
from .cli_parser import (
    _remember_command,
    answer,
    approval_noted,
    build_parser,
    from_deleted_cwd,
    parse,
)
from .cli_pipe import PIPE_CLOSED, run_quietly
from .commands.hook_run import refused_without_context
from .commands.setup import _hook_stdin
from .context import (
    FAIL,
    NOTHING,
    OK,
    REFUSED,
    Ctx,
    _require_item,
)
from .declared.queue import item_edit
from .parsers._common import GLOBS_HELP, _Globs, _positive_int
from .registry import Notices, parsed_path
from .render import emit_json
from .tools import TOOLS, families
from .update_message import update_message
from .vocabulary import provide


def cmd_mcp(a, c: Ctx) -> int:
    from ..surfaces.mcp import serve  # deferred: the MCP engine loads only for `ddflow mcp`

    # The caller's own start (--repo, DDFLOW_REPO or cwd), as ddflow-mcp passes it: without it every
    # called_from-aware tool treats the caller as standing in the primary (Bc1fe69741f).
    serve(c.repo, called_from=c._start)
    return OK


#: The aliases this process has already said are deprecated (one CLI process is one session).
_NOTICES = Notices()


# What the stale-reference scan (`doctor`) checks names against: this parser, every tool.
provide(parser=build_parser, tools=families.named_tools(TOOLS))
provide_upgrade_vocabulary(build_parser, TOOLS)  # what `upgrade` rewrites names against


#: The commands that still run over a conflicted config layer: the one that reports it and
#: the one that explains what to do (B6b8d1f7a0f). The rest refuse with `ConfigConflict`.
CONFLICT_SAFE = {("doctor",), ("help",)}


def main(argv: list[str] | None = None, *, parser: argparse.ArgumentParser | None = None) -> int:
    """Run the CLI. A reader that stops reading (`ddflow list task | head -1`) is normal
    shell use: it ends quietly with `PIPE_CLOSED`, not with a traceback (B9834dabc40).
    ``parser``: the one `cli_parser.read` built, and checked ``argv`` with, in this process."""
    cap_blas_threads()
    typed = list(sys.argv[1:] if argv is None else argv)
    with approval_noted(typed):
        return run_quietly(lambda args: _main(args) if parser is None else _go(args, parser), argv)


def _guard_foreign_launch() -> int:
    """Refuse to run when this process imported ddflow from a foreign lane's worktree.

    Delegates to ``ddflow.api`` (surfaces reach infra/services only through api); the
    guard itself lives in ``ddflow/api/guard_launch.py``.
    """
    return guard_foreign_launch()


def _main(argv: list[str] | None = None) -> int:
    # Before anything else: the guard below and half the commands ask for the working directory.
    if deleted_cwd.gone() and (code := from_deleted_cwd(argv)) != OK:
        return code
    guarded = _guard_foreign_launch()
    if guarded != OK:
        return guarded
    return _go(argv, build_parser())


def _go(argv: list[str] | None, parser: argparse.ArgumentParser) -> int:
    typed = list(sys.argv[1:] if argv is None else argv)
    return answer(parser, parse(parser, typed, argv), typed, _run, _NOTICES)


def _run(args: argparse.Namespace) -> int:
    oneshot.begin(parsed_path(args), getattr(args, "hook_event", "") or "")
    with tolerating_conflicts(parsed_path(args) in CONFLICT_SAFE):
        try:
            ctx = Ctx(args)
        except Exception as exc:  # a pre-tool refusal needs no context, and must not be lost
            if (code := refused_without_context(args, exc, _hook_stdin)) is not None:
                return code
            raise
    if getattr(args, "allow_older", False):
        reason = getattr(args, "skew_reason", "") or str(getattr(args, "reason", "") or "")
        if ctx.log.override_skew(reason) is None:
            print(
                "ddflow: nothing to override (no skew); --allow-older-version ignored",
                file=sys.stderr,
            )
    # Stamping `wave:N` (`[waves].auto_stamp`) and the controller registry (`[controllers]`),
    # both only after a command that wrote, and in its one load of the log when it has one.
    one_load = ctx.one_load if getattr(args.fn, "one_load", False) else nullcontext
    with (
        one_load(),
        tmp_scope_of(ctx),
        scope_of(ctx, getattr(args, "cmd", "")),
        controller_scope_of(ctx),
    ):
        with tolerating_conflicts(parsed_path(args) in CONFLICT_SAFE):
            return int(args.fn(args, ctx))


if __name__ == "__main__":
    raise SystemExit(main())
