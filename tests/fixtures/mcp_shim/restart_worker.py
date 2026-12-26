"""The worker of the hard-restart tests: runs as `ddflow.surfaces.worker` of a copied package.

A `tools/call` is answered with what the worker knows (its pid, its parent's, the connection's state, whether the
handed-on state leaked into its environment). `params.hold` names a file: the call runs until it
exists. DRAIN_HOLD does the same for the drain. `params.note` is a notification method it sends first. The digest is the content of
DIGEST_FILE.
"""

import os
import sys
import threading
import time

from ddflow.mcpshim import proto as WP

lock = threading.Lock()


def send(frame):
    with lock:
        sys.stdout.write(WP.encode(frame))
        sys.stdout.flush()


def serve(frame):
    msg, params = frame["msg"], frame["msg"].get("params") or {}
    if "note" in params:
        send(WP.note(frame["id"], {"jsonrpc": "2.0", "method": params["note"]}))
    end = time.monotonic() + 60
    while "hold" in params and not os.path.exists(params["hold"]) and time.monotonic() < end:
        time.sleep(0.02)
    if "id" not in msg:
        return send(WP.response(frame["id"], None))
    if msg["method"] == "initialize":
        result = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {}}
    else:
        leak = "DDFLOW_MCP_SHIM_STATE" in os.environ
        result = {"pid": os.getpid(), "shim": os.getppid(), "conn": frame["conn"], "leak": leak}
    send(WP.response(frame["id"], {"jsonrpc": "2.0", "id": msg["id"], "result": result}))


def main():
    for line in sys.stdin:
        frame = WP.decode(line)
        if frame["t"] == "hello":
            with open(os.environ["DIGEST_FILE"]) as f:
                send(WP.worker_hello(digest=f.read(), version="1"))
        elif frame["t"] == "req":
            threading.Thread(target=serve, args=(frame,), daemon=True).start()
        elif frame["t"] == "drain":
            while threading.active_count() > 1:
                time.sleep(0.01)
            if hold := os.environ.get("DRAIN_HOLD"):  # say that it drains, then wait to be let go
                with open(hold + ".draining", "w"):
                    pass
                end = time.monotonic() + 20
                while not os.path.exists(hold) and time.monotonic() < end:
                    time.sleep(0.01)
            send(WP.drained())
            return


main()
