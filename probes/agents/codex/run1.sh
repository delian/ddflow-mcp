#!/bin/bash
P=${P:-.ddflow/local/probes-agents/codex}  # the git-ignored probe workspace
X() { docker exec ddflow-probe-codex "$@"; }
X codex --version > $P/out/p00-version.txt 2>&1
X codex --help > $P/out/p01-help.txt 2>&1
X codex exec --help > $P/out/p02-exec-help.txt 2>&1
X codex exec resume --help > $P/out/p03-resume-help.txt 2>&1
X codex mcp --help > $P/out/p04-mcp-help.txt 2>&1
X codex sandbox --help > $P/out/p05-sandbox-help.txt 2>&1
X sh -c 'getent hosts api.openai.com; python3 -c "import socket;socket.create_connection((\"1.1.1.1\",443),3)"' > $P/out/p06-netcheck.txt 2>&1
echo "exit $?" >> $P/out/p06-netcheck.txt
