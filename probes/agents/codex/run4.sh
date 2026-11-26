#!/bin/bash
P=${P:-.ddflow/local/probes-agents/codex}  # the git-ignored probe workspace
set -u
mkdir -p "$P/out" "$P/probe"
docker exec ddflow-probe-codex pkill -f stub_responses.py; sleep 1  # never talk to a stale stub
docker exec -d ddflow-probe-codex python3 /probe/stub_responses.py
for _ in $(seq 1 30); do docker exec ddflow-probe-codex python3 -c "import socket; socket.create_connection(('127.0.0.1', 8099), 1)" 2>/dev/null && break; sleep 1; done
docker exec -i -e CODEX_HOME=/probe/lanehome -w /home/probe/wt ddflow-probe-codex timeout 90 codex exec -c model_provider=stub -c 'model_providers.stub={name="stub",base_url="http://127.0.0.1:8099/v1",wire_api="responses",supports_websockets=false}' --model probe-model --sandbox workspace-write --json < <(echo "say ok") > $P/out/p17-exec-stub.stdout 2> $P/out/p17-exec-stub.stderr; echo "exit $?" > $P/out/p17-exec-stub.exit
