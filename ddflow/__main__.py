import sys

if sys.argv[1:] == ["--version"]:
    from . import __version__

    print(f"ddflow {__version__}")
    raise SystemExit(0)

from .surfaces.cli import main

raise SystemExit(main())
