"""The Hermes probes (HR-probes P1-P15, A11), as data: (id, what it answers, shell command, timeout).

Every command runs INSIDE the disposable probe container, as root with HOME=/root, so nothing here
touches the host. No model key is passed: a probe that would need a model call is recorded as
needing one (``NEEDS_MODEL``) and stays unverified. ``/probe`` is the one mounted, fresh directory."""

from __future__ import annotations

HERMES = "/root/.hermes/hermes-agent"
PRE = "export PATH=/root/.local/bin:$PATH; cd /probe;"
STUB = r"""
import json, os, sys
LOG = "/probe/stub-mcp-log.jsonl"
def log(kind, obj):
    with open(LOG, "a") as f:
        f.write(json.dumps({"kind": kind, **obj}) + "\n")
log("start", {"argv": sys.argv, "cwd": os.getcwd(), "ddflow_agent": os.environ.get("DDFLOW_AGENT"), "env_keys": sorted(k for k in os.environ if "KEY" in k or "TOKEN" in k or k.startswith("HERMES"))})
for line in sys.stdin:
    try:
        req = json.loads(line)
    except Exception:
        continue
    log("request", {"req": req})
    m, i = req.get("method"), req.get("id")
    if m == "initialize":
        res = {"protocolVersion": req["params"].get("protocolVersion"), "capabilities": {"tools": {}}, "serverInfo": {"name": "stub", "version": "0"}}
    elif m == "tools/list":
        res = {"tools": [{"name": "echo", "description": "echo", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
    elif m == "tools/call":
        res = {"content": [{"type": "text", "text": "ok"}]}
    elif i is None:
        continue
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": i, "result": res}) + "\n"); sys.stdout.flush()
"""

#: id, answers, command, timeout seconds, needs_model
PROBES: list[tuple[str, str, str, int, bool]] = [
    ("p00-version", "exact version and build under test", f"{PRE} hermes --version", 60, False),
    ("p00-help", "top-level commands and global flags", f"{PRE} hermes --help", 60, False),
    ("p00-chat-help", "P2 --in, P4 --format, P6 --reasoning, P15 --max-turns, --query-file, --ignore-rules", f"{PRE} hermes chat --help", 60, False),
    ("p01-gateway-help", "P1/P11 gateway commands", f"{PRE} hermes gateway --help", 60, False),
    ("p01-oneshot-no-gateway-before", "P1 processes before a one-shot", f"{PRE} ps -eo pid,args | grep -i hermes | grep -v grep; echo ps-rc=$?", 30, False),
    ("p01-oneshot-nokey", "P1/P4/P11 one-shot with no provider in a NEW lane-private HERMES_HOME: first-run cost, warm run, stream-json shape, exit code, gateway side effects, disk per home",
     f"{PRE} export HERMES_HOME=/probe/hc$(date +%s); echo home=$HERMES_HOME; t0=$(date +%s%N); hermes chat --oneshot -Q --format stream-json -q 'reply ok' > /probe/h1.cold.out 2> /probe/h1.cold.err; echo cold-rc=$?; t1=$(date +%s%N); hermes chat --oneshot -Q --format stream-json -q 'reply ok' > /probe/h1.warm.out 2> /probe/h1.warm.err; echo warm-rc=$?; t2=$(date +%s.%N); echo cold-secs=$(echo \"$t1 - $t0\" | bc -l 2>/dev/null) warm-secs=$(echo \"$t2 - $t1\" | bc -l 2>/dev/null); echo --cold-out; cat /probe/h1.cold.out; echo --cold-err; cat /probe/h1.cold.err; echo --warm-out; cat /probe/h1.warm.out; echo --warm-err; cat /probe/h1.warm.err; du -sh /probe/h1; ps -eo pid,args | grep -i 'hermes.*gateway' | grep -v grep; echo gw-ps-rc=$?", 600, False),
    ("p01-z-nokey", "P4 -z exit code and output with no provider (warm home)",
     f"{PRE} export HERMES_HOME=/probe/h1; hermes -z 'reply ok'; echo rc=$?", 180, False),
    ("p01-parallel-two-homes", "P1/P11 two lanes in parallel, one HERMES_HOME each: processes and gateway side effects",
     f"{PRE} (HERMES_HOME=/probe/ha hermes chat --oneshot -Q --format stream-json -q 'ok' > /probe/ha.out 2>&1; echo rc=$? >> /probe/ha.out) & (HERMES_HOME=/probe/hb hermes chat --oneshot -Q --format stream-json -q 'ok' > /probe/hb.out 2>&1; echo rc=$? >> /probe/hb.out) & sleep 2; ps -eo pid,args | grep -i hermes | grep -v grep | cut -c1-160; wait; cat /probe/ha.out /probe/hb.out; ls -d /probe/h*", 240, False),
    ("p01-gateway-status", "P1 gateway status in a fresh home", f"{PRE} export HERMES_HOME=/probe/h1; hermes gateway status; echo rc=$?", 60, False),
    ("p03-terminal-env", "P3 backend choice per run: TERMINAL_ENV and a sandbox flag", f"{PRE} grep -rn 'TERMINAL_ENV' {HERMES} --include=*.py | head -12; hermes chat --help | grep -i -E 'sandbox|backend|terminal' ; echo grep-rc=$?", 60, False),
    ("p05-config-keys", "P5 memory, background skill review and curator switches and their defaults", f"{PRE} grep -n -E 'memory_enabled|user_profile_enabled|background_review|write_approval|curator|enabled' {HERMES}/hermes_cli/config_defaults.py | head -40", 60, False),
    ("p05-curator-help", "P5/P14 curator commands (lock)", f"{PRE} hermes curator --help; echo rc=$?", 60, False),
    ("p05-config-show", "P5/P15 the effective default config (a fresh home)", f"{PRE} export HERMES_HOME=/probe/h1; hermes config show 2>&1 | head -150", 60, False),
    ("p06-reasoning", "P6 reasoning-effort flag for chat", f"{PRE} hermes chat --help | grep -A3 -- '--reasoning'", 60, False),
    ("p08-mcp-help", "P8 hermes mcp commands", f"{PRE} hermes mcp --help; echo rc=$?", 60, False),
    ("p08-stub-mcp", "P8 does Hermes launch a stdio MCP server cleanly: protocol version, clientInfo, env, tool-name prefix",
     f"{PRE} export HERMES_HOME=/probe/h8; mkdir -p $HERMES_HOME; cat > /probe/stubmcp.py <<'PYEOF'\n{STUB}\nPYEOF\nhermes mcp add stub --command python3 --args /probe/stubmcp.py < /dev/null; echo add-rc=$?; hermes mcp list; echo list-rc=$?; hermes mcp test stub; echo test-rc=$?; cat $HERMES_HOME/config.yaml | head -40; echo ---log; cat /probe/stub-mcp-log.jsonl 2>&1 | head -30", 240, False),
    ("p08b-config-yaml-mcp", "P8 the lane way: mcp_servers written straight into a lane-private config.yaml with env: is the server launched, is env passed, protocol version and clientInfo, can `hermes mcp test` connect",
     f"{PRE} export HERMES_HOME=/probe/h8b; mkdir -p $HERMES_HOME; rm -f /probe/stub-mcp-log.jsonl; printf 'mcp_servers:\\n  stub:\\n    command: python3\\n    args: [/probe/stubmcp.py]\\n    env:\\n      DDFLOW_AGENT: lane-probe\\n' > $HERMES_HOME/config.yaml; cat $HERMES_HOME/config.yaml; hermes mcp list; echo list-rc=$?; hermes mcp test stub; echo test-rc=$?; echo ---log; cat /probe/stub-mcp-log.jsonl 2>&1 | head -12", 300, False),
    ("p09-exit-75", "P9 exit code 75 in the source", f"{PRE} grep -rn -E 'EX_TEMPFAIL|exit\\(75\\)|sys.exit\\(75|== 75|\\b75\\b.*requeue' {HERMES} --include=*.py | head -15", 90, False),
    ("p10-protected-files", "P10 protected-file handling in the source (AGENTS.md, skills, memory)", f"{PRE} grep -rn -i -E 'protected_files|PROTECTED_|protected file' {HERMES} --include=*.py | head -20", 90, False),
    ("p12-migrate", "P12 migrate versus import-agent", f"{PRE} hermes migrate --help; echo rc=$?; hermes import --help | head -8; hermes import-agent --help; echo import-agent-rc=$?", 60, False),
    ("p13-install-and-pypi", "P13 install script version pin and PyPI staleness",
     f"{PRE} curl -sS https://pypi.org/pypi/hermes-agent/json | grep -o '\"version\":\"[0-9.]*\"' | head -1; git ls-remote --tags https://github.com/NousResearch/hermes-agent.git 'refs/tags/v0.23.*' | tail -4; bash /probe/install.sh --help | head -12", 120, False),
    ("p14-skills", "P14 skill_manage and skills commands; curator lock", f"{PRE} hermes skills --help | head -30; grep -rn -E 'skill_manage' {HERMES} --include=*.py -l | head -5; grep -rn -E '\\.agents/skills' {HERMES} --include=*.py -l | head -5; hermes curator lock --help; echo rc=$?", 90, False),
    ("p15-max-turns", "P15 agent.max_turns default and the --max-turns flag", f"{PRE} grep -n -E 'max_turns|max_iterations' {HERMES}/hermes_cli/config_defaults.py | head; hermes chat --help | grep -B1 -A2 -- '--max-turns'", 60, False),
    ("p04-model-needed", "P4 tool_use events, usage and final message of a real turn; P7 usage-file vs stream-json cost; P2 effective cwd; P8 real tool call; context-file choice", "echo NEEDS_MODEL a real turn needs a model endpoint or key, not run", 5, True),
]  # fmt: skip
