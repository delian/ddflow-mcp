"""Fast CLI entry point for commands that need no workflow imports."""

from __future__ import annotations

import importlib
import sys


def main(argv: list[str] | None = None) -> int:
    typed = list(sys.argv[1:] if argv is None else argv)
    if typed == ["--version"]:
        from ddflow import __version__

        sys.stdout.write(f"ddflow {__version__}\n")
        return 0
    cli = importlib.import_module("ddflow.surfaces.cli")
    return cli.main(typed)
