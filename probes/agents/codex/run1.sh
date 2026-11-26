#!/bin/bash
P=${P:-.ddflow/local/probes-agents/codex}  # the git-ignored probe workspace
set -u
mkdir -p "$P/out" "$P/probe"
# image: docker build -t ddflow-probe-codex:0.172.0 <dir holding this Dockerfile and the verified codex binary>
docker network create --internal ddflow-probe-codex-net >/dev/null
docker run -d --name ddflow-probe-codex --network ddflow-probe-codex-net --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --memory 4g --pids-limit 1024 -v "$(realpath "$P/probe")":/probe -w /probe \
  ddflow-probe-codex:0.172.0 sleep infinity >/dev/null
# afterwards: docker rm -f ddflow-probe-codex; docker network rm ddflow-probe-codex-net; docker rmi ddflow-probe-codex:0.172.0
X() { docker exec ddflow-probe-codex "$@"; }
X codex --version > $P/out/p00-version.txt 2>&1
X codex --help > $P/out/p01-help.txt 2>&1
X codex exec --help > $P/out/p02-exec-help.txt 2>&1
X codex exec resume --help > $P/out/p03-resume-help.txt 2>&1
X codex mcp --help > $P/out/p04-mcp-help.txt 2>&1
X codex sandbox --help > $P/out/p05-sandbox-help.txt 2>&1
X sh -c 'getent hosts api.openai.com' > $P/out/p06-netcheck.txt 2>&1; echo "dns exit $?" >> $P/out/p06-netcheck.txt
X python3 -c 'import socket; socket.create_connection(("1.1.1.1", 443), 3)' >> $P/out/p06-netcheck.txt 2>&1; echo "tcp exit $?" >> $P/out/p06-netcheck.txt
