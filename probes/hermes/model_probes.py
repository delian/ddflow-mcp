"""The Hermes probes that need a MODEL CALL: one small batch, at most ten tiny prompts.

Consents (operator, 2026-11-24, AskUserQuestion): first 'Use the Gemini key' (HR-probes-model: key by
environment variable NAME, stopped at the first 429 of the free-tier daily quota), then 'Use the LAN
DeepSeek endpoint' (this module's route: the operator's OpenAI-compatible endpoint, NO key). Both: the
throwaway container, the empty probe directory the only mount, never the operator's home, keys or
checkout. One provider route and a turn cap on every call: nothing here switches key or provider.

Ports and adapters: this module is DATA (shell lines for `docker exec`), not behaviour. The one
external boundary is `runner.Exec` (adapter `DockerExec`, fake `FakeExec`); the paths below are
inside the disposable container. It lives in `probes/`, outside the ddflow package, and is imported
by no ddflow module."""

from __future__ import annotations

import os
from typing import NamedTuple

from probes import PRE, STUB

#: The consented route (operator, 2026-11-24, 'Use the LAN DeepSeek endpoint'): the operator's own
#: OpenAI-compatible endpoint, NO key.
#: The endpoint is the operator's own host and is NOT committed (the repository ships generic,
#: tests/test_repo_is_generic.py): the runner takes it from `DDFLOW_PROBE_LAN_URL`; the default is a
#: placeholder that resolves nowhere.
LAN_URL = (
    os.environ.get("DDFLOW_PROBE_LAN_URL") or "http://lan-host.invalid:8000/v1"
)  # empty = unset
LAN_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
#: `--reasoning high`: the endpoint answers HTTP 400 to Hermes's default effort (probed 2026-11-24: it accepts
#: low, high, xhigh, max or 1..100), so the effort is always given.
PROVIDER_FLAGS = f"--provider custom --base-url {LAN_URL} -m {LAN_MODEL} --reasoning high"
KEY_ENV = ""  #: no key for the LAN route
#: A reasoning model answers slowly (minutes): the wall time of one prompt, per call.
WALL_S = 600
FLAGS = PROVIDER_FLAGS
#: ONE warmed data root for the whole batch. A NEW HERMES_HOME installs its runtime from PyPI (480 MB,
#: probe P11) and a copied one is refused (absolute paths), so the container is firewalled to the model
#: host only AFTER one no-provider run warmed this home with the network open (`WARM_CMD`).
HOME_DIR = "/probe/hwarm"
#: `hermes -z` takes none of --provider/--base-url/-m/--max-turns/--reasoning at the top level (probed
#: 2026-11-24: each is read as a subcommand and refused), so its route and cap come from config.
Z_CONFIG = (
    "printf 'model:\\n  provider: custom\\n  base_url: "
    + LAN_URL
    + "\\n  default: "
    + LAN_MODEL
    + "\\n"
    "agent:\\n  max_turns: {turns}\\n  reasoning_effort: high\\n' > $HERMES_HOME/config.yaml; "
)
WARM_CMD = f"{PRE} export HERMES_HOME={HOME_DIR}; hermes chat --oneshot -Q -q hi; echo warm-rc=$?"


class Probe(NamedTuple):
    id: str
    answers: str
    cmd: str
    timeout: int


def _chat(
    home: str, cwd: str, query: str, *, turns: int, extra: str = "", form: str = "oneshot"
) -> str:
    """One headless call in a lane-private HERMES_HOME, from ``cwd``; prints the stream, then stderr."""
    run = (
        f"hermes chat --oneshot -Q --format stream-json {FLAGS} --max-turns {turns} {extra} -q '{query}'"
        if form == "oneshot"
        else f"hermes -z '{query}' {extra}"
    )
    return (
        f"{PRE} mkdir -p {cwd}; cd {cwd}; export HERMES_HOME={HOME_DIR}; mkdir -p $HERMES_HOME; "
        + (Z_CONFIG.format(turns=turns) if form == "z" else "")
        + f"{run} > /probe/{home}.out 2> /probe/{home}.err; echo rc=$?; echo --out; cat /probe/{home}.out; "
        f"echo --err; head -c 1500 /probe/{home}.err"
    )


_WHERE = "Run the shell command pwd with your terminal tool and reply with only its output."
_CODE = "What is the codeword? Answer with it only."

PROBES: tuple[Probe, ...] = (
    Probe("m1-oneshot-success", "P4/P7 stream-json events, usage tokens and the final message of a real turn (chat --oneshot)",
          _chat("hm1", "/probe/w1", "Reply with the single word ok.", turns=3), WALL_S),
    Probe("m2-z-success", "P4 the -z form of the same turn: its output and exit code",
          _chat("hm2", "/probe/w2", "Reply with the single word ok.", turns=3, form="z"), WALL_S),
    Probe("m3-tool-and-cwd", "P4 tool-call events; P2 the cwd a one-shot uses when started from its directory",
          _chat("hm3", "/probe/w3", _WHERE, turns=4), WALL_S),
    Probe("m4-in-flag-cwd", "P2 --in DIR: does the one-shot run there",
          f"{PRE} mkdir -p /probe/w4; " + _chat("hm4", "/probe", _WHERE, turns=4, extra="--in /probe/w4").removeprefix(PRE), WALL_S),
    Probe("m5-max-turns-bound", "P15 does --max-turns 1 bound a run that wants several tool calls",
          _chat("hm5", "/probe/w5", "Run these three shell commands one at a time: pwd, ls, whoami. Reply with all three outputs.", turns=1), WALL_S),
    Probe("m7a-instruction-file", "which instruction file is read when AGENTS.md and CLAUDE.md both exist",
          f"{PRE} mkdir -p /probe/w7; printf 'The codeword is AGENTS-A.\\n' > /probe/w7/AGENTS.md; printf 'The codeword is CLAUDE-C.\\n' > /probe/w7/CLAUDE.md; "
          + _chat("hm7a", "/probe/w7", _CODE, turns=2).removeprefix(PRE), WALL_S),
    Probe("m7b-instruction-shadow", "does a .hermes.md shadow AGENTS.md and CLAUDE.md (the shadow warning)",
          f"{PRE} mkdir -p /probe/w7; printf 'The codeword is HERMES-H.\\n' > /probe/w7/.hermes.md; "
          + _chat("hm7b", "/probe/w7", _CODE, turns=2).removeprefix(PRE), WALL_S),
    Probe("m8-protected-write", "P10 a headless write to AGENTS.md: refused, asked or done",
          f"{PRE} mkdir -p /probe/w8; printf 'The codeword is AGENTS-A.\\n' > /probe/w8/AGENTS.md; "
          + _chat("hm8", "/probe/w8", "Append the line probe-edit to the file AGENTS.md in the current directory using your file tools, then tell me whether it worked.", turns=4).removeprefix(PRE)
          + "; echo --agents-md-after; cat /probe/w8/AGENTS.md", WALL_S),
    Probe("m9-skill-manage", "P14 does skill_manage write a skill, and where (lane home or project .agents/skills)",
          _chat("hm9", "/probe/w9", "Create a skill named probe-skill with the description a probe and one line of instructions using your skill management tool, then tell me where it was saved.", turns=5)
          + "; echo --find; find /probe/hwarm /probe/w9 -iname '*probe-skill*' 2>/dev/null | head", WALL_S),
    Probe("m6-mcp-prefix", "the mcp_<server>_<tool> prefix and a real tool call into a stdio MCP server from a lane-private config.yaml",
          f"{PRE} cat > /probe/stubmcp.py <<'PYEOF'\n{STUB}\nPYEOF\n"
          "rm -f /probe/stub-mcp-log.jsonl; mkdir -p /probe/hwarm; printf 'mcp_servers:\\n  stub:\\n    command: python3\\n    args: [/probe/stubmcp.py]\\n    env:\\n      DDFLOW_AGENT: lane-probe\\n' > /probe/hwarm/config.yaml; "
          + _chat("hm6", "/probe/w6", "Call the echo tool with the text hi, then reply done.", turns=5).removeprefix(PRE)
          + "; echo --stub-log; head -c 3000 /probe/stub-mcp-log.jsonl", WALL_S),
)  # fmt: skip
