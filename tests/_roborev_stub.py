"""A stub `roborev` for the suite's scratch HOME (B3476f0e0df).

The real binary AUTO-STARTS a daemon for any command that talks to it (`roborev list --json` from
`gate record --reviewed-sha`), in the HOME of its caller: tests ran it in their tmp projects and
never stopped it. This one answers what the suite asks and starts nothing real:

* ``version`` -> one line saying it is the stub;
* ``list --json`` -> ``[]`` (no jobs);
* ``daemon run [--addr A]`` -> writes ``$HOME/.roborev/runtime/daemon.<pid>.json`` and sleeps
  (the process the isolation tests look for and tear down); its argv[0] says roborev;
* anything else -> exit 1, "stub: no daemon".
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

#: The program: a Python script, so it needs no other binary.
SCRIPT = """#!{python}
import json, os, sys, time
args = sys.argv[1:]
if args[:1] == ["version"]:
    print("roborev v0.0.0 (suite stub)")
elif args[:1] == ["list"]:
    print("[]")
elif args[:2] == ["daemon", "run"]:
    if os.environ.get("ROBOREV_STUB_DAEMON") != "1":
        # become a process whose argv[0] says roborev and that carries "daemon": what the isolation
        # looks for (`_is_roborev_daemon`)
        env = dict(os.environ, ROBOREV_STUB_DAEMON="1")
        os.execvpe(sys.executable, ["roborev-stub", __file__, *args], env)
    runtime = os.path.join(os.environ["HOME"], ".roborev", "runtime")
    os.makedirs(runtime, exist_ok=True)
    with open(os.path.join(runtime, "daemon.%d.json" % os.getpid()), "w") as fh:
        json.dump({{"pid": os.getpid(), "stub": True}}, fh)
    time.sleep(3600)
else:
    sys.stderr.write("stub: no daemon\\n")
    sys.exit(1)
"""


def install(home: Path) -> Path:
    """Write the stub as ``<home>/bin/roborev`` (executable) and return that directory."""
    bindir = Path(home) / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / "roborev"
    exe.write_text(SCRIPT.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bindir


def first_on_path(env: dict[str, str] | os._Environ[str], bindir: Path) -> None:
    """Put ``bindir`` first on ``env``'s PATH (once)."""
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p and p != str(bindir)]
    env["PATH"] = os.pathsep.join([str(bindir), *parts])
