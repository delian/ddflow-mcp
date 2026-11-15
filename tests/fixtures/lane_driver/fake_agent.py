"""A fake coding agent: replays a recording of stdout lines, then exits with a recorded code.

usage: fake_agent.py RECORDING [--exit N] [--stderr TEXT] [--hang] [--child PIDFILE]
         [--echo-env NAME] [--read-stdin] [--pwd-home] [--sse-unframe] [--ignore-int] [--loop]
Lines of RECORDING go to stdout as they are; ``--hang`` then sleeps until killed;
``--child`` first starts a grandchild that records its pid (to test group cleanup).
``--sse-unframe`` replays only the ``data:`` payloads of a server-sent-events recording, one per
line (a stand-in for the SSE reader of an HTTP transport); ``--loop`` repeats the last line forever (a firehose);
``--ignore-int`` makes SIGINT a
no-op, an agent that does not honour an interrupt (cancel must escalate to a stop).
"""

import json
import os
import signal
import subprocess
import sys
import time

a = sys.argv[1:]
rec = a.pop(0)


def opt(name, default=None):
    if name in a:
        i = a.index(name)
        v = a[i + 1]
        del a[i : i + 2]
        return v
    return default


code = int(opt("--exit", "0"))
err = opt("--stderr", "")
child = opt("--child")
echo = opt("--echo-env")
if child:
    c = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(300)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    open(child + ".tmp", "w").write(str(c.pid))
    os.rename(child + ".tmp", child)  # atomic: a reader never sees half a pid
if "--read-stdin" in a:
    print(json.dumps({"type": "stdin", "text": sys.stdin.read().strip()}), flush=True)
if echo:
    print(json.dumps({"type": "env", "value": os.environ.get(echo, "<unset>")}), flush=True)
if "--pwd-home" in a:
    print(json.dumps({"type": "home", "home": os.environ.get("HOME")}), flush=True)
# a process started in the background inherits SIGINT as ignored: an agent that honours an
# interrupt must say so itself, or the same test passes in a terminal and fails in a gate
signal.signal(signal.SIGINT, signal.SIG_IGN if "--ignore-int" in a else signal.default_int_handler)
unframe = "--sse-unframe" in a
line = "\n"
for raw in open(rec):
    if unframe and not raw.startswith("data:"):
        continue
    line = raw[5:].strip() + "\n" if unframe else raw
    sys.stdout.write(line)
    sys.stdout.flush()
if "--loop" in a:
    if not line.endswith("\n"):  # end the last replayed line before repeating it
        sys.stdout.write("\n")
        line += "\n"
    while True:  # until the control stops it
        sys.stdout.write(line)
        sys.stdout.flush()
if err:
    sys.stderr.write(err)
    sys.stderr.flush()
if "--hang" in a:
    time.sleep(300)
sys.exit(code)
