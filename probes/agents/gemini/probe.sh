#!/bin/bash
# Container probe of @google/gemini-cli (P-agent-parity.descriptor-data.gemini, 2026-11-26). No model
# is called: the container has no route out (docker --internal network) and the only model endpoint is
# a canned Gemini-API stub on 127.0.0.1 inside it (GOOGLE_GEMINI_BASE_URL); GEMINI_API_KEY holds a
# placeholder string. Usage: probe.sh <this directory: Dockerfile, fake_mcp.py, stub_gemini.py,
# settings.json>. The image installs the pinned npm package at build time (the only networked step).
# Every run gets its own work directory and its own container, network and image names; all three are
# removed on exit, and ones a killed run left behind are swept by the next run (label ddflow.probe.owner).
set -euo pipefail
SRC=$(realpath "${1:?the directory holding the Dockerfile and the probe files}")
BASE=$(realpath -m "${P:-.ddflow/local/probes-agents/gemini}")
RUN=$(date -u +%Y%m%dT%H%M%SZ)-$$
W="$BASE/runs/$RUN"
IMG="ddflow-probe-gemini:$RUN" NAME="ddflow-probe-gemini-$RUN" NET="ddflow-probe-gemini-net-$RUN"
mkdir -p "$W/out" "$W/probe/lanehome/.gemini"
chmod 0777 "$W/probe" "$W/probe/lanehome" "$W/probe/lanehome/.gemini"  # the container runs as uid 10001
cp "$SRC/fake_mcp.py" "$SRC/stub_gemini.py" "$W/probe/"
cp "$SRC/settings.json" "$W/probe/lanehome/.gemini/settings.json"
chmod a+r "$W/probe/"*.py "$W/probe/lanehome/.gemini/settings.json"

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; docker rmi "$IMG" >/dev/null 2>&1 || true; }
trap cleanup EXIT
OWNER="$(hostname):$$"
sweep() {
  local kind=$1 id owner tpl all=()
  [ "$kind" = container ] && all=(-a)  # a stopped container is listed only with -a
  for id in $(docker "$kind" ls "${all[@]}" -q --filter label=ddflow.probe=gemini 2>/dev/null); do
    case $kind in network) tpl='{{ index .Labels "ddflow.probe.owner" }}' ;; *) tpl='{{ index .Config.Labels "ddflow.probe.owner" }}' ;; esac
    owner=$(docker "$kind" inspect -f "$tpl" "$id" 2>/dev/null || true)
    [ "${owner%%:*}" = "$(hostname)" ] && ! kill -0 "${owner##*:}" 2>/dev/null || continue
    case $kind in container) docker rm -f "$id" ;; network) docker network rm "$id" ;; image) docker rmi -f "$id" ;; esac >/dev/null 2>&1 || true
  done
}
sweep container; sweep network; sweep image
LBL=(--label ddflow.probe=gemini --label "ddflow.probe.owner=$OWNER")
docker build -q "${LBL[@]}" -t "$IMG" "$SRC" >/dev/null
docker network create --internal "${LBL[@]}" "$NET" >/dev/null
docker run -d "${LBL[@]}" --name "$NAME" --network "$NET" --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --memory 4g --pids-limit 1024 -v "$W/probe":/probe -w /probe \
  "$IMG" sleep infinity >/dev/null

WT=/home/probe/wt
ENV=(-e GEMINI_CLI_HOME=/probe/lanehome -e GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:8098 -e GEMINI_API_KEY=probe-placeholder)
X() { docker exec "$NAME" "$@"; }
XI() { docker exec -i "${ENV[@]}" -w "$WT" "$NAME" "$@"; }
XC() { docker exec "${ENV[@]}" -w "$WT" "$NAME" sh -c "$1 < /dev/null"; }  # stdin closed, positional prompt
rec() { local name=$1; shift; set +e; "$@" > "$W/out/$name.stdout" 2> "$W/out/$name.stderr"; echo "exit $?" > "$W/out/$name.exit"; set -e; }
keep() { if [ -s "$1" ]; then cp "$1" "$2"; else echo "not produced by this run" > "$2.missing"; fi; }
REQ="$W/probe/stub_req.jsonl"
mark() { if [ -f "$REQ" ]; then wc -l < "$REQ"; else echo 0; fi; }  # requests seen so far
# own <name> <from>: the generation requests appended since line <from>, i.e. the ones THIS probe made
own() { tail -n +"$(($2 + 1))" "$REQ" 2>/dev/null | grep '"path": "[^"]*streamGenerateContent' > "$W/probe/req.$1.jsonl" || true; }

rec p00-version X gemini --version
rec p01-help X gemini --help
rec p02-mcp-help X gemini mcp --help
docker exec -w /home/probe "$NAME" sh -c 'git config --global user.email p@x && git config --global user.name p \
  && mkdir main && cd main && git init -q && echo a > a && git add a && git commit -qm i && git worktree add -q "$1" -b lane' _ "$WT"
rec p11-mcp-list-untrusted XI timeout 60 gemini mcp list
rec p12-mcp-list-trusted docker exec "${ENV[@]}" -e GEMINI_CLI_TRUST_WORKSPACE=true -w "$WT" "$NAME" timeout 60 gemini mcp list

X python3 -c 'import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(("127.0.0.1", 8098)) else 1)' \
  || { echo "port 8098 is already taken in the container" >&2; exit 1; }
docker exec -d "$NAME" python3 /probe/stub_gemini.py
ready=0
for _ in $(seq 1 30); do
  if X python3 -c 'import socket; socket.create_connection(("127.0.0.1", 8098), 1)' 2>/dev/null; then ready=1; break; fi
  sleep 1
done
[ "$ready" = 1 ] || { echo "the stub never listened on 8098: no stub evidence recorded" >&2; exit 1; }

# p13: a lane home WITHOUT security.auth.selectedType (only ddflow's server): the auth refusal
mkdir -p "$W/probe/lanehome-noauth/.gemini"; chmod -R 0777 "$W/probe/lanehome-noauth"
python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); d.pop("security", None); json.dump(d, open(sys.argv[2], "w"))' \
  "$SRC/settings.json" "$W/probe/lanehome-noauth/.gemini/settings.json"
chmod a+r "$W/probe/lanehome-noauth/.gemini/settings.json"
rec p13-stub-noauth docker exec -i "${ENV[@]}" -e GEMINI_CLI_HOME=/probe/lanehome-noauth -w "$WT" "$NAME" timeout 120 gemini --skip-trust -m probe-model -o stream-json <<< "say ok"
M14=$(mark)
rec p14-stub-stdin XI timeout 120 gemini --skip-trust -m probe-model --approval-mode auto_edit -o stream-json <<< "say ok"
keep "$W/probe/mcp_started.txt" "$W/out/p14-mcp-server-log.txt"
own p14 "$M14"
rec p16-untrusted XI timeout 120 gemini -m probe-model --approval-mode auto_edit -o stream-json <<< "say ok"
rec p17-badflag XI timeout 60 gemini --bogus-flag -o stream-json <<< "x"
M18=$(mark)
rec p18-yolo XI timeout 120 gemini --skip-trust -m probe-model --approval-mode yolo -o stream-json <<< "say ok"
own p18 "$M18"
rec p19-positional XC 'timeout 60 gemini --skip-trust -m probe-model -o stream-json "say ok"'
rec p20-p-empty XI timeout 60 gemini -p "" --skip-trust -m probe-model -o stream-json <<< "say ok"
rec p21-p-brief XC 'timeout 60 gemini --skip-trust -m probe-model -o stream-json -p "say ok"'
SID=$(python3 -I -c 'import json,sys
for line in open(sys.argv[1]):
    e = json.loads(line)
    if e.get("type") == "init": print(e["session_id"]); break' "$W/out/p14-stub-stdin.stdout" 2>/dev/null || true)
if [ -z "$SID" ]; then echo "p14 printed no init: resume probe p15 skipped" > "$W/out/p15-resume.missing"; else
  rec p15-resume XI timeout 120 gemini --skip-trust -m probe-model --approval-mode auto_edit -o stream-json --resume "$SID" <<< "again"
fi
# the tool names each request offered the model: auto_edit (p14) against yolo (p18, the last request)
python3 -I - "$W/probe/req.p14.jsonl" "$W/probe/req.p18.jsonl" "$W/out/p22-offered-tools.json" <<'PY' || echo "no stub requests" > "$W/out/p22-offered-tools.json.missing"
import json, sys
def names(path):
    rows = [json.loads(line) for line in open(path)]
    if not rows:  # this probe made no generation request: no evidence, not another probe's
        raise SystemExit(f"{path}: no request of its own")
    r = rows[-1]
    body = json.loads(r["body"])
    return [f["name"] for t in body.get("tools", []) for f in t.get("functionDeclarations", [])]
json.dump({"auto_edit_p14": names(sys.argv[1]), "yolo_p18": names(sys.argv[2])}, open(sys.argv[3], "w"), indent=1)
PY
echo "evidence: $W/out"
