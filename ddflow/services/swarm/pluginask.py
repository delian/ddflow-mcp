"""The JavaScript both hook plugins use to ask a pre-tool check without blocking the client
(fix-B-hook-plugin-blocks-client): ``spawnSync`` stopped the whole client for every tool call, so
parallel calls waited for each other's checks. ``ASK`` is part of each plugin's template, so it is
part of the text a person approves."""

from __future__ import annotations

#: Needs ``spawn`` imported and ``TIMEOUT_MS`` defined by the template that includes it.
ASK = """// Runs argv with `input` on stdin without blocking the client; the caller awaits the answer. It
// resolves as the blocking call did: {status, stdout, stderr, error}. Past TIMEOUT_MS the process is
// killed outright and error.code is ETIMEDOUT, also when a child of it still holds the pipes.
const MAX_OUTPUT = 1024 * 1024; // bytes, on each stream

function ask(argv, input, env) {
  return new Promise((resolve) => {
    let child;
    let timer;
    let settled = false;
    const out = [[], []]; // stdout and stderr, as the bytes came
    const size = [0, 0];
    const done = (status, code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      const [stdout, stderr] = out.map((chunks) => Buffer.concat(chunks).toString("utf8"));
      resolve({ status, stdout, stderr, error: code ? { code } : undefined });
    };
    const giveUp = (code) => {
      child.kill("SIGKILL");
      for (const stream of [child.stdin, child.stdout, child.stderr]) if (stream) stream.destroy();
      child.unref();
      done(null, code);
    };
    const keep = (stream) => (bytes) => {
      size[stream] += bytes.length;
      if (size[stream] > MAX_OUTPUT) return giveUp("ENOBUFS");
      out[stream].push(bytes);
    };
    try {
      child = spawn(argv[0], argv.slice(1), { env });
    } catch (e) {
      return done(null, e.code || "EUNKNOWN");
    }
    child.on("error", (e) => done(null, e.code || "EUNKNOWN"));
    child.on("close", (status) => done(status));
    if (!child.stdin || !child.stdout || !child.stderr) return; // the error event follows
    child.stdout.on("data", keep(0));
    child.stderr.on("data", keep(1));
    child.stdin.on("error", () => {}); // a check that exits without reading its input
    // a timer past 2^31 - 1 ms fires at once, which would end every check unjudged
    timer = setTimeout(() => giveUp("ETIMEDOUT"), Math.min(TIMEOUT_MS, 2147483647));
    child.stdin.end(input);
  });
}
"""
