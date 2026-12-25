"""Fast CLI entry point for commands that need no workflow imports."""

from __future__ import annotations

import importlib
import sys


def main(argv: list[str] | None = None) -> int:
    typed = list(sys.argv[1:] if argv is None else argv)
    if typed == ["--version"]:
        version = importlib.import_module("ddflow").__version__
        sys.stdout.write(f"ddflow {version}\n")
        return 0
    cli = importlib.import_module("ddflow.surfaces.cli")
    if argv is not None:  # a caller inside a longer process
        return cli.main(typed)
    oneshot = importlib.import_module("ddflow.surfaces.oneshot")
    oneshot.own_process()
    code = cli.main(typed)
    oneshot.leave(code)  # returns when the interpreter is to shut down as usual
    return code
