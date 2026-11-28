"""A canned Gemini-API endpoint for the gemini probe: every request gets the same short answer."""

import http.server
import json

RESP = {
    "candidates": [
        {
            "content": {"parts": [{"text": "ok"}], "role": "model"},
            "finishReason": "STOP",
            "index": 0,
        }
    ],
    "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 2, "totalTokenCount": 13},
    "modelVersion": "probe-model",
}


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
        self._send("application/json", b"{}")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        with open("/probe/stub_req.jsonl", "a") as fh:
            fh.write(json.dumps({"path": self.path, "body": body.decode(errors="replace")}) + "\n")
        if "streamGenerateContent" in self.path:
            self._send("text/event-stream", b"data: " + json.dumps(RESP).encode() + b"\n\n")
        elif "countTokens" in self.path:
            self._send("application/json", json.dumps({"totalTokens": 11}).encode())
        else:
            self._send("application/json", json.dumps(RESP).encode())


http.server.ThreadingHTTPServer(("127.0.0.1", 8098), Handler).serve_forever()
