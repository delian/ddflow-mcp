import json, http.server
def ev(t, d):
    d = {"type": t, **d}
    return f"event: {t}\ndata: {json.dumps(d)}\n\n".encode()
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        open("/probe/stub_log.txt", "a").write((a[0] % a[1:]) + "\n")
    def do_GET(self):
        self.send_response(404); self.end_headers()
    def do_POST(self):
        n = int(self.headers.get("content-length", 0)); body = self.rfile.read(n)
        open("/probe/stub_req.jsonl", "a").write(json.dumps({"path": self.path, "body": body.decode(errors="replace")}) + "\n")
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        out = ev("response.created", {"response": {"id": "resp_probe"}})
        out += ev("response.output_item.done", {"item": {"type": "message", "role": "assistant", "id": "msg_probe", "content": [{"type": "output_text", "text": "ok"}]}})
        out += ev("response.completed", {"response": {"id": "resp_probe", "usage": {"input_tokens": 11, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 13}}})
        self.wfile.write(out); self.wfile.flush()
http.server.ThreadingHTTPServer(("127.0.0.1", 8099), H).serve_forever()
