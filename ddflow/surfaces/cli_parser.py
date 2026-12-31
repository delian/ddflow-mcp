"""The command line up to the point where a command acts: the parser, usage errors, `--help`, `help`.

`ddflow --help`, `<command> --help`, a usage error and `ddflow help` end here, in a LIGHT start: without
`cli.py`, without a handler module and without the whole of `ddflow.api` (`core.light_start`,
B31990d1aa8). Every other command line goes on to `cli.main`, which loads all of it first.

`cli.py` uses the same functions, so a command line means the same whichever way it came.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import shlex
import sys
from collections.abc import Callable, Iterator
from importlib import import_module
from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from ..api import deleted_cwd
from ..api.cmdlog import GitError, cmdlog, repo_root
from ..api.guard_launch import guard_foreign_launch
from ..api.identity import note_approval_route, token_presented
from ..api.refusal_notes import at_the_end
from ..api.refusal_notes import keep as keep_refusals
from ..api.refusal_notes import note as note_refusal
from ..api.refusal_notes import reason_in
from ..config import Config
from ..config_sections._layers import tolerating_conflicts
from ..core.outcome import EXIT_NAMES, FAIL, INTERRUPTED, NOTHING, OK, REFUSED, exit_for
from ..core.redact import PRIVATE_LEFT_OUT, noting_private
from .cli_pipe import run_quietly
from .commands.help_page import print_help
from .exemptions import COVERING_TOOLS, ROUTED_PATHS
from .parsers import REGISTER_ORDER
from .registry import Notices, SuggestingParser, command_for_path, parsed_path, used_aliases
from .render import emit_json, refusal_body, remembered_streams, reset_command, set_command


class _PrintVersion(argparse.Action):
    """`ddflow --version`: `ddflow.__version__`, the one declared version, which the server also
    reports at handshake (`SERVER_INFO`)."""

    def __call__(self, parser, namespace, values, option_string=None):
        print(f"ddflow {import_module('ddflow').__version__}")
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
    # required subcommand is checked.
    p.add_argument("--version", action=_PrintVersion, nargs=0, help="print the version and exit")
    s = p.add_subparsers(dest="cmd", required=True)

    for register in REGISTER_ORDER:
        register(s)
    _accept_global_options_anywhere(p)
    return p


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


def named_project(args: argparse.Namespace) -> str:
    """The project the caller named with `--repo` or DDFLOW_REPO, "" for none."""
    return getattr(args, "repo", None) or ENV.get("DDFLOW_REPO") or ""


@contextlib.contextmanager
def approval_noted(typed: list[str]) -> Iterator[None]:
    """Whether this command line gives `--approval`, for as long as the command runs. Read off the
    words, before any config is loaded: an EMPTY value or a shortened spelling (`--appro=`) is the
    flag all the same."""
    words = (word.split("=", 1)[0] for word in typed)
    note_approval_route(any(len(w) > len("--a") and "--approval".startswith(w) for w in words))
    try:
        yield
    finally:
        note_approval_route(False)  # `--approval` marks its own command only


def parse(
    parser: argparse.ArgumentParser, typed: list[str], argv: list[str] | None
) -> argparse.Namespace:
    """``argv`` parsed. A usage error exits as argparse does (2, usage on stderr), after the body
    `--json` promises on every exit path."""
    try:
        with remembered_streams() as (_out, said):
            return parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == NOTHING:
            _note_usage_error(typed, said.text)
        # argparse's error() exits 2 on a bad command line (usage to stderr, no body) before
        # `remembered_streams` runs (B831b6afddc); --help/--version exit 0 with their own output.
        if exc.code == NOTHING and "--json" in typed:
            emit_json(refusal_body(NOTHING, "usage error", EXIT_NAMES.get(NOTHING, "failed")))
        raise


def from_deleted_cwd(argv: list[str] | None) -> int:
    """Settle a working directory that is gone (`api.deleted_cwd`): OK to go on, else the refusal."""
    args = parse(build_parser(), list(sys.argv[1:] if argv is None else argv), argv)
    why = deleted_cwd.leave(named_project(args))
    if not why:
        return OK
    print(f"ddflow: {why}", file=sys.stderr)
    if getattr(args, "json", False):
        emit_json(refusal_body(NOTHING, why, EXIT_NAMES.get(NOTHING, "failed")))
    return NOTHING


def answer(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    typed: list[str],
    run: Callable[[argparse.Namespace], int],
    notices: Notices,
) -> int:
    """Run a parsed command line with ``run`` and say what every command says around its own output:
    the deprecated names it used, the schema tag, the body of a refusal, the command log's row."""
    verbs, flags = _cli_vocabulary(parser)
    # What was typed, for the commands a refusal tells the caller to run instead.
    args._argv = typed
    # An old command, group or flag name still works (D-compat): said once, on stderr, so
    # `--json` output stays parseable.
    for alias in notices.fresh(used_aliases(parser, args, args._argv)):
        print(f"ddflow: {alias.notice()}", file=sys.stderr)
    # The schema every object body of this run is tagged with (D-compat-json-views).
    tagged = set_command(
        command_for_path(parsed_path(args), ROUTED_PATHS, COVERING_TOOLS, args),
        named_project(args) or Path.cwd(),
    )
    with remembered_streams() as (out, said), noting_private() as left_out:
        try:
            code = run(args)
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
        answered = out.wrote  # a result, however bad its news
        # --json is a body on every exit path: a run that ended in a refusal, an error or
        # nothing to do without printing one still answers the reason (Bac9d773a44).
        if getattr(args, "json", False) and code != 0 and not out.wrote:
            emit_json(refusal_body(code, said.text, EXIT_NAMES.get(code, "failed")))
        if left_out:  # a write stripped a `<private>` span and the command did not say so
            print(f"ddflow: {PRIVATE_LEFT_OUT}", file=sys.stderr)
        _remember_command(args, typed, code, said.text, verbs, flags, out.text, answered)
        reset_command(tagged)
        return code


def _typed(argv: list[str]) -> str:
    """The line as typed, without the global options that say who and where, not what. From an option
    that names nothing on, all of it is left: that is what was wrong with the line."""
    words, i = [], 0
    while i < len(argv):
        if argv[i] == "--":  # what follows is no option
            words += argv[i:]
            break
        if argv[i] in ("--repo", "--agent"):
            if i + 1 == len(argv) or argv[i + 1].startswith("-"):
                words += argv[i:]
                break
            i += 1
        elif argv[i] != "--json" and not argv[i].startswith(("--repo=", "--agent=")):
            words.append(argv[i])
        i += 1
    return "ddflow " + shlex.join(words)


_REASON = re.compile(r'"reason":\s*("(?:[^"\\]|\\.)*")')


def _why(said: str, printed: str) -> str:
    """The reason of a refusal: on stderr, else in the body that `--json` printed, else what the
    command printed as its answer. A warning on stderr is no reason."""
    if reason_in(said):
        return said
    found = _REASON.search(printed)
    return json.loads(found[1]) if found else printed.strip() or said


def _after(argv: list[str], flag: str) -> str:
    """The value of a global option on a line that did not parse; "" when it is not there."""
    for i, word in enumerate(argv):
        if word == "--":  # what follows is no option
            break
        if word == flag and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            return argv[i + 1]
        if word.startswith(f"{flag}="):
            return word.partition("=")[2]
    return ""


def _note_usage_error(typed: list[str], said: str) -> None:
    """A line that argparse refused, with its last word on why."""
    try:
        root = repo_root(Path(_after(typed, "--repo") or Path.cwd()))
    except (GitError, OSError):
        return
    why = next((x for x in reversed(said.splitlines()) if "error:" in x), said)
    note_refusal(root, _after(typed, "--agent"), _typed(typed), why, ran=False)


def _remember_command(
    args: argparse.Namespace,
    typed: list[str],
    code: int,
    said: str,
    verbs: set[str],
    flags: set[str],
    printed: str = "",
    answered: bool = True,
) -> None:
    """DX-command-log: record this command (argv shape + exit code + stderr tail) in the
    git-ignored .ddflow/local/cmdlog.jsonl, so a repro bundle can list the last N."""
    try:
        root = repo_root(Path(named_project(args) or Path.cwd()))
    except (GitError, OSError):  # OSError: a directory that is gone
        try:
            root = repo_root(Path.cwd())
        except (GitError, OSError):
            # Neither the target nor the current directory is a git repository: there is no
            # repo-local command log to append to, and writing one would leave a stray
            # `.ddflow/` behind in a plain directory (Bd7c147dfb9).
            return
    if not (root / ".ddflow").is_dir():
        # An unadopted repository: a read-only command must leave no `.ddflow/` behind.
        return
    keep_refusals(root)
    if code == REFUSED or (code == FAIL and not answered):  # exit 1 with a result is an answer
        how = "refused" if code == REFUSED else "failed"
        who = getattr(args, "agent", "") or ""
        note_refusal(root, who, _typed(typed), _why(said, printed), how)
    with contextlib.suppress(Exception):  # best-effort; it must not change the command's exit code
        cmdlog.record(
            root, getattr(args, "agent", "") or "", typed, code, said, verbs=verbs, flags=flags
        )
    # A stop that the harness makes by itself has nobody to ask.
    if code == OK and not getattr(args, "auto", False):
        _ask(root, getattr(args, "agent", "") or "", " ".join(parsed_path(args)))


def _ask(root: Path, agent: str, command: str) -> None:
    """Beside the answer, about refusals no record settles. Nobody reading it is no failure."""
    with contextlib.suppress(OSError, ValueError):
        if open_ones := at_the_end(root, agent, command):
            print(open_ones, file=sys.stderr)


def _needs_everything(args: argparse.Namespace, repo: Path) -> bool:
    """Whether `ddflow help` must run as every other command does: a proof of identity to check, an
    override to record, or project record kinds whose loading may have something to say."""
    if getattr(args, "allow_older", False) or token_presented():
        return True
    if (repo / ".ddflow" / "kinds").is_dir():
        return True
    try:
        with tolerating_conflicts(True):
            return bool(Config.load(repo).agent.require_operator_token)
    except (OSError, ValueError):  # a config that does not load is reported where it always was
        return True


def _repo(args: argparse.Namespace) -> Path:
    start = Path(named_project(args) or Path.cwd())
    try:
        return repo_root(start)
    except GitError:  # not in a git repository: the directory itself, as `context.where_called`
        return start.resolve()


def _light(typed: list[str]) -> int | argparse.ArgumentParser:
    """The exit of a command line that ends here, or the parser for `cli.main` to go on with."""
    if deleted_cwd.gone() and (code := from_deleted_cwd(typed)) != OK:
        return code
    guarded = guard_foreign_launch()
    if guarded != OK:
        return guarded
    parser = build_parser()
    args = parse(parser, typed, typed)
    if parsed_path(args) != ("help",) or _needs_everything(args, _repo(args)):
        return parser
    return answer(
        parser,
        args,
        typed,
        lambda a: print_help(_repo(a), a.topic or "", as_json=a.json),
        Notices(),
    )


def read(typed: list[str]) -> int | argparse.ArgumentParser:
    """The console script in the light start `startup.main` began: the exit of what ends here, or the
    parser for `cli.main`, for every command that acts."""
    ready: list[argparse.ArgumentParser] = []

    def light(argv: list[str] | None) -> int:
        got = _light(typed)
        if isinstance(got, int):
            return got
        ready.append(got)
        return OK

    with approval_noted(typed):
        code = run_quietly(light, typed)
    return ready[0] if ready else code
