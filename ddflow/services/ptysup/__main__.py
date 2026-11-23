"""`python -m ddflow.services.ptysup <spec.json> [--daemonize]`: run one lane's pty supervisor."""

from __future__ import annotations

import sys
from pathlib import Path

from .daemon import serve


def main(argv: list[str]) -> int:
    flags = [a for a in argv if a.startswith("--")]
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 1 or any(f != "--daemonize" for f in flags):
        sys.stderr.write("usage: python -m ddflow.services.ptysup <spec.json> [--daemonize]\n")
        return 2
    return serve(Path(args[0]), daemonize="--daemonize" in argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
