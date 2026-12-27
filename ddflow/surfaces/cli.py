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
import os
import sys
from pathlib import Path

from ..api import cap_blas_threads, deleted_cwd
from ..api import items as A_ITEMS
from ..api import loops as _loops
from ..api import progress as _progress
from ..api import surf_setup as SS
from ..api.cmdlog import cmdlog, repo_root
from ..api.controllers import scope_of as controller_scope_of
from ..api.guard_launch import guard_foreign_launch
from ..api.identity import note_approval_route
from ..api.refs import provide_upgrade_vocabulary
from ..api.tmp_scope import scope_of as tmp_scope_of
from ..api.waves_auto import scope_of
from ..config_sections._layers import tolerating_conflicts
from ..core import clock
from ..core import progress as PR
from ..core.model import fold
from ..core.outcome import EXIT_NAMES, INTERRUPTED, exit_for
from ..core.redact import PRIVATE_LEFT_OUT, noting_private
from . import oneshot
from .cli_commands import cmd_approve, cmd_item_update, cmd_loops, cmd_progress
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
from .exemptions import COVERING_TOOLS, ROUTED_PATHS
from .parsers import REGISTER_ORDER
from .parsers._common import GLOBS_HELP, _Globs, _positive_int
from .registry import (
    Notices,
    SuggestingParser,
    command_for_path,
    parsed_path,
    used_aliases,
)
from .render import (
    emit_json,
    refusal_body,
    remembered_streams,
    reset_command,
    set_command,
)
from .tools import TOOLS, families
from .update_message import update_message
from .vocabulary import provide


def cmd_mcp(a, c: Ctx) -> int:
    from ..surfaces.mcp import serve  # deferred: the MCP engine loads only for `ddflow mcp`

    # The caller's own start (--repo, DDFLOW_REPO or cwd), as ddflow-mcp passes it: without it every
    # called_from-aware tool treats the caller as standing in the primary (Bc1fe69741f).
    serve(c.repo, called_from=c._start)
    return OK


class _PrintVersion(argparse.Action):
    """`ddflow --version`. Reads `SERVER_INFO`, what the server reports at handshake; it is
    built from `ddflow.__version__`, the one declared version, so the two cannot differ."""

    def __call__(self, parser, namespace, values, option_string=None):
        from .mcp import SERVER_INFO  # deferred: only `--version` needs the engine

        print(f"ddflow {SERVER_INFO['version']}")
        parser.exit()


def _accept_global_options_anywhere(root: argparse.ArgumentParser) -> None:
    """`--repo`, `--agent` and `--json` after the subcommand as well as before it.

    They lived on the root parser only, so `ddflow brief --agent X` failed "unrecognized
    arguments" while `ddflow --agent X brief` worked -- and agents append flags, told by
    every driver to "pass --agent on every call" without being told where (B9811d8617c).
    Copied onto every subparser, nested ones included, with `default=SUPPRESS`: given
    after the subcommand it sets the same attribute (and wins over one given before),
    and absent there it leaves the root's value alone instead of resetting it.
    """
    # Derived from the root, so a global option added there later is accepted after the
    # subcommand too, instead of drifting from a second hand-kept list.
    mirrored = []
    for action in root._actions:
        if not action.option_strings or isinstance(
            action, (argparse._HelpAction, argparse._SubParsersAction, _PrintVersion)
        ):
            continue
        kwargs: dict = {"dest": action.dest, "default": argparse.SUPPRESS}
        if isinstance(action, argparse._StoreTrueAction):
            kwargs["action"] = "store_true"
        elif type(action) is not argparse._StoreAction:
            raise TypeError(f"global option {action.option_strings} cannot be mirrored")
        mirrored.append((action.option_strings, kwargs))
    seen: set[int] = set()

    def walk(parser: argparse.ArgumentParser) -> None:
        for action in parser._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for sub in action.choices.values():
                if id(sub) in seen:  # an alias is the same parser under another name
                    continue
                seen.add(id(sub))
                for flags, kwargs in mirrored:
                    if not set(flags) & set(sub._option_string_actions):
                        sub.add_argument(*flags, help=argparse.SUPPRESS, **kwargs)
                walk(sub)

    walk(root)


def build_parser() -> argparse.ArgumentParser:
    """The root parser and its global options; each command group's subcommands come from
    its own module in `surfaces/parsers/`, registered in `ddflow --help` order. The global
    options are then copied onto every subparser (`_accept_global_options_anywhere`)."""
    p = SuggestingParser(
        prog="ddflow",
        description="A portable work-queue kernel for AI coding agents. "
        "The event log is the source of truth; everything else is derived.",
    )
    p.add_argument(
        "--repo", help="repository root (default: cwd, resolved to the primary checkout)"
    )
    p.add_argument("--agent", help="agent identity (default: host-pid). Shards the log.")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument(
        "--allow-older-version",
        action="store_true",
        dest="allow_older",
        help="let THIS session write although this ddflow is older than the one that last "
        "worked on the log (the skew guard); needs --reason, is recorded, and only the "
        "operator's insistence justifies it",
    )
    p.add_argument(
        "--reason",
        dest="skew_reason",
        default="",
        help="with --allow-older-version: why (a command's own --reason is used if it has one)",
    )
    # There was no such flag at all, and CI's build step -- `python -m ddflow --version`
    # against the built wheel -- failed with "the following arguments are required: cmd".
    # An Action rather than argparse's `version=` string: it runs, and exits, before the
    # required subcommand is checked, and it imports the version only when asked -- the
    # parser is built on every invocation and must not drag the MCP module in.
    p.add_argument("--version", action=_PrintVersion, nargs=0, help="print the version and exit")
    s = p.add_subparsers(dest="cmd", required=True)

    for register in REGISTER_ORDER:
        register(s)
    _accept_global_options_anywhere(p)
    return p


#: The aliases this process has already said are deprecated (one CLI process is one session).
_NOTICES = Notices()


# What the stale-reference scan (`doctor`) checks names against: this parser, every tool.
provide(parser=build_parser, tools=families.named_tools(TOOLS))
provide_upgrade_vocabulary(build_parser, TOOLS)  # what `upgrade` rewrites names against


#: The commands that still run over a conflicted config layer: the one that reports it and
#: the one that explains what to do (B6b8d1f7a0f). The rest refuse with `ConfigConflict`.
CONFLICT_SAFE = {("doctor",), ("help",)}


def _cli_vocabulary(parser: argparse.ArgumentParser) -> tuple[set[str], set[str]]:
    """The CLI's verb words and flag names, for `cmdlog`'s argv shape (`redact_argv` keeps
    exactly those and placeholders everything else). Walked from the parser tree once."""
    verbs: set[str] = set()
    flags: set[str] = set()
    seen: set[int] = set()
    stack = [parser]
    while stack:
        p = stack.pop()
        if id(p) in seen:
            continue
        seen.add(id(p))
        for action in p._actions:
            # A no-value switch (`--json`, `-h`, a store_true flag) never consumes the next
            # token, so it is NOT offered to `redact_argv` as a "kept flag", which would read
            # the word after it as its `<value>` and hide the verb it swallowed.
            if action.nargs != 0:
                flags.update(action.option_strings)
            if isinstance(getattr(action, "choices", None), dict):  # a _SubParsersAction
                verbs.update(action.choices)
                stack.extend(action.choices.values())
    return verbs, flags


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. A reader that stops reading (`ddflow list task | head -1`) is normal
    shell use: it ends quietly with `PIPE_CLOSED`, not with a traceback (B9834dabc40)."""
    cap_blas_threads()
    # read off the command line, before any config is loaded: an EMPTY value or a shortened
    # spelling (`--appro=`) is the flag all the same
    typed = sys.argv[1:] if argv is None else argv
    words = (word.split("=", 1)[0] for word in typed)
    note_approval_route(any(len(w) > len("--a") and "--approval".startswith(w) for w in words))
    try:
        return run_quietly(_main, argv)
    finally:
        note_approval_route(False)  # `--approval` marks its own command only


def _guard_foreign_launch() -> int:
    """Refuse to run when this process imported ddflow from a foreign lane's worktree.

    Delegates to ``ddflow.api`` (surfaces reach infra/services only through api); the
    guard itself lives in ``ddflow/api/guard_launch.py``.
    """
    return guard_foreign_launch()


def _named_project(args: argparse.Namespace) -> str:
    """The project the caller named with `--repo` or DDFLOW_REPO, "" for none."""
    return getattr(args, "repo", None) or os.environ.get("DDFLOW_REPO") or ""


def _parsed(
    parser: argparse.ArgumentParser, argv: list[str] | None, typed: list[str]
) -> argparse.Namespace:
    try:
        return parser.parse_args(argv)
    except SystemExit as exc:
        # argparse's error() exits 2 on a bad command line (usage to stderr, no body) before
        # `remembered_streams` runs (B831b6afddc); --help/--version exit 0 with their own output.
        if exc.code == NOTHING and "--json" in typed:
            emit_json(refusal_body(NOTHING, "usage error", EXIT_NAMES.get(NOTHING, "failed")))
        raise


def _from_deleted_cwd(argv: list[str] | None) -> int:
    """Settle a working directory that is gone (`api.deleted_cwd`): OK to go on, else the refusal."""
    args = _parsed(build_parser(), argv, list(sys.argv[1:] if argv is None else argv))
    why = deleted_cwd.leave(_named_project(args))
    if not why:
        return OK
    print(f"ddflow: {why}", file=sys.stderr)
    if getattr(args, "json", False):
        emit_json(refusal_body(NOTHING, why, EXIT_NAMES.get(NOTHING, "failed")))
    return NOTHING


def _main(argv: list[str] | None = None) -> int:
    # Before anything else: the guard below and half the commands ask for the working directory.
    if deleted_cwd.gone() and (code := _from_deleted_cwd(argv)) != OK:
        return code
    guarded = _guard_foreign_launch()
    if guarded != OK:
        return guarded
    parser = build_parser()
    typed = list(sys.argv[1:] if argv is None else argv)
    verbs, flags = _cli_vocabulary(parser)
    args = _parsed(parser, argv, typed)
    # What was typed, for the commands a refusal tells the caller to run instead.
    args._argv = typed
    # An old command, group or flag name still works (D-compat): said once, on stderr, so
    # `--json` output stays parseable.
    for alias in _NOTICES.fresh(used_aliases(parser, args, args._argv)):
        print(f"ddflow: {alias.notice()}", file=sys.stderr)
    # The schema every object body of this run is tagged with (D-compat-json-views).
    tagged = set_command(
        command_for_path(parsed_path(args), ROUTED_PATHS, COVERING_TOOLS, args),
        _named_project(args) or Path.cwd(),
    )
    with remembered_streams() as (out, said), noting_private() as left_out:
        try:
            code = _run(args)
        except BaseException as exc:
            # One table with MCP (`exit_for`, B5f3a650c40): a refusal says only its message
            # (the remedy), an error names its kind, and anything else is a bug -- re-raised.
            code = exit_for(exc)
            if code is None:
                reset_command(tagged)
                raise
            if code != INTERRUPTED:
                print(
                    str(exc) if code == REFUSED else f"{type(exc).__name__}: {exc}", file=sys.stderr
                )
        # --json is a body on every exit path: a run that ended in a refusal, an error or
        # nothing to do without printing one still answers the reason (Bac9d773a44).
        if getattr(args, "json", False) and code != 0 and not out.wrote:
            emit_json(refusal_body(code, said.text, EXIT_NAMES.get(code, "failed")))
        if left_out:  # a write stripped a `<private>` span and the command did not say so
            print(f"ddflow: {PRIVATE_LEFT_OUT}", file=sys.stderr)
        _remember_command(args, typed, code, said.text, verbs, flags)
        reset_command(tagged)
        return code


def _remember_command(
    args: argparse.Namespace,
    typed: list[str],
    code: int,
    said: str,
    verbs: set[str],
    flags: set[str],
) -> None:
    """DX-command-log: record this command (argv shape + exit code + stderr tail) in the
    git-ignored .ddflow/local/cmdlog.jsonl, so a repro bundle can list the last N."""
    try:
        root = repo_root(
            Path(getattr(args, "repo", None) or os.environ.get("DDFLOW_REPO") or Path.cwd())
        )
    except Exception:
        try:
            root = repo_root(Path.cwd())
        except Exception:
            # Neither the target nor the current directory is a git repository: there is no
            # repo-local command log to append to, and writing one would leave a stray
            # `.ddflow/` behind in a plain directory (Bd7c147dfb9).
            return
    if not (root / ".ddflow").is_dir():
        # An unadopted repository: a read-only command must leave no `.ddflow/` behind.
        return
    try:
        cmdlog.record(
            root, getattr(args, "agent", "") or "", typed, code, said, verbs=verbs, flags=flags
        )
    except Exception:  # the log is best-effort; it must not change the command's exit code
        pass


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
    # both only after a command that wrote.
    with tmp_scope_of(ctx), scope_of(ctx, getattr(args, "cmd", "")), controller_scope_of(ctx):
        with tolerating_conflicts(parsed_path(args) in CONFLICT_SAFE):
            return int(args.fn(args, ctx))


if __name__ == "__main__":
    raise SystemExit(main())
