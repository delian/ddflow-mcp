"""A stand-in MCP server for the codex probe: logs that it was started and answers the handshake."""

import json
import os
import sys
import time

LOG = "/probe/mcp_started.txt"


def log(text: str) -> None:
    with open(LOG, "a") as fh:
        fh.write(text)


log(f"started {time.time()} argv={sys.argv} agent={os.environ.get('DDFLOW_AGENT')}\n")
for line in sys.stdin:
    msg = json.loads(line)
    log("recv " + line)
    mid = msg.get("id")
    if msg.get("method") == "initialize":
        version = msg["params"].get("protocolVersion", "2025-06-18")
        res = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ddflow", "version": "0"},
        }
    elif msg.get("method") == "tools/list":
        schema = {"type": "object", "properties": {}}
        res = {
            "tools": [{"name": "ddflow_brief", "description": "probe stub", "inputSchema": schema}]
        }
    elif mid is None:
        continue
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\n")
    sys.stdout.flush()
