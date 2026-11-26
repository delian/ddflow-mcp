import json, sys, os, time
open("/probe/mcp_started.txt", "a").write(f"started {time.time()} argv={sys.argv} agent={os.environ.get('DDFLOW_AGENT')}\n")
for line in sys.stdin:
    msg = json.loads(line)
    open("/probe/mcp_started.txt", "a").write("recv " + line)
    mid = msg.get("id")
    if msg.get("method") == "initialize":
        res = {"protocolVersion": msg["params"].get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}}, "serverInfo": {"name": "ddflow", "version": "0"}}
    elif msg.get("method") == "tools/list":
        res = {"tools": [{"name": "ddflow_brief", "description": "probe stub", "inputSchema": {"type": "object", "properties": {}}}]}
    elif mid is None:
        continue
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\n"); sys.stdout.flush()
