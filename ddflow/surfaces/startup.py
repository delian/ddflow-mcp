"""Fast CLI entry point: `--version` with no import at all, then `cli_parser.read`, which ends `--help`,
a usage error and `help` before anything a command needs is imported (`core.light_start`).

It also answers for a command that met two versions of ddflow's own code (B4094c8040f). ddflow often
runs from a checkout that other lanes merge into. git writes a merge file by file, so a command that
starts meanwhile can load one module from before it and one from after, and stops where the two do
not fit. That is no fault of the command, and must not read as a failed gate: it says what happened
and exits 2, "could not run". The same error with nothing written lately is a fault in the code and
stays the traceback it was. Not seen: two versions that do fit, and an error in the few modules
python loads before `main` runs (the package's own, `completion_boot`, the env, ports and clock
adapters).

All of that is in this file, on the standard library alone: any other module may be the torn one.
"""

from __future__ import annotations

import importlib
import sys

#: What was written up to this long before the command began belongs to the update it met.
BEFORE_S = 10
#: How python says that a function was called as another version of it wants to be.
SIGNATURE = r"[\w.<>]+\(\) (got (an unexpected|multiple values)|missing \d|takes )"
#: The global options that take a value; no parser can be loaded when they matter.
WITH_VALUE = ("--repo", "--agent", "--reason")
#: Changed files that the message names.
SHOWN = 4
#: When this process began its one command, on the monotonic clock; empty inside a longer process.
STARTED: list[float] = []


def _is_hook(typed: list[str]) -> bool:
    """Is the command `hooks`? It is the first word that is no global option or the value of one."""
    words = iter(typed)
    for word in words:
        if not word.startswith("-"):
            return word == "hooks"
        # argparse takes a prefix too; `--` alone ends the options
        if word != "--" and any(name.startswith(word) for name in WITH_VALUE):
            next(words, "")
    return False


def _wants_json(typed: list[str]) -> bool:
    """Is `--json`, or a prefix argparse takes for it, among the words? Anywhere, as `cli._parsed` has
    it: a `--` may stand before our own words (`ddflow -- status --json`) or before a command to run,
    and no parser can tell now. A body nobody asked for harms less than one that is missing."""
    return any(word.startswith("--j") and "--json".startswith(word) for word in typed)


def _ours(exc: BaseException, root) -> bool:
    """Did a module of this package lack something, not parse, or call what takes other arguments?"""

    def inside(filename: str | None) -> bool:
        return type(root)(filename or "").is_relative_to(root)

    if isinstance(exc, SyntaxError):
        return inside(exc.filename)
    if isinstance(exc, TypeError):
        tb = exc.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        said = importlib.import_module("re").match(SIGNATURE, str(exc))
        return bool(said and tb) and inside(tb.tb_frame.f_code.co_filename)
    if isinstance(exc, ImportError):
        name = exc.name
    else:  # AttributeError: a module, or a class or object of one, lacks what the other version has
        obj = getattr(exc, "obj", None)
        name = getattr(obj, "__module__", None) or getattr(obj, "__name__", "")
    return str(name or "").split(".")[0] == root.name


def _two_versions(exc: BaseException, typed: list[str], began: float, begun: bool) -> int | None:
    """Say that this command met two versions of ddflow's code; its exit code, None when it did
    not. ``begun``: it was at work already."""
    root = importlib.import_module("pathlib").Path(__file__).resolve().parent.parent
    if not _ours(exc, root):
        return None
    written = []
    for path in root.rglob("*.py"):
        try:
            if path.stat().st_mtime >= began - BEFORE_S:
                written.append(path.relative_to(root).as_posix())
        except OSError:  # being replaced right now
            written.append(path.relative_to(root).as_posix())
    if not written:
        return None
    more = f", +{len(written) - SHOWN} more" if len(written) > SHOWN else ""
    why = (
        f"ddflow's own code in {root} is being updated: {len(written)} python file(s) written "
        f"({', '.join(sorted(written)[:SHOWN])}{more}), and this command met two versions of it "
        f"({type(exc).__name__}: {exc}). Run it again in a few seconds"
        + ("; part of its work may be done, so look first." if begun else "; nothing was done.")
        + " If it still says this when nobody is writing there, the code is at fault."
    )
    sys.stderr.write(f"ddflow: {why}\n")
    # `core.outcome` NOTHING, "could not run"; a hook keeps FAIL, since 2 tells a harness to block.
    code, outcome = (1, "failed") if _is_hook(typed) else (2, "nothing")
    if _wants_json(typed):
        body = {"refusal": {"reason": why, "outcome": outcome, "exit": code}}
        sys.stdout.write(importlib.import_module("json").dumps(body) + "\n")
    return code


def main(argv: list[str] | None = None) -> int:
    typed = list(sys.argv[1:] if argv is None else argv)
    if typed == ["--version"]:
        version = importlib.import_module("ddflow").__version__
        sys.stdout.write(f"ddflow {version}\n")
        return 0
    if argv is not None:  # a caller inside a longer process
        return importlib.import_module("ddflow.surfaces.cli").main(typed)
    # Before the `try`: without the time nothing can be told. Not at the top: `--version` needs none.
    clock = importlib.import_module("ddflow.adapters.clock").DEFAULT
    began, begun = clock.wall(), False
    STARTED.append(clock.monotonic())
    try:
        light_start = importlib.import_module("ddflow.core.light_start")
        light_start.begin()  # before `cli_parser`: it imports `ddflow.api`
        read = importlib.import_module("ddflow.surfaces.cli_parser").read(typed)
        if isinstance(read, int):
            return read
        oneshot = importlib.import_module("ddflow.surfaces.oneshot")
        oneshot.own_process()
        code = importlib.import_module("ddflow.surfaces.light_run").run(typed, read)
        if code is None:
            light_start.full()
            cli = importlib.import_module("ddflow.surfaces.cli")
            begun = True
            code = cli.main(typed, parser=read)
    except (ImportError, SyntaxError, AttributeError, TypeError) as exc:
        if (told := _two_versions(exc, typed, began, begun)) is None:
            raise
        return told
    oneshot.leave(code)  # returns when the interpreter is to shut down as usual
    return code
