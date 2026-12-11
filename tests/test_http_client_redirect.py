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
            if self.path == "/same-origin-landed":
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
                return
            if self.path == "/ftp-hop":
                self.send_response(302)
                self.send_header("Location", "ftp://127.0.0.1:1/secret")
                self.end_headers()
                return
            if self.path == "/bad-port-hop":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:notaport/land")
                self.end_headers()
                return
            if self.path == "/same-origin-hop":
                self.send_response(302)
                self.send_header("Location", "/same-origin-landed")
                self.end_headers()
                return
            self.send_response(307)
            self.send_header("Location", where)
            self.end_headers()

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            # same origin: urllib would replay this POST as a bodiless GET
            self.send_response(302)
            self.send_header("Location", "/same-origin-landed")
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


def test_an_unknown_redirect_mode_fails_closed(two_servers):
    url, seen = two_servers
    for bad in (False, "same_origin", "REFUSE"):
        with pytest.raises(ValueError):
            H.UrllibHttpClient().request("GET", url, timeout=5, redirects=bad)
    assert seen == []


def test_same_origin_mode_never_replays_a_post_as_a_get(two_servers):
    url, seen = two_servers
    with pytest.raises(H.HttpStatusError):
        H.UrllibHttpClient().request("POST", url, body=b"{}", timeout=5, redirects="same-origin")
    assert seen == []


def test_the_fake_fails_closed_on_an_unknown_redirect_mode_like_the_real_client():
    from ddflow.adapters.fakes.http import FakeHttpClient

    fake = FakeHttpClient().when(None, None, prefix=True, status=200)
    for bad in (False, "same_origin"):
        with pytest.raises(ValueError):
            fake.request("GET", "http://127.0.0.1:1/", timeout=1, redirects=bad)
    assert fake.request("GET", "http://127.0.0.1:1/", timeout=1, redirects="refuse").status == 200


def test_same_origin_mode_follows_a_get_hop_within_the_origin(two_servers):
    url, seen = two_servers
    resp = H.UrllibHttpClient().request(
        "GET", url + "same-origin-hop", headers={"Authorization": "Basic SECRET"},
        timeout=5, redirects="same-origin",
    )  # fmt: skip
    assert resp.status == 200
    assert [row["path"] for row in seen] == ["/same-origin-landed"]
    assert seen[0]["auth"] == "Basic SECRET"  # the origin is the one that was asked


def test_a_malformed_redirect_target_is_a_status_never_an_uncaught_error(two_servers):
    url, _seen = two_servers
    for mode in ("follow", "same-origin", "refuse"):
        with pytest.raises(H.HttpError):
            H.UrllibHttpClient().request(
                "GET", url + "bad-port-hop", headers={"Authorization": "Basic SECRET"},
                timeout=5, redirects=mode,
            )  # fmt: skip


def test_a_redirect_to_a_non_http_scheme_is_refused(two_servers):
    """The default opener is safe too (B-http-client-plain-follow-reaches-ftp)."""
    url, _seen = two_servers
    for mode, headers in (
        ("follow", {}),
        ("same-origin", {}),
        ("follow", {"Authorization": "Basic SECRET"}),
    ):
        with pytest.raises(H.HttpStatusError) as err:
            H.UrllibHttpClient().request(
                "GET", url + "ftp-hop", headers=headers, timeout=5, redirects=mode
            )
        assert err.value.status == 302
