"""Fast CLI entry point for commands that need no workflow imports."""

from __future__ import annotations

import importlib
import sys


def _two_versions(exc: BaseException, typed: list[str], started: int, begun: bool) -> int | None:
    """What `being_updated.answer` says; when that cannot be loaded either, the code is torn."""
    try:
        torn = importlib.import_module("ddflow.surfaces.being_updated")
        return torn.answer(exc, typed, started, begun)
    except (ImportError, SyntaxError, AttributeError, TypeError) as also:
        sys.stderr.write(
            f"ddflow: its own code does not load, as while it is being updated ({exc}; {also}). "
            "Run it again in a few seconds; part of its work may be done.\n"
        )
        return 1 if typed[:1] == ["hooks"] else 2  # 2 would tell a harness to block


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
