#!/bin/bash
# Container probe of codex-cli (P-agent-parity.descriptor-data.codex, 2026-11-26). No model is called:
# the container has no route out (docker --internal network) and the only model endpoint is a canned
# stub on 127.0.0.1 inside it. Usage: probe.sh <dir holding the verified codex binary and this directory's
# Dockerfile, fake_mcp.py, stub_responses.py, config.toml>. Every run gets its own work directory and its
# own container, network and image names, so runs never share state; all three are removed on exit,
# and ones a killed run left behind are swept by the next run (label ddflow.probe.owner).
set -euo pipefail
SRC=$(realpath "${1:?the directory holding the verified codex binary and the probe files}")
BASE=$(realpath -m "${P:-.ddflow/local/probes-agents/codex}")
RUN=$(date -u +%Y%m%dT%H%M%SZ)-$$
W="$BASE/runs/$RUN"  # this run's evidence (out/) and the mount (probe/), never reused
IMG="ddflow-probe-codex:$RUN" NAME="ddflow-probe-codex-$RUN" NET="ddflow-probe-codex-net-$RUN"
mkdir -p "$W/out" "$W/probe/lanehome"
chmod 0777 "$W/probe" "$W/probe/lanehome"  # the container runs as uid 10001, not the host user
cp "$SRC/fake_mcp.py" "$SRC/stub_responses.py" "$W/probe/"
cp "$SRC/config.toml" "$W/probe/lanehome/config.toml"
chmod a+r "$W/probe/"*.py "$W/probe/lanehome/config.toml"

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; docker rmi "$IMG" >/dev/null 2>&1 || true; }
trap cleanup EXIT
# A run killed past its trap (SIGKILL, reboot) leaves its own names behind: every object carries the
# label ddflow.probe.owner=<host>:<pid>, and an object whose owner pid no longer runs on this host is swept.
OWNER="$(hostname):$$"
sweep() {
  local kind=$1 id owner tpl
  local all=(); [ "$kind" = container ] && all=(-a)  # a stopped container is listed only with -a
  for id in $(docker "$kind" ls "${all[@]}" -q --filter label=ddflow.probe=codex 2>/dev/null); do
    case $kind in network) tpl='{{ index .Labels "ddflow.probe.owner" }}' ;; *) tpl='{{ index .Config.Labels "ddflow.probe.owner" }}' ;; esac
    owner=$(docker "$kind" inspect -f "$tpl" "$id" 2>/dev/null || true)
    [ "${owner%%:*}" = "$(hostname)" ] && ! kill -0 "${owner##*:}" 2>/dev/null || continue
    case $kind in container) docker rm -f "$id" ;; network) docker network rm "$id" ;; image) docker rmi -f "$id" ;; esac >/dev/null 2>&1 || true
  done
}
sweep container; sweep network; sweep image
LBL=(--label ddflow.probe=codex --label "ddflow.probe.owner=$OWNER")
docker build -q "${LBL[@]}" -t "$IMG" "$SRC" >/dev/null
docker network create --internal "${LBL[@]}" "$NET" >/dev/null
docker run -d "${LBL[@]}" --name "$NAME" --network "$NET" --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --memory 4g --pids-limit 1024 -v "$W/probe":/probe -w /probe \
  "$IMG" sleep infinity >/dev/null

WT=/home/probe/wt  # the lane worktree (its main checkout is /home/probe/main), inside the container only
X() { docker exec "$NAME" "$@"; }
XI() { docker exec -i -e CODEX_HOME=/probe/lanehome -w "$WT" "$NAME" "$@"; }
rec() { local name=$1; shift; set +e; "$@" > "$W/out/$name.stdout" 2> "$W/out/$name.stderr"; echo "exit $?" > "$W/out/$name.exit"; set -e; }
keep() { if [ -s "$1" ]; then cp "$1" "$2"; else echo "not produced by this run" > "$2.missing"; fi; }

rec p00-version X codex --version
rec p01-help X codex --help
rec p02-exec-help X codex exec --help
rec p03-resume-help X codex exec resume --help
rec p05-sandbox-help X codex sandbox --help
rec p06-dns X getent hosts api.openai.com
rec p06-tcp X python3 -c 'import socket; socket.create_connection(("1.1.1.1", 443), 3)'
docker exec -w /home/probe "$NAME" sh -c 'git config --global user.email p@x && git config --global user.name p \
  && mkdir main && cd main && git init -q && echo a > a && git add a && git commit -qm i && git worktree add -q "$1" -b lane' _ "$WT"
rec p11-mcp-list XI codex mcp list
rec p12-mcp-get XI codex mcp get ddflow --json
rec p13-exec-noauth XI timeout 60 codex exec --model probe-model --sandbox workspace-write --json <<< "say ok"
keep "$W/probe/mcp_started.txt" "$W/out/p13-mcp-server-log.txt"
rec p16-sandbox-wt-commit docker exec -w "$WT" "$NAME" sh -c 'echo b > b; codex sandbox -c sandbox_mode=workspace-write -- sh -c "git add b && git commit -qm b"'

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
keep "$W/probe/stub_req.jsonl" "$W/out/p17-stub-requests.jsonl"  # the tool list the model was offered
TID=$(python3 -I -c 'import json,sys
for line in open(sys.argv[1]):
    e = json.loads(line)
    if e.get("type") == "thread.started": print(e["thread_id"]); break' "$W/out/p17-exec-stub.stdout" 2>/dev/null || true)
if [ -z "$TID" ]; then echo "p17 printed no thread.started: resume probes p18/p19 skipped" > "$W/out/p18-resume-stub.missing"; else
  rec p18-resume-stub XI timeout 90 codex exec "${STUB[@]}" --model probe-model --json resume "$TID" - <<< "again"
  rec p19-resume-flag XI timeout 90 codex exec "${STUB[@]}" --model probe-model --json --resume "$TID" <<< "again"
fi
echo "evidence: $W/out"
# p14 (no route: still waiting after 400 s) is long; by hand: XI timeout 400 codex exec --model m --json <<< hi
