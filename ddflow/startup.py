"""Fast CLI entry point for commands that need no workflow imports."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    """Answer --version before importing the heavy CLI/parser graph."""
    typed = list(sys.argv[1:] if argv is None else argv)
    if typed == ["--version"]:
        from . import __version__

        sys.stdout.write(f"ddflow {__version__}\n")
        return 0
    from .surfaces.cli import main as cli_main

    return cli_main(typed)
