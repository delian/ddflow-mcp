"""`ddflow help [topic]` -- what this is, what it can do, what the workflow is.

Not argparse's `--help`, which lists the subcommands and explains neither what any of them is for nor
which to reach for first. Apart from the other setup commands because it is the one command that runs
in a light start (`cli_parser`, B31990d1aa8).
"""

from __future__ import annotations

import sys
from pathlib import Path

from ...api.helptext import help_topic
from ...core.outcome import FAIL, OK
from ...core.plain import plain
from ..render import emit_json
from ..tools import TOOLS


def print_help(repo: Path, topic: str, *, as_json: bool) -> int:
    """Print one page, the project's own version of it first; the index for no topic."""
    out = help_topic(repo, topic=topic, tools=TOOLS)
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    if as_json:
        emit_json(plain(out.body(("topic", "text", "topics"))))
    else:
        print(out.data["text"])
    return OK
