"""A raw stdio MCP client: one server process, newline-delimited JSON-RPC, no LLM, no node.

Shared by tests/compat/mcp/test_revisions.py (every pinned protocol revision) and
tests/test_mcp_inspector.py (the inspector script's plan and its honest 'unavailable').
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPS = "io.modelcontextprotocol/clientCapabilities"


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


class Wire:
    """`python -m ddflow --repo R mcp` driven line by line; `close()` ends it by EOF."""

    def __init__(self, repo: Path):
        env = {**os.environ, "PYTHONPATH": str(ROOT), "DDFLOW_AGENT": "mcp-compat"}
        self.p = subprocess.Popen(
            [sys.executable, "-m", "ddflow", "--repo", str(repo), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
        )
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self._id = 0

    def _pump(self) -> None:
        for line in self.p.stdout:
            self.lines.put(line)
        self.lines.put("")

    def request(self, method: str, params: dict | None = None, *, meta: dict | None = None) -> dict:
        self._id += 1
        body = dict(params or {})
        if meta:
            body["_meta"] = meta
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": body}
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        while True:
            try:
                line = self.lines.get(timeout=30)
            except queue.Empty:
                self.p.kill()
                raise AssertionError(f"no reply to {method} within 30 s") from None
            if line == "":
                raise AssertionError(f"server closed before answering {method}")
            reply = json.loads(line)
            if reply.get("id") == self._id:
                return reply

    def notify(self, method: str) -> None:
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.p.stdin.flush()

    def close(self) -> int:
        self.p.stdin.close()
        try:
            return self.p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.p.kill()
            raise
