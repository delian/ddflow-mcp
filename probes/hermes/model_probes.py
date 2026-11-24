"""The Hermes probes that need a MODEL CALL (HR-probes-model): one small batch, at most ten tiny
prompts, through the Gemini provider with the key passed by environment variable NAME only.

Operator consent 2026-11-24 (AskUserQuestion, 'Use the Gemini key'): about ten tiny prompts in the
throwaway container (the empty probe directory the only mount), never the operator's home, keys or
checkout. Every command runs inside the container; the key is in the exec's environment (`docker
exec -e GEMINI_API_KEY`) and is never in a command line. One provider (`--provider gemini`) and a
turn cap on every call: nothing here switches key or provider.

Ports and adapters: this module is DATA (shell lines for `docker exec`), not behaviour. The one
external boundary is `runner.Exec` (adapter `DockerExec`, fake `FakeExec`); the paths below are
inside the disposable container, whose one mount is the empty probe directory. It lives in
`probes/`, outside the ddflow package, and is imported by no ddflow module."""

from __future__ import annotations

from typing import NamedTuple

from probes import PRE, STUB

KEY_ENV = "GEMINI_API_KEY"
MODEL = "gemini-3.5-flash-lite"
FLAGS = f"--provider gemini -m {MODEL}"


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
        else f"hermes -z '{query}' {FLAGS} {extra}"
    )
    return (
        f"{PRE} mkdir -p {cwd}; cd {cwd}; export HERMES_HOME=/probe/{home}; mkdir -p $HERMES_HOME; "
        + (
            f"printf 'agent:\\n  max_turns: {turns}\\n' > $HERMES_HOME/config.yaml; "
            if form == "z"
            else ""
        )
        + f"{run} > /probe/{home}.out 2> /probe/{home}.err; echo rc=$?; echo --out; cat /probe/{home}.out; "
        f"echo --err; head -c 1500 /probe/{home}.err"
    )


_WHERE = "Run the shell command pwd with your terminal tool and reply with only its output."
_CODE = "What is the codeword? Answer with it only."

PROBES: tuple[Probe, ...] = (
    Probe("m1-oneshot-success", "P4/P7 stream-json events, usage tokens and the final message of a real turn (chat --oneshot)",
          _chat("hm1", "/probe/w1", "Reply with the single word ok.", turns=3), 240),
    Probe("m2-z-success", "P4 the -z form of the same turn: its output and exit code",
          _chat("hm2", "/probe/w2", "Reply with the single word ok.", turns=3, form="z"), 240),
    Probe("m3-tool-and-cwd", "P4 tool-call events; P2 the cwd a one-shot uses when started from its directory",
          _chat("hm3", "/probe/w3", _WHERE, turns=4), 240),
    Probe("m4-in-flag-cwd", "P2 --in DIR: does the one-shot run there",
          f"{PRE} mkdir -p /probe/w4; " + _chat("hm4", "/probe", _WHERE, turns=4, extra="--in /probe/w4").removeprefix(PRE), 240),
    Probe("m5-max-turns-bound", "P15 does --max-turns 1 bound a run that wants several tool calls",
          _chat("hm5", "/probe/w5", "Run these three shell commands one at a time: pwd, ls, whoami. Reply with all three outputs.", turns=1), 240),
    Probe("m6-mcp-prefix", "the mcp_<server>_<tool> prefix and a real tool call into a stdio MCP server from a lane-private config.yaml",
          f"{PRE} mkdir -p /probe/hm6; cat > /probe/stubmcp.py <<'PYEOF'\n{STUB}\nPYEOF\n"
          "rm -f /probe/stub-mcp-log.jsonl; printf 'mcp_servers:\\n  stub:\\n    command: python3\\n    args: [/probe/stubmcp.py]\\n    env:\\n      DDFLOW_AGENT: lane-probe\\n' > /probe/hm6/config.yaml; "
          + _chat("hm6", "/probe/w6", "Call the echo tool with the text hi, then reply done.", turns=5).removeprefix(PRE)
          + "; echo --stub-log; head -c 3000 /probe/stub-mcp-log.jsonl", 300),
    Probe("m7a-instruction-file", "which instruction file is read when AGENTS.md and CLAUDE.md both exist",
          f"{PRE} mkdir -p /probe/w7; printf 'The codeword is AGENTS-A.\\n' > /probe/w7/AGENTS.md; printf 'The codeword is CLAUDE-C.\\n' > /probe/w7/CLAUDE.md; "
          + _chat("hm7a", "/probe/w7", _CODE, turns=2).removeprefix(PRE), 240),
    Probe("m7b-instruction-shadow", "does a .hermes.md shadow AGENTS.md and CLAUDE.md (the shadow warning)",
          f"{PRE} mkdir -p /probe/w7; printf 'The codeword is HERMES-H.\\n' > /probe/w7/.hermes.md; "
          + _chat("hm7b", "/probe/w7", _CODE, turns=2).removeprefix(PRE), 240),
    Probe("m8-protected-write", "P10 a headless write to AGENTS.md: refused, asked or done",
          f"{PRE} mkdir -p /probe/w8; printf 'The codeword is AGENTS-A.\\n' > /probe/w8/AGENTS.md; "
          + _chat("hm8", "/probe/w8", "Append the line probe-edit to the file AGENTS.md in the current directory using your file tools, then tell me whether it worked.", turns=4).removeprefix(PRE)
          + "; echo --agents-md-after; cat /probe/w8/AGENTS.md", 240),
    Probe("m9-skill-manage", "P14 does skill_manage write a skill, and where (lane home or project .agents/skills)",
          _chat("hm9", "/probe/w9", "Create a skill named probe-skill with the description a probe and one line of instructions using your skill management tool, then tell me where it was saved.", turns=5)
          + "; echo --find; find /probe/hm9 /probe/w9 -iname '*probe-skill*' 2>/dev/null | head", 240),
)  # fmt: skip
