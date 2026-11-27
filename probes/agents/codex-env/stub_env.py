"""A canned Responses endpoint that records which credential variable reached it (never a value)."""

import http.server
import json
import sys

PORT = int(sys.argv[1])
MARKERS = {"probe-openai-placeholder": "OPENAI_API_KEY", "probe-codex-placeholder": "CODEX_API_KEY"}


def ev(kind: str, data: dict) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        auth = self.headers.get("authorization", "")
        token = auth.split(" ", 1)[1] if " " in auth else ""
        seen = {
            "port": PORT,
            "path": self.path,
            "auth_scheme": auth.split(" ", 1)[0] if auth else "",
            "key_from": MARKERS.get(token, "other" if token else "none"),
        }
        with open("/probe/env_requests.jsonl", "a") as fh:
            fh.write(json.dumps(seen) + "\n")
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        msg = {
            "type": "message",
            "role": "assistant",
            "id": "m",
            "content": [{"type": "output_text", "text": "ok"}],
        }
        usage = {
            "input_tokens": 1,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 1,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 2,
        }
        self.wfile.write(
            ev("response.created", {"response": {"id": "r"}})
            + ev("response.output_item.done", {"item": msg})
            + ev("response.completed", {"response": {"id": "r", "usage": usage}})
        )


http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
