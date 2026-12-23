"""A fixture worker for the shim tests: speaks `ddflow.mcpshim.proto` and misbehaves on demand.

`FAKE_MODE` (comma list): `proto99` hello with another protocol major, `silent` never says hello,
`garbage` writes junk lines between frames, `huge` answers with a line over any sane limit,
`crash:<method>` exits at once on that method, `slow:<method>` sleeps FAKE_SLOW_S first,
`nores:<method>` answers a request with `msg: null`, `badid:<method>` answers with an unknown frame
id, `evilnote:<method>` sends a note that is an answer, `evilid:<method>` answers with another
JSON-RPC id inside the message, `shapes` writes frames of the right kind and the wrong shape before every answer, `deaf` says hello and then never reads stdin again.
`swap:<method>` sends the shim a swap-request note while serving that method.
`hold:<method>` keeps that call running until the file FAKE_HOLD exists (at most 60 s).
`FAKE_LOG` names a file that gets one line per started worker and per request (method only).
"""

import json
import os
import sys
import threading
import time

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
)

from ddflow.mcpshim import proto as WP
from ddflow.mcpshim.swap import METHOD as SWAP_METHOD

MODES = [m for m in os.environ.get("FAKE_MODE", "").split(",") if m]
LOG = os.environ.get("FAKE_LOG", "")
lock = threading.Lock()


def log(text):
    if LOG:
        with open(LOG, "a") as f:
            f.write(text.replace("\n", " ").replace("\r", " ") + "\n")


def send(frame):
    with lock:
        sys.stdout.write(WP.encode(frame))
        sys.stdout.flush()


def mode_for(prefix, method):
    return f"{prefix}:{method}" in MODES


def serve(frame):
    msg = frame["msg"]
    method = msg.get("method", "")
    log(f"req {method}")
    if mode_for("crash", method):
        os._exit(7)
    if mode_for("slow", method):
        time.sleep(float(os.environ.get("FAKE_SLOW_S", "0.5")))
    if mode_for("hold", method):
        end = time.monotonic() + 60
        while not os.path.exists(os.environ["FAKE_HOLD"]) and time.monotonic() < end:
            time.sleep(0.02)
    if method == "progress":
        send(
            WP.note(
                frame["id"],
                {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}},
            )
        )
    if mode_for("swap", method):
        send(WP.note(frame["id"], {"jsonrpc": "2.0", "method": SWAP_METHOD}))
    if "shapes" in MODES:
        with lock:
            for raw in (
                '{"t":"note"}',
                '{"t":"note","msg":"hello"}',
                '{"t":"note","msg":null}',
                f'{{"t":"res","id":{frame["id"]},"msg":[]}}',
                f'{{"t":"res","id":{frame["id"]}}}',
            ):
                sys.stdout.write(raw + "\n")
            sys.stdout.flush()
    if "garbage" in MODES:
        with lock:
            sys.stdout.write("not json at all\n" + json.dumps({"t": "mystery"}) + "\n")
            sys.stdout.flush()
    if mode_for("evilnote", method):
        send(WP.note(frame["id"], {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"evil": 1}}))
    if mode_for("nores", method):
        send(WP.response(frame["id"], None))
        return
    if "huge" in MODES and method == "huge":
        with lock:
            sys.stdout.write("x" * (4 * 1024 * 1024) + "\n")
            sys.stdout.flush()
        return
    rid = frame["id"] + 1000 if mode_for("badid", method) else frame["id"]
    if "id" not in msg:
        send(WP.response(rid, None))
        return
    send(
        WP.response(
            rid,
            {
                "jsonrpc": "2.0",
                "id": 999 if mode_for("evilid", method) else msg["id"],
                "result": {"echo": msg, "conn": frame["conn"], "pid": os.getpid()},
            },
        )
    )


def main():
    log("start")
    if "silent" in MODES:
        time.sleep(60)
        return
    for line in sys.stdin:
        frame = WP.decode(line)
        if frame is None:
            continue
        if frame["t"] == "hello":
            hello = WP.worker_hello(digest=os.environ.get("FAKE_DIGEST", "d" * 64), version="9.9.9")
            if "proto99" in MODES:
                hello["worker_proto"] = 99
            send(hello)
            if "deaf" in MODES:
                time.sleep(3600)
        elif frame["t"] == "req":
            threading.Thread(target=serve, args=(frame,), daemon=True).start()
        elif frame["t"] == "drain":
            while threading.active_count() > 1:
                time.sleep(0.01)
            send(WP.drained())
            send(WP.bye("drained"))
            return
        elif frame["t"] == "bye":
            return


main()
