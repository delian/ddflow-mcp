#!/bin/bash
# Which variables does codex exec read for its endpoint and key? (fix-B7921b946e6, 2026-11-27; codex probe
# consent D-any-to-any-answers-2026-11-26). No model: --internal network, a canned stub on 127.0.0.1 that
# records only WHICH placeholder credential arrived (never a value). Usage: probe_env.sh <codex src dir>
set -euo pipefail
SRC=$(realpath "$1")
HERE=$(cd "$(dirname "$0")" && pwd)
BASE=$(realpath -m "${P:-.ddflow/local/probes-agents/codex-env}")
RUN=$(date -u +%Y%m%dT%H%M%SZ)-$$
W="$BASE/runs/$RUN"
IMG="ddflow-probe-codexenv:$RUN" NAME="ddflow-probe-codexenv-$RUN" NET="ddflow-probe-codexenv-net-$RUN"
mkdir -p "$W/out" "$W/probe/home"
chmod -R 0777 "$W/probe"
cp "$HERE/stub_env.py" "$W/probe/"; chmod a+r "$W/probe/stub_env.py"
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; docker rmi "$IMG" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker build -q -t "$IMG" "$SRC" >/dev/null
docker network create --internal "$NET" >/dev/null
docker run -d --name "$NAME" --network "$NET" --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges \
  --memory 4g --pids-limit 1024 -v "$W/probe":/probe -w /probe "$IMG" sleep infinity >/dev/null
docker exec -w /home/probe "$NAME" sh -c 'git config --global user.email p@x && git config --global user.name p && mkdir r && cd r && git init -q && echo a > a && git add a && git commit -qm i'
docker exec -d "$NAME" python3 /probe/stub_env.py 8101
ready=0
for _ in $(seq 1 30); do
  if docker exec "$NAME" python3 -c 'import socket; socket.create_connection(("127.0.0.1", 8101), 1)' 2>/dev/null; then ready=1; break; fi
  sleep 1
done
[ "$ready" = 1 ] || { echo "the stub never listened on 8101: no evidence recorded" >&2; exit 1; }
rec() { local name=$1; shift; set +e; "$@" > "$W/out/$name.stdout" 2> "$W/out/$name.stderr"; echo "exit $?" > "$W/out/$name.exit"; set -e; }
mark() { wc -l < "$W/probe/env_requests.jsonl" 2>/dev/null || echo 0; }
own() { tail -n +"$(($2 + 1))" "$W/probe/env_requests.jsonl" 2>/dev/null > "$W/out/$1-requests.jsonl" || true; }
RUNX() { docker exec -i -e CODEX_HOME=/probe/home -w /home/probe/r "$@" "$NAME" timeout 60 codex exec --model probe-model --sandbox read-only --json; }
RUNC() { docker exec -i -e CODEX_HOME=/probe/home -w /home/probe/r "$@" "$NAME" timeout 60 codex exec -c model_provider=r -c "$CFG" --model probe-model --sandbox read-only --json; }

M=$(mark); rec e1-openai-base-openai-key RUNX -e OPENAI_BASE_URL=http://127.0.0.1:8101/v1 -e OPENAI_API_KEY=probe-openai-placeholder <<< "say ok"; own e1 "$M"
M=$(mark); rec e2-openai-base-codex-key RUNX -e OPENAI_BASE_URL=http://127.0.0.1:8101/v1 -e CODEX_API_KEY=probe-codex-placeholder <<< "say ok"; own e2 "$M"
M=$(mark); rec e3-openai-base-both-keys RUNX -e OPENAI_BASE_URL=http://127.0.0.1:8101/v1 -e OPENAI_API_KEY=probe-openai-placeholder -e CODEX_API_KEY=probe-codex-placeholder <<< "say ok"; own e3 "$M"
# the config route: a custom provider whose env_key names the variable codex reads the key from
CFG='model_providers.r={name="ddflow route",base_url="http://127.0.0.1:8101/v1",env_key="CODEX_API_KEY",wire_api="responses"}'
M=$(mark); rec e4-config-provider-env-key RUNC -e CODEX_API_KEY=probe-codex-placeholder <<< "say ok" ; own e4 "$M"
docker exec "$NAME" codex --version > "$W/out/version.txt" 2>&1 || true
echo "evidence: $W/out"
