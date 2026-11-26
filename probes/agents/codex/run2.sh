#!/bin/bash
P=${P:-.ddflow/local/probes-agents/codex}  # the git-ignored probe workspace
set -u
mkdir -p "$P/out" "$P/probe"
X() { docker exec -e CODEX_HOME=/probe/lanehome -w /probe/repo ddflow-probe-codex "$@"; }
docker exec -w /probe/repo ddflow-probe-codex sh -c 'git init -q . && git config user.email p@x && git config user.name p && echo hi > a.txt && git add a.txt && git commit -qm init && echo ok' > $P/out/p10-repo.txt 2>&1
X codex mcp list > $P/out/p11-mcp-list.txt 2>&1; echo "exit $?" >> $P/out/p11-mcp-list.txt
X codex mcp get ddflow --json > $P/out/p12-mcp-get.txt 2>&1; echo "exit $?" >> $P/out/p12-mcp-get.txt
# no auth, no network route: exec must fail without any model call; records parse order, stdin and exit code
docker exec -i -e CODEX_HOME=/probe/lanehome -w /probe/repo ddflow-probe-codex timeout 60 codex exec --model probe-model --sandbox workspace-write --json < <(echo "say ok") > $P/out/p13-exec-noauth.stdout 2> $P/out/p13-exec-noauth.stderr; echo "exit $?" > $P/out/p13-exec-noauth.exit
