#!/bin/bash
# Container probe of @github/copilot (P-agent-parity.descriptor-data.copilot, 2026-11-26). No model
# is called: the container has no route out (docker --internal network) and the only model endpoint is
# a canned OpenAI chat-completions stub on 127.0.0.1 inside it, reached as a BYOK provider
# (COPILOT_PROVIDER_BASE_URL) with COPILOT_OFFLINE=true: no GitHub login, no token. Usage: probe.sh <this directory: Dockerfile, fake_mcp.py, stub_openai.py,
# mcp-config.json>. The image installs the pinned npm package at build time (the only networked step).
# Every run gets its own work directory and its own container, network and image names; all three are
# removed on exit, and ones a killed run left behind are swept by the next run (label ddflow.probe.owner).
set -euo pipefail
SRC=$(realpath "${1:?the directory holding the Dockerfile and the probe files}")
BASE=$(realpath -m "${P:-.ddflow/local/probes-agents/copilot}")
RUN=$(date -u +%Y%m%dT%H%M%SZ)-$$
W="$BASE/runs/$RUN"
IMG="ddflow-probe-copilot:$RUN" NAME="ddflow-probe-copilot-$RUN" NET="ddflow-probe-copilot-net-$RUN"
mkdir -p "$W/out" "$W/probe/lanehome"
chmod 0777 "$W/probe" "$W/probe/lanehome"  # the container runs as uid 10001
cp "$SRC/fake_mcp.py" "$SRC/stub_openai.py" "$W/probe/"
cp "$SRC/mcp-config.json" "$W/probe/lanehome/mcp-config.json"
chmod a+r "$W/probe/"*.py "$W/probe/lanehome/mcp-config.json"

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; docker rmi "$IMG" >/dev/null 2>&1 || true; }
trap cleanup EXIT
OWNER="$(hostname):$$"
sweep() {
  local kind=$1 id owner tpl all=()
  [ "$kind" = container ] && all=(-a)  # a stopped container is listed only with -a
  for id in $(docker "$kind" ls "${all[@]}" -q --filter label=ddflow.probe=copilot 2>/dev/null); do
    case $kind in network) tpl='{{ index .Labels "ddflow.probe.owner" }}' ;; *) tpl='{{ index .Config.Labels "ddflow.probe.owner" }}' ;; esac
    owner=$(docker "$kind" inspect -f "$tpl" "$id" 2>/dev/null || true)
    [ "${owner%%:*}" = "$(hostname)" ] && ! kill -0 "${owner##*:}" 2>/dev/null || continue
    case $kind in container) docker rm -f "$id" ;; network) docker network rm "$id" ;; image) docker rmi -f "$id" ;; esac >/dev/null 2>&1 || true
  done
}
sweep container; sweep network; sweep image
LBL=(--label ddflow.probe=copilot --label "ddflow.probe.owner=$OWNER")
docker build -q "${LBL[@]}" -t "$IMG" "$SRC" >/dev/null
docker network create --internal "${LBL[@]}" "$NET" >/dev/null
docker run -d "${LBL[@]}" --name "$NAME" --network "$NET" --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --memory 4g --pids-limit 1024 -v "$W/probe":/probe -w /probe \
  "$IMG" sleep infinity >/dev/null

WT=/home/probe/wt
ENV=(-e COPILOT_HOME=/probe/lanehome -e COPILOT_PROVIDER_BASE_URL=http://127.0.0.1:8097/v1 -e COPILOT_PROVIDER_TYPE=openai -e COPILOT_OFFLINE=true -e COPILOT_AUTO_UPDATE=false)
X() { docker exec "$NAME" "$@"; }
XI() { docker exec -i "${ENV[@]}" -w "$WT" "$NAME" "$@"; }
rec() { local name=$1; shift; set +e; "$@" > "$W/out/$name.stdout" 2> "$W/out/$name.stderr"; echo "exit $?" > "$W/out/$name.exit"; set -e; }
keep() { if [ -s "$1" ]; then cp "$1" "$2"; else echo "not produced by this run" > "$2.missing"; fi; }
REQ="$W/probe/stub_req.jsonl"
mark() { if [ -f "$REQ" ]; then wc -l < "$REQ"; else echo 0; fi; }  # requests seen so far
# own <name> <from>: the generation requests appended since line <from>, i.e. the ones THIS probe made
own() { tail -n +"$(($2 + 1))" "$REQ" 2>/dev/null | grep '"path": "[^"]*chat/completions' > "$W/probe/req.$1.jsonl" || true; }

rec p00-version X copilot --version
rec p01-help X copilot --help
rec p02-help-env X copilot help environment
rec p03-help-perms X copilot help permissions
rec p06-help-mcp X copilot help mcp
docker exec -w /home/probe "$NAME" sh -c 'git config --global user.email p@x && git config --global user.name p \
  && mkdir main && cd main && git init -q && echo a > a && git add a && git commit -qm i && git worktree add -q "$1" -b lane' _ "$WT"

X python3 -c 'import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(("127.0.0.1", 8097)) else 1)' \
  || { echo "port 8097 is already taken in the container" >&2; exit 1; }
docker exec -d "$NAME" python3 /probe/stub_openai.py
ready=0
for _ in $(seq 1 30); do
  if X python3 -c 'import socket; socket.create_connection(("127.0.0.1", 8097), 1)' 2>/dev/null; then ready=1; break; fi
  sleep 1
done
[ "$ready" = 1 ] || { echo "the stub never listened on 8097: no stub evidence recorded" >&2; exit 1; }

M11=$(mark)
rec p11-home-stdin XI timeout 120 copilot --model probe-model --allow-all-tools --output-format json <<< "say ok"
keep "$W/probe/mcp_started.txt" "$W/out/p11-mcp-server-log.txt"
own p11 "$M11"
cat > "$W/probe/flag-mcp.json" < "$W/probe/lanehome/mcp-config.json"; chmod a+r "$W/probe/flag-mcp.json"
rec p12-flag-plainpath docker exec -i "${ENV[@]}" -e COPILOT_HOME=/home/probe/emptyhome -w "$WT" "$NAME" \
  timeout 120 copilot --model probe-model --allow-all-tools --output-format json --additional-mcp-config /probe/flag-mcp.json -p "say ok"
rec p12b-flag-atpath docker exec -i "${ENV[@]}" -e COPILOT_HOME=/home/probe/emptyhome -w "$WT" "$NAME" \
  timeout 120 copilot --model probe-model --allow-all-tools --output-format json --additional-mcp-config @/probe/flag-mcp.json -p "say ok"
SID=$(python3 -I -c 'import json,sys
for line in open(sys.argv[1]):
    e = json.loads(line)
    if e.get("type") == "session.start": print(e["data"]["sessionId"]); break' "$W/out/p11-home-stdin.stdout" 2>/dev/null || true)
if [ -z "$SID" ]; then echo "p11 printed no session.start: resume probe p13 skipped" > "$W/out/p13-resume.missing"; else
  rec p13-resume XI timeout 120 copilot --model probe-model --allow-all-tools --output-format json --resume "$SID" <<< "again"
fi
rec p14-badflag XI timeout 60 copilot --bogus-flag <<< "x"
M15=$(mark)
rec p15-scoped XI timeout 120 copilot --model probe-model --allow-tool write --allow-tool shell --allow-tool ddflow \
  --deny-tool 'shell(git push)' --output-format json <<< "say ok"
own p15 "$M15"
rec p16-p-flag XI timeout 120 copilot --model probe-model --allow-all-tools --output-format json -p "say ok"
python3 -I - "$W/probe/req.p11.jsonl" "$W/out/p20-offered-tools.json" <<'PY' || echo "no stub requests" > "$W/out/p20-offered-tools.json.missing"
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1])]
if not rows:
    raise SystemExit("p11 made no request of its own")
body = json.loads(rows[-1]["body"])
json.dump({"path": rows[-1]["path"], "tools": [t["function"]["name"] for t in body.get("tools", [])]},
          open(sys.argv[2], "w"), indent=1)
PY
echo "evidence: $W/out"
