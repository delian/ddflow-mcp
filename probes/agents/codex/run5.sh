#!/bin/bash
P=${P:-.ddflow/local/probes-agents/codex}  # the git-ignored probe workspace; TID is the thread_id of p17
set -u
mkdir -p "$P/out" "$P/probe"
: "${TID:?set TID to the thread_id that p17 printed}"
docker exec -i -e CODEX_HOME=/probe/lanehome -w /home/probe/wt ddflow-probe-codex timeout 90 codex exec -c model_provider=stub -c 'model_providers.stub={name="stub",base_url="http://127.0.0.1:8099/v1",wire_api="responses",supports_websockets=false}' --model probe-model --json resume $TID - < <(echo "again") > $P/out/p18-resume-stub.stdout 2> $P/out/p18-resume-stub.stderr; echo "exit $?" > $P/out/p18-resume-stub.exit
docker exec -i -e CODEX_HOME=/probe/lanehome -w /home/probe/wt ddflow-probe-codex timeout 90 codex exec -c model_provider=stub -c 'model_providers.stub={name="stub",base_url="http://127.0.0.1:8099/v1",wire_api="responses",supports_websockets=false}' --model probe-model --json --resume $TID < <(echo "again") > $P/out/p19-resume-flag.stdout 2> $P/out/p19-resume-flag.stderr; echo "exit $?" > $P/out/p19-resume-flag.exit
