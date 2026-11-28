#!/bin/bash
# Container probe of the Cursor CLI (XA-cursor-door-probe, 2026-11-27; consent D-cursor-probe-consent-2026-11-27).
# No model is called and no login exists: the container has no route out (docker --internal network)
# and nothing of the operator's home or keys is mounted. Usage: probe.sh <dir holding this directory's
# Dockerfile, fake_mcp.py, mcp.json and the downloaded agent-cli-package.tar.gz>. Every run gets its own
# work directory and its own container, network and image names; all three are removed on exit, and
# ones a killed run left behind are swept by the next run (label ddflow.probe.owner).
set -euo pipefail
SRC=$(realpath "${1:?the directory holding the Dockerfile, the probe files and the agent tarball}")
BASE=$(realpath -m "${P:-.ddflow/local/probes-agents/cursor}")
RUN=$(date -u +%Y%m%dT%H%M%SZ)-$$
W="$BASE/runs/$RUN"
IMG="ddflow-probe-cursor:$RUN" NAME="ddflow-probe-cursor-$RUN" NET="ddflow-probe-cursor-net-$RUN"
mkdir -p "$W/out" "$W/probe/cfgdir" "$W/probe/home2/.cursor"
chmod -R 0777 "$W/probe"  # the container runs as uid 10001, not the host user
cp "$SRC/fake_mcp.py" "$W/probe/"
cp "$SRC/mcp.json" "$W/probe/cfgdir/mcp.json"          # the candidate door: CURSOR_CONFIG_DIR/mcp.json
cp "$SRC/mcp.json" "$W/probe/home2/.cursor/mcp.json"   # the control: HOME/.cursor/mcp.json
chmod -R a+rX "$W/probe"

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; docker rmi "$IMG" >/dev/null 2>&1 || true; }
trap cleanup EXIT
OWNER="$(hostname):$$"
sweep() {
  local kind=$1 id owner tpl all=""
  [ "$kind" = container ] && all="-a"  # a stopped container is listed only with -a (no array: bash 3.2 + set -u)
  for id in $(docker "$kind" ls $all -q --filter label=ddflow.probe=cursor 2>/dev/null); do
    case $kind in network) tpl='{{ index .Labels "ddflow.probe.owner" }}' ;; *) tpl='{{ index .Config.Labels "ddflow.probe.owner" }}' ;; esac
    owner=$(docker "$kind" inspect -f "$tpl" "$id" 2>/dev/null || true)
    [ "${owner%%:*}" = "$(hostname)" ] && ! kill -0 "${owner##*:}" 2>/dev/null || continue
    case $kind in container) docker rm -f "$id" ;; network) docker network rm "$id" ;; image) docker rmi -f "$id" ;; esac >/dev/null 2>&1 || true
  done
}
sweep container; sweep network; sweep image
LBL=(--label ddflow.probe=cursor --label "ddflow.probe.owner=$OWNER")
docker build -q "${LBL[@]}" -t "$IMG" "$SRC" >/dev/null
docker network create --internal "${LBL[@]}" "$NET" >/dev/null
docker run -d "${LBL[@]}" --name "$NAME" --network "$NET" --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --memory 4g --pids-limit 1024 -v "$W/probe":/probe -w /probe \
  "$IMG" sleep infinity >/dev/null

WT=/home/probe/wt
X() { docker exec "$NAME" "$@"; }
rec() { local name=$1; shift; set +e; "$@" > "$W/out/$name.stdout" 2> "$W/out/$name.stderr"; echo "exit $?" > "$W/out/$name.exit"; set -e; }
log() { cp "$W/probe/mcp_started.txt" "$W/out/$1-mcp-server-log.txt" 2>/dev/null || echo "the fake MCP server was not started" > "$W/out/$1-mcp-server-log.txt.missing"; rm -f "$W/probe/mcp_started.txt"; }

rec p00-version X agent --version
rec p01-help X agent --help
rec p02-mcp-help X agent mcp --help
docker exec -w /home/probe "$NAME" sh -c 'git config --global user.email p@x && git config --global user.name p \
  && mkdir main && cd main && git init -q && echo a > a && git add a && git commit -qm i && git worktree add -q "$1" -b lane' _ "$WT"

# the candidate door: CURSOR_CONFIG_DIR points at a dir whose mcp.json holds only ddflow's server
rec p10-mcp-list-configdir docker exec -e CURSOR_CONFIG_DIR=/probe/cfgdir -w "$WT" "$NAME" timeout 60 agent mcp list
log p10
# the control: HOME/.cursor/mcp.json (the documented global file)
rec p11-mcp-list-home docker exec -e HOME=/probe/home2 -w "$WT" "$NAME" timeout 60 agent mcp list
log p11
# a headless run with no login and no network: what it does with stdin, the door and the exit code
rec p12-print-configdir docker exec -i -e CURSOR_CONFIG_DIR=/probe/cfgdir -w "$WT" "$NAME" \
  timeout 90 agent -p --trust --approve-mcps --output-format stream-json <<< "say ok"
log p12
rec p13-print-home docker exec -i -e HOME=/probe/home2 -w "$WT" "$NAME" \
  timeout 90 agent -p --trust --approve-mcps --output-format stream-json <<< "say ok"
log p13
rec p14-badflag X timeout 60 agent --bogus-flag
X sh -c 'ls -la /probe/cfgdir /probe/home2/.cursor 2>&1' > "$W/out/p15-files-after.txt" 2>&1 || true
echo "evidence: $W/out"
