#!/bin/bash
P=${P:-.ddflow/local/probes-agents/codex}  # the git-ignored probe workspace
set -u
mkdir -p "$P/out" "$P/probe"
docker exec -i -e CODEX_HOME=/probe/lanehome -w /probe/repo ddflow-probe-codex timeout 400 codex exec --model probe-model --sandbox workspace-write --json < <(echo "say ok") > $P/out/p14-exec-noauth-full.stdout 2> $P/out/p14-exec-noauth-full.stderr; echo "exit $?" > $P/out/p14-exec-noauth-full.exit
docker exec -w /home/probe ddflow-probe-codex sh -c 'git config --global user.email p@x && git config --global user.name p && mkdir -p main && cd main && git init -q && echo a > a && git add a && git commit -qm i && git worktree add -q ../wt -b lane && echo setup-ok' > $P/out/p15-wt-setup.txt 2>&1
docker exec -e CODEX_HOME=/probe/lanehome -w /home/probe/wt ddflow-probe-codex sh -c 'echo b > b; codex sandbox -c sandbox_mode=workspace-write -- sh -c "git add b && git commit -qm b && echo commit-ok"; echo "exit $?"' > $P/out/p16-sandbox-wt-commit.txt 2>&1
