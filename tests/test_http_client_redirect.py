"""A redirect must never carry credentials to another origin (B-http-session-redirect-leaks-auth)."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ddflow.adapters import http as H


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def two_servers():
    seen: list[dict] = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(
                {
                    "auth": self.headers.get("Authorization"),
                    "cookie": self.headers.get("Cookie"),
                    "proxy": self.headers.get("Proxy-Authorization"),
                    "path": self.path,
                }
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    target = _serve(Target)
    where = f"http://127.0.0.1:{target.server_port}/landed"

    class Redirector(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(307)
            self.send_header("Location", where)
            self.end_headers()

        def log_message(self, *a):
            pass

    redirector = _serve(Redirector)
    yield f"http://127.0.0.1:{redirector.server_port}/", seen
    for s in (target, redirector):
        s.shutdown()
        s.server_close()


def test_a_cross_origin_redirect_does_not_carry_authorization(two_servers):
    url, seen = two_servers
    resp = H.UrllibHttpClient().request(
        "GET",
        url,
        headers={"Authorization": "Basic SECRET", "Cookie": "s=SECRET",
                 "Proxy-Authorization": "Basic SECRET"},
        timeout=5,
    )  # fmt: skip
    assert resp.status == 200 and len(seen) == 1  # the plain hop is still followed, once
    assert seen[0]["auth"] is None and seen[0]["cookie"] is None and seen[0]["proxy"] is None


def test_redirects_refuse_and_same_origin_refuse_the_cross_origin_hop(two_servers):
    url, seen = two_servers
    for mode in ("refuse", "same-origin"):
        with pytest.raises(H.HttpStatusError) as err:
            H.UrllibHttpClient().request(
                "GET", url, headers={"Authorization": "Basic SECRET"}, timeout=5,
                redirects=mode,
            )  # fmt: skip
        assert err.value.status == 307
    assert seen == []
