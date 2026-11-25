"""Does a Hermes ONE-SHOT reach a config.yaml MCP server? (HR-probes-mcp, operator decision 2026-11-25.)

A few prompts through the operator's LAN endpoint (the route URL is passed in: the batch sees only the
host-side forwarder's address), a STUB stdio MCP server only, nothing of ddflow inside the container.
The questions: is the stub started and its tool offered by `chat --oneshot` and by `-z`; with which flag
or toolset; the tool-name prefix; does it change when the gateway is already running; what the stream
shows for an MCP tool call.

Ports and adapters: DATA (shell lines for the `Exec` port of runner.py), outside the ddflow package."""

from __future__ import annotations

from model_probes import LAN_MODEL, Probe

from probes import PRE, STUB

WALL_S = 300
HOME = "/home/probe/hwarm"
_LIST = "List the exact names of every tool you can call, one per line, and nothing else."
_CALL = "Call the echo tool with the text hi, then reply done."


def _config(url: str) -> str:
    """One config for the batch: the route and caps (the only way `-z` gets them), and the stub server."""
    return (
        f"mkdir -p {HOME}; cat > /probe/stubmcp.py <<'PYEOF'\n{STUB}\nPYEOF\nrm -f /probe/stub-mcp-log.jsonl; "
        f"printf 'model:\\n  provider: custom\\n  base_url: {url}\\n  default: {LAN_MODEL}\\n"
        "agent:\\n  max_turns: 5\\n  reasoning_effort: high\\n"
        f"mcp_servers:\\n  stub:\\n    command: python3\\n    args: [/probe/stubmcp.py]\\n    env:\\n      DDFLOW_AGENT: lane-probe\\n' > {HOME}/config.yaml; "
    )


def _chat(label: str, url: str, query: str, *, extra: str = "") -> str:
    return (
        f"{PRE} export HERMES_HOME={HOME}; mkdir -p /probe/w; cd /probe/w; : > /probe/stub-mcp-log.jsonl; "
        f"hermes chat --oneshot -Q --format stream-json --provider custom --base-url {url} -m {LAN_MODEL} "
        f"--max-turns 5 --reasoning high {extra} -q '{query}' > /probe/{label}.out 2> /probe/{label}.err; "
        f"echo rc=$?; echo --out; cat /probe/{label}.out; echo --err; head -c 1200 /probe/{label}.err; "
        "echo --stub-log; tail -c 2500 /probe/stub-mcp-log.jsonl 2>&1"
    )


def build(url: str) -> tuple[Probe, ...]:
    cfg = _config(url)
    return (
        Probe(
            "q0-config-and-mcp-test",
            "does hermes list the stub, connect to it (mcp test) and show it in `tools list`",
            f"{PRE} export HERMES_HOME={HOME}; {cfg} hermes mcp list; echo list-rc=$?; hermes mcp test stub; echo test-rc=$?; hermes tools list 2>&1 | tail -8; echo --stub-log; tail -c 2500 /probe/stub-mcp-log.jsonl 2>&1",
            WALL_S,
        ),
        Probe(
            "q1-oneshot-default-toolsets-list",
            "default toolsets: which tools does a chat --oneshot offer, is the stub among them, and its prefix",
            _chat("q1", url, _LIST),
            WALL_S,
        ),
        Probe(
            "q2-oneshot-toolset-flag-call",
            "-t terminal,stub: is the stub's tool offered and callable; the tool-name prefix; what the stream shows",
            _chat("q2", url, _CALL, extra="-t terminal,stub"),
            WALL_S,
        ),
        Probe(
            "q4-z-list",
            "hermes -z: does it offer the stub's tool (route and caps from config)",
            f"{PRE} export HERMES_HOME={HOME}; mkdir -p /probe/w; cd /probe/w; : > /probe/stub-mcp-log.jsonl; hermes -z '{_LIST}' > /probe/q4.out 2> /probe/q4.err; echo rc=$?; echo --out; cat /probe/q4.out; echo --err; head -c 800 /probe/q4.err; echo --stub-log; tail -c 2500 /probe/stub-mcp-log.jsonl 2>&1",
            WALL_S,
        ),
        Probe(
            "q3-oneshot-gateway-running-list",
            "the same list after a gateway is already running for this home",
            f"{PRE} export HERMES_HOME={HOME}; (nohup hermes gateway run --quiet > /probe/gw.out 2>&1 &); sleep 12; pgrep -af '[h]ermes_cli.main.*gateway' > /probe/gw.ps; echo gw-pgrep-rc=$?; cut -c1-120 /probe/gw.ps; head -c 300 /probe/gw.out; "
            + _chat("q3", url, _LIST).removeprefix(PRE),
            WALL_S,
        ),
        Probe(
            "q5-oneshot-gateway-running-call",
            "an MCP tool call with the gateway running: does the stub get called, what the stream shows",
            _chat("q5", url, _CALL, extra="-t terminal,stub"),
            WALL_S,
        ),
    )
