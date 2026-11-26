#!/bin/bash
P=${P:-.ddflow/local/probes-agents/codex}  # the git-ignored probe workspace
docker exec -d ddflow-probe-codex python3 /probe/stub_responses.py
sleep 1
docker exec -i -e CODEX_HOME=/probe/lanehome -w /home/probe/wt ddflow-probe-codex timeout 90 codex exec -c model_provider=stub -c 'model_providers.stub={name="stub",base_url="http://127.0.0.1:8099/v1",wire_api="responses",supports_websockets=false}' --model probe-model --sandbox workspace-write --json < <(echo "say ok") > $P/out/p17-exec-stub.stdout 2> $P/out/p17-exec-stub.stderr; echo "exit $?" > $P/out/p17-exec-stub.exit
