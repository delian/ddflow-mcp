"""Fast CLI entry point for commands that need no workflow imports."""

from __future__ import annotations

import importlib
import sys

#: The global options that take a value; no parser can be loaded when they matter.
WITH_VALUE = ("--repo", "--agent", "--reason")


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


#: What the answer below is made of, beside the modules whose error it explains.
ANSWER = ("surfaces/startup.py", "surfaces/being_updated.py", "mcpshim/stale.py", "mcpshim/wire.py")


def _answer_written_since(started: int) -> bool:
    """Was a file of the answer itself written since 10 s before ``started`` (ns; 0: not known)?
    `mcpshim.stale` looks at the whole package, but it is one of them."""
    top = __file__.removesuffix(ANSWER[0])
    for name in ANSWER if started else ():
        try:
            if __loader__.path_stats(top + name)["mtime"] * 1e9 >= started - 10e9:
                return True
        except OSError:  # not written yet
            continue
    return False


def _two_versions(exc: BaseException, typed: list[str], started: int, begun: bool) -> int | None:
    """Say that this command met two versions of ddflow's code; its exit code, None when it did not.
    Here and not in `being_updated`, which may be torn too: then that is the answer."""
    try:
        torn = importlib.import_module("ddflow.surfaces.being_updated")
        why = torn.reason(exc, started, begun)
    except (ImportError, SyntaxError, AttributeError, TypeError) as also:
        if not _answer_written_since(started):
            return None
        why = (
            f"ddflow's own code does not load, as while it is being updated ({exc}; {also}). Run it "
            "again in a few seconds; part of its work may be done, so look first."
        )
    if not why:
        return None
    sys.stderr.write(f"ddflow: {why}\n")
    # `core.outcome` NOTHING, "could not run"; a hook keeps FAIL, since 2 tells a harness to block.
    code, outcome = (1, "failed") if _is_hook(typed) else (2, "nothing")
    if "--json" in typed:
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
    started, begun = 0, False
    try:
        started = importlib.import_module("ddflow.adapters.clock").DEFAULT.wall_ns()
        cli = importlib.import_module("ddflow.surfaces.cli")
        oneshot = importlib.import_module("ddflow.surfaces.oneshot")
        oneshot.own_process()
        begun = True
        code = cli.main(typed)
    except (ImportError, SyntaxError, AttributeError, TypeError) as exc:
        if (told := _two_versions(exc, typed, started, begun)) is None:
            raise
        return told
    oneshot.leave(code)  # returns when the interpreter is to shut down as usual
    return code
