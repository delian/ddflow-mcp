import sys

if sys.argv[1:] == ["--version"]:
    from ddflow import __version__

    sys.stdout.write(f"ddflow {__version__}\n")
    raise SystemExit(0)

from .surfaces.cli import main

raise SystemExit(main())
