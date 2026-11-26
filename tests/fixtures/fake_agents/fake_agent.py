"""A fake coding-agent EXECUTABLE for the any-to-any acceptance tests (AA-any2any-acceptance).

Never a real agent, never a model, never the network. `install(bin_dir, record_dir, names)` writes one
executable per harness name (claude, kilo, opencode, hermes, codex, ...) that re-runs this file as

    fake_agent.py HARNESS RECORD_DIR [the agent's own argv...]

What one run does:
- ``--version`` prints the harness's version line and exits 0 (the lane's binary probe).
- records what ddflow handed it to ``RECORD_DIR/HARNESS.json`` (argv, cwd, the env names a lane sets,
  the files under its HOME and HERMES_HOME that name ddflow, the content of argv words that are files);
- replays the harness's recorded stream shape, ``streams/HARNESS[.MODE].jsonl`` next to this file;
- then acts on ``RECORD_DIR/HARNESS.mode`` (a file, because a lane's environment is private):
  ``ok`` (default) exits 0, ``hang`` sleeps until stopped, ``ignore-int`` hangs and ignores SIGINT,
  ``budget`` replays the over-budget stream and hangs (the budget stop must end it).
The final message every stream carries is ``FINAL`` + the harness name, so a result reader can be
checked against a known string.
"""

from __future__ import annotations

import json
import os
import select
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STREAMS = HERE / "streams"
VERSIONS = {
    "claude": "2.1.0 (Claude Code)",
    "kilo": "7.8.18",
    "opencode": "1.19.0",
    "hermes": "Hermes Agent v0.23.3",
    "codex": "codex-cli 0.50.0",
    "gemini": "0.9.0",
    "copilot": "0.0.350",
}
FINAL = "FAKE-FINAL-ANSWER"
#: Environment names a lane may set; values are recorded only for these (never a key variable).
ENV_NAMES = (
    "HOME", "HERMES_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "DDFLOW_AGENT", "OPENCODE_CONFIG",
    "KILO_CONFIG", "CLAUDE_CONFIG_DIR",
)  # fmt: skip
MAX_FILES = 40
MAX_BYTES = 20_000
HANG_S = 300


def final(harness: str) -> str:
    return f"{FINAL} {harness}"


def install(bin_dir: Path, record_dir: Path, names: tuple[str, ...]) -> Path:
    """One executable per name in ``bin_dir``; returns ``bin_dir`` (put it first on PATH)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    record_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        p = bin_dir / name
        p.write_text(
            f"#!{sys.executable}\nimport os, sys\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, {str(Path(__file__).resolve())!r}, "
            f"{name!r}, {str(record_dir)!r}, *sys.argv[1:]])\n"
        )
        p.chmod(0o755)
    return bin_dir


def set_mode(record_dir: Path, harness: str, mode: str) -> None:
    (record_dir / f"{harness}.mode").write_text(mode)


def record(record_dir: Path, harness: str) -> dict:
    """What the last run of ``harness`` saw ({} when it never ran)."""
    p = record_dir / f"{harness}.json"
    return json.loads(p.read_text()) if p.exists() else {}


def _read(p: Path) -> str:
    try:
        return p.read_text(errors="replace")[:MAX_BYTES]
    except OSError:
        return ""


def _ddflow_files(root: str) -> dict[str, str]:
    """Text files under ``root`` that name ddflow (the MCP door, the lane's instructions)."""
    out: dict[str, str] = {}
    if not root or not os.path.isdir(root):
        return out
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if len(out) >= MAX_FILES:
                return out
            p = Path(dirpath) / f
            text = _read(p)
            if "ddflow" in text:
                out[str(p)] = text
    return out


def _stdin() -> str:
    """The prompt, when the lane writes it to stdin; never blocks on an open, silent pipe."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        ready, _w, _x = select.select([sys.stdin], [], [], 1.0)
        return os.read(sys.stdin.fileno(), MAX_BYTES).decode(errors="replace") if ready else ""
    except (OSError, ValueError):
        return ""


def main(argv: list[str]) -> int:
    harness, record_dir, args = argv[0], Path(argv[1]), argv[2:]
    if "--version" in args or args[:1] == ["version"]:
        print(VERSIONS.get(harness, "0.0.0"))
        return 0
    mode_file = record_dir / f"{harness}.mode"
    mode = mode_file.read_text().strip() if mode_file.exists() else "ok"
    seen = {
        "argv": args,
        "cwd": os.getcwd(),
        "env": {k: os.environ[k] for k in ENV_NAMES if k in os.environ},
        "stdin": _stdin(),
        "files": {a: _read(Path(a)) for a in args if len(a) < 4096 and os.path.isfile(a)},
        "home_files": _ddflow_files(os.environ.get("HOME", "")),
        "hermes_home_files": _ddflow_files(os.environ.get("HERMES_HOME", "")),
        "mode": mode,
    }
    tmp = record_dir / f"{harness}.json.tmp"
    tmp.write_text(json.dumps(seen))
    tmp.replace(record_dir / f"{harness}.json")  # a reader never sees half a record
    signal.signal(
        signal.SIGINT, signal.SIG_IGN if mode == "ignore-int" else signal.default_int_handler
    )
    stream = STREAMS / f"{harness}.{mode}.jsonl"
    if not stream.exists():
        stream = STREAMS / f"{harness}.jsonl"
    if stream.exists():
        for line in stream.read_text().splitlines():
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
    if mode in ("hang", "ignore-int", "budget"):
        try:
            time.sleep(HANG_S)
        except KeyboardInterrupt:
            return 130
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
