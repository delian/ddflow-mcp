"""The JavaScript both hook plugins use to ask a pre-tool check without blocking the client
(fix-B-hook-plugin-blocks-client): ``spawnSync`` stopped the whole client for every tool call, so
parallel calls waited for each other's checks. ``ASK`` is part of each plugin's template, so it is
part of the text a person approves."""

from __future__ import annotations

#: Needs ``spawn`` imported and ``TIMEOUT_MS`` defined by the template that includes it.
ASK = """// Runs argv with `input` on stdin without blocking the client; the caller awaits the answer. It
// resolves as the blocking call did: {status, stdout, stderr, error}. Past TIMEOUT_MS the process is
// killed outright and error.code is ETIMEDOUT, also when a child of it still holds the pipes.
const MAX_OUTPUT = 1024 * 1024;

function ask(argv, input, env) {
  return new Promise((resolve) => {
    let child;
    let timer;
    let settled = false;
    let stdout = "";
    let stderr = "";
    const done = (status, code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({ status, stdout, stderr, error: code ? { code } : undefined });
    };
    const giveUp = (code) => {
      child.kill("SIGKILL");
      for (const stream of [child.stdin, child.stdout, child.stderr]) if (stream) stream.destroy();
      child.unref();
      done(null, code);
    };
    const keep = (text) => {
      if (stdout.length + stderr.length + text.length > MAX_OUTPUT) giveUp("ENOBUFS");
      return text;
    };
    try {
      child = spawn(argv[0], argv.slice(1), { env });
    } catch (e) {
      return done(null, e.code || "EUNKNOWN");
    }
    child.on("error", (e) => done(null, e.code || "EUNKNOWN"));
    child.on("close", (status) => done(status));
    if (!child.stdin || !child.stdout || !child.stderr) return; // the error event follows
    child.stdout.setEncoding("utf8").on("data", (text) => (stdout += keep(text)));
    child.stderr.setEncoding("utf8").on("data", (text) => (stderr += keep(text)));
    child.stdin.on("error", () => {}); // a check that exits without reading its input
    timer = setTimeout(() => giveUp("ETIMEDOUT"), TIMEOUT_MS);
    child.stdin.end(input);
  });
}
"""
