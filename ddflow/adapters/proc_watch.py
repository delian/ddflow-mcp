"""The owner watcher of a shell run (split out of `proc_server`, r-small-files).

A small process OUTSIDE the command's group guards it: when the owner dies, or the group ends, it
kills what is left of the group and (PC-scope-teardown) stops the systemd scope the suite ran in,
so a child that left the group lives in neither. It touches only the group it is told and a
ddflow-named scope unit.
"""

from __future__ import annotations

import re
import sys
import threading
from pathlib import Path

from . import proc as _proc

_CGROUP = Path("/proc/self/cgroup")
#: The scopes ddflow starts itself: a job or lane, a headless lane's run, a suite.
_OWN_SCOPE = re.compile(r"/(ddflow-(?:job|lane|ci)-[A-Za-z0-9_.-]+\.scope)$", re.M)


def bound_to_own_scope() -> list[str]:
    """The `systemd-run` words that end a new scope with the ddflow scope this process runs in, none
    outside one. A stop of that scope ends its watcher too, so systemd has to do it (B786036da6a);
    it also refuses to start the new scope when that one is gone or stopping."""
    try:
        own = _OWN_SCOPE.search(_CGROUP.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []
    return [f"--property=BindsTo={own[1]}"] if own else []


#: The watcher: started BY the owner BEFORE the command and told the command's process group on
#: its stdin once that exists, so the only moment the command runs unwatched is the pipe write
#: after it starts: microseconds (bug Bdced4d9917). It polls whether the owner is still its
#: parent; when the owner is gone it kills the group until it is gone, and it ends when the
#: group is gone (or at once if the owner died before it was told a group). The last argv element
#: names it for `ps` and the tests.
_WATCHER = (
    "import os, signal, sys, time\n"
    "owner = int(sys.argv[1])\n"
    "unit = sys.argv[3] if len(sys.argv) > 3 else ''\n"
    "line = sys.stdin.readline()\n"
    "if not line.strip():\n"
    "    sys.exit(0)\n"
    "group = int(line)\n"
    "def alive():\n"
    "    try:\n"
    "        os.killpg(group, 0)\n"
    "    except OSError:\n"
    "        return False\n"
    "    return True\n"
    "while os.getppid() == owner and alive():\n"
    "    time.sleep(1)\n"
    "for _ in range(50):\n"
    "    try:\n"
    "        os.killpg(group, signal.SIGKILL)\n"
    "    except ProcessLookupError:\n"
    "        break\n"
    "    except OSError:\n"
    "        pass\n"
    "    time.sleep(0.2)\n"
    "import re, subprocess\n"
    "if re.fullmatch(r'ddflow-(ci|job)-[A-Za-z0-9_.-]+', unit) and '..' not in unit:\n"
    "    # PC-scope-teardown: the group is gone or the owner died; whatever left the group\n"
    "    # (a setsid child) lives in this scope, so end the scope, not just the group\n"
    "    try:\n"
    "        subprocess.run(['systemctl', '--user', 'stop', unit + '.scope'], timeout=30,\n"
    "                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
    "                       stderr=subprocess.DEVNULL)\n"
    "    except Exception:\n"
    "        pass\n"
    "# ddflow-owner-watch\n"
)


def _start_watcher(scope: str | None = "") -> _proc.Popen | None:
    """Start the watcher of the command about to start (Ba3b7509530: a suite ran 8.3 hours after
    the gate run that started it was killed, and nothing reaped it). A SIGKILLed owner cannot
    clean up after itself, so a small process outside the group does it. Best effort: a
    watcher that cannot start leaves the old behaviour."""
    if sys.platform == "win32":
        return None
    try:
        w = _proc.popen(  # our own interpreter and a fixed script
            [
                sys.executable,
                "-c",
                _WATCHER,
                str(_proc.current_pid()),
                "ddflow-owner-watch",
                scope or "",
            ],
            stdin=_proc.PIPE,
            stdout=_proc.DEVNULL,
            stderr=_proc.DEVNULL,
            start_new_session=True,
            close_fds=True,
            text=True,
        )
    except (OSError, ValueError):
        return None
    # Reaped when it ends (a long-lived owner must not collect a zombie per command).
    threading.Thread(target=w.wait, name="owner-watch-reaper", daemon=True).start()
    return w
