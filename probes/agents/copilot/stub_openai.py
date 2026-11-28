"""A canned OpenAI chat-completions endpoint for the copilot probe (BYOK): one short answer."""

import http.server
import json
import time

USAGE = {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13}


def chunk(delta: dict, finish: str | None, usage: dict | None = None) -> bytes:
    body = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "probe-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage:
        body["usage"] = usage
    return b"data: " + json.dumps(body).encode() + b"\n\n"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        with open("/probe/stub_log.txt", "a") as fh:
            fh.write((a[0] % a[1:]) + "\n")

    def _send(self, ctype: str, body: bytes) -> None:
        self.send_response(200)
        self.send_header("content-type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        models = {"object": "list", "data": [{"id": "probe-model", "object": "model"}]}
        self._send("application/json", json.dumps(models).encode())

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        with open("/probe/stub_req.jsonl", "a") as fh:
            fh.write(json.dumps({"path": self.path, "body": body.decode(errors="replace")}) + "\n")
        req = json.loads(body or b"{}")
        if req.get("stream"):
            out = chunk({"role": "assistant", "content": "ok"}, None)
            out += chunk({}, "stop", USAGE) + b"data: [DONE]\n\n"
            self._send("text/event-stream", out)
        else:
            msg = {"role": "assistant", "content": "ok"}
            choice = {"index": 0, "message": msg, "finish_reason": "stop"}
            full = {"id": "c1", "object": "chat.completion", "model": "probe-model",
                    "choices": [choice], "usage": USAGE}  # fmt: skip
            self._send("application/json", json.dumps(full).encode())


http.server.ThreadingHTTPServer(("127.0.0.1", 8097), Handler).serve_forever()
