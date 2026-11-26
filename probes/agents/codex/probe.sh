#!/bin/bash
# Container probe of codex-cli (P-agent-parity.descriptor-data.codex, 2026-11-26). No model is called:
# the container has no route out (docker --internal network) and the only model endpoint is a canned
# stub on 127.0.0.1 inside it. Usage: probe.sh <dir holding codex, Dockerfile, *.py, config.toml>
# Evidence lands in $P/out; everything it creates is removed on exit.
set -euo pipefail
SRC=$(realpath "${1:?the directory holding the verified codex binary, the Dockerfile and the probe files}")
P=$(realpath -m "${P:-.ddflow/local/probes-agents/codex}")
IMG=ddflow-probe-codex:0.172.0 NAME=ddflow-probe-codex NET=ddflow-probe-codex-net
mkdir -p "$P/out" "$P/probe/lanehome"
chmod 0777 "$P/probe" "$P/probe/lanehome"  # the container runs as uid 10001, not the host user
cp "$SRC/fake_mcp.py" "$SRC/stub_responses.py" "$P/probe/"
cp "$SRC/config.toml" "$P/probe/lanehome/config.toml"
chmod a+r "$P/probe/"*.py "$P/probe/lanehome/config.toml"

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; docker rmi "$IMG" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup  # a leftover container, network or image from an earlier run is never reused
docker build -q -t "$IMG" "$SRC" >/dev/null
docker network create --internal "$NET" >/dev/null
docker run -d --name "$NAME" --network "$NET" --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --memory 4g --pids-limit 1024 -v "$P/probe":/probe -w /probe \
  "$IMG" sleep infinity >/dev/null

X() { docker exec "$NAME" "$@"; }
XI() { docker exec -i -e CODEX_HOME=/probe/lanehome -w /home/probe/wt "$NAME" "$@"; }
rec() { local name=$1; shift; set +e; "$@" > "$P/out/$name.stdout" 2> "$P/out/$name.stderr"; echo "exit $?" > "$P/out/$name.exit"; set -e; }

rec p00-version X codex --version
rec p01-help X codex --help
rec p02-exec-help X codex exec --help
rec p03-resume-help X codex exec resume --help
rec p05-sandbox-help X codex sandbox --help
rec p06-dns X getent hosts api.openai.com
rec p06-tcp X python3 -c 'import socket; socket.create_connection(("1.1.1.1", 443), 3)'
X sh -c 'git config --global user.email p@x && git config --global user.name p && mkdir -p main && cd main \
  && git init -q && echo a > a && git add a && git commit -qm i && git worktree add -q ../wt -b lane'
rec p11-mcp-list XI codex mcp list
rec p12-mcp-get XI codex mcp get ddflow --json
rec p13-exec-noauth XI timeout 60 codex exec --model probe-model --sandbox workspace-write --json <<< "say ok"
rec p16-sandbox-wt-commit docker exec -w /home/probe/wt "$NAME" sh -c 'echo b > b; codex sandbox -c sandbox_mode=workspace-write -- sh -c "git add b && git commit -qm b"'

# the canned stub: start it, and refuse to go on unless THIS process answers
X python3 -c 'import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(("127.0.0.1", 8099)) else 1)' \
  || { echo "port 8099 is already taken in the container" >&2; exit 1; }
docker exec -d "$NAME" python3 /probe/stub_responses.py
ready=0
for _ in $(seq 1 30); do
  if X python3 -c 'import socket; socket.create_connection(("127.0.0.1", 8099), 1)' 2>/dev/null; then ready=1; break; fi
  sleep 1
done
[ "$ready" = 1 ] || { echo "the stub never listened on 8099: no stub evidence recorded" >&2; exit 1; }
STUB=(-c model_provider=stub -c 'model_providers.stub={name="stub",base_url="http://127.0.0.1:8099/v1",wire_api="responses",supports_websockets=false}')
rec p17-exec-stub XI timeout 90 codex exec "${STUB[@]}" --model probe-model --sandbox workspace-write --json <<< "say ok"
TID=$(python3 -I -c 'import json,sys; print(json.loads(open(sys.argv[1]).readline())["thread_id"])' "$P/out/p17-exec-stub.stdout")
rec p18-resume-stub XI timeout 90 codex exec "${STUB[@]}" --model probe-model --json resume "$TID" - <<< "again"
rec p19-resume-flag XI timeout 90 codex exec "${STUB[@]}" --model probe-model --json --resume "$TID" <<< "again"
cp "$P/probe/mcp_started.txt" "$P/out/p13-mcp-server-log.txt"
cp "$P/probe/stub_req.jsonl" "$P/out/p17-stub-requests.jsonl"  # the tool list the model was offered
# p14 (no route: still waiting after 400 s) is long; run it by hand: XI timeout 400 codex exec ... --json
