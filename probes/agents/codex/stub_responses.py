"""A canned Responses-API endpoint for the codex probe: every request gets the same short answer."""

import http.server
import json


def ev(kind: str, data: dict) -> bytes:
    body = json.dumps({"type": kind, **data})
    return f"event: {kind}\ndata: {body}\n\n".encode()


USAGE = {
    "input_tokens": 11,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens": 2,
    "output_tokens_details": {"reasoning_tokens": 0},
    "total_tokens": 13,
}
MESSAGE = {
    "type": "message",
    "role": "assistant",
    "id": "msg_probe",
    "content": [{"type": "output_text", "text": "ok"}],
}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        with open("/probe/stub_log.txt", "a") as fh:
            fh.write((a[0] % a[1:]) + "\n")

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        with open("/probe/stub_req.jsonl", "a") as fh:
            fh.write(json.dumps({"path": self.path, "body": body.decode(errors="replace")}) + "\n")
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        out = ev("response.created", {"response": {"id": "resp_probe"}})
        out += ev("response.output_item.done", {"item": MESSAGE})
        out += ev("response.completed", {"response": {"id": "resp_probe", "usage": USAGE}})
        self.wfile.write(out)
        self.wfile.flush()


http.server.ThreadingHTTPServer(("127.0.0.1", 8099), Handler).serve_forever()
