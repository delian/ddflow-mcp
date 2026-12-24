"""Fast CLI entry point: `--version` with no import at all, then `cli_parser.main`, which reads the
command line before anything a command needs is imported."""

from __future__ import annotations

import importlib
import sys

from ..core import light_start


def main(argv: list[str] | None = None) -> int:
    typed = list(sys.argv[1:] if argv is None else argv)
    if typed == ["--version"]:
        version = importlib.import_module("ddflow").__version__
        sys.stdout.write(f"ddflow {version}\n")
        return 0
    light_start.begin()  # before `cli_parser`: it imports `ddflow.api`
    return importlib.import_module("ddflow.surfaces.cli_parser").main(typed)
