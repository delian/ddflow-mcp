"""The `http-session` lane backend (CP-backend-opencode): steer, report on, stop and ask the status
of a lane through the session HTTP API of the agent server it is attached to.

It never starts an agent (`start` stays unavailable: the spawn engine starts a lane, attached to
this server). The session id is the one recorded on the lane as a foreign id. The server address,
user, password variable name, routes and every bound are `[lanes].http_*` knobs; the password is
read from the named environment variable only, sent as a basic-auth header and never put in an
outcome. A non-loopback address is refused unless `http_allow_remote` says so.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..adapters import env as _env
from ..adapters import http as H
from ..core import outcome as O
from ..services.lanes import backend as B
from ..services.lanes import foreign_ids as FI
from ..services.lanes import http_session as HS
from ._base import _load


class _Stop(Exception):
    """An Outcome to return as it is."""

    def __init__(self, out: O.Outcome) -> None:
        self.out = out


class HttpSessionBackend(B.BackendBase):
    name = "http-session"

    def __init__(self, client: Any = None, env: Any = None) -> None:
        self._client = client
        self._env = env

    # -- plumbing ---------------------------------------------------------------------------
    def _setup(self, repo: Path, lane: str, verb: str, agent: str):
        log, cfg, _ = _load(repo, agent)
        lc = cfg.lanes
        session = HS.session_of(FI.ledger(log.read_all()).get(lane, ()))
        if not session:
            raise _Stop(
                self._unavailable(verb, f"lane {lane} has no recorded session id (foreign id)")
            )
        if not lc.http_url:
            raise _Stop(
                self._unavailable(verb, "lanes.http_url is not set (the agent server's address)")
            )
        if H.has_userinfo(lc.http_url):
            raise _Stop(
                O.refused(
                    f"lane.{verb}",
                    "lanes.http_url carries credentials in the address; remove them and use "
                    "lanes.http_user with lanes.http_password_env",
                    backend=self.name,
                )
            )
        if not lc.http_allow_remote and not H.loopback_endpoint(lc.http_url):
            raise _Stop(
                O.refused(
                    f"lane.{verb}",
                    f"{H.server_label(lc.http_url) or 'the server'} is not a loopback address; "
                    "set lanes.http_allow_remote",
                    backend=self.name,
                )
            )
        routes, problems = HS.routes_from(lc.http_routes)
        if problems:
            raise _Stop(O.refused(f"lane.{verb}", "lanes.http_routes: " + "; ".join(problems)))
        headers = {}
        pw = (
            (_env.DEFAULT if self._env is None else self._env).get(lc.http_password_env, "")
            if lc.http_password_env
            else ""
        )
        if pw:
            headers["Authorization"] = HS.basic_auth(lc.http_user, pw)
        return lc, session, routes, headers

    def _unavailable(self, verb: str, why: str, **extra: Any) -> O.Outcome:
        return O.nothing(
            f"lane.{verb}", why, unavailable=True, backend=self.name, verb=verb, **extra
        )

    def _send(self, lc, routes, headers, route, session, verb, *, body=None, max_bytes=None):
        method, path = routes[route]
        url = lc.http_url.rstrip("/") + (HS.fill(path, session) if session else path)
        hdrs = dict(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        try:
            return (self._client or H.default_client()).request(
                method, url, headers=hdrs, body=data, timeout=float(lc.http_timeout_s),
                max_bytes=max_bytes, redirects="same-origin",
            )  # fmt: skip
        except H.HttpStatusError as exc:
            if exc.status in (401, 403):
                raise _Stop(
                    O.refused(
                        f"lane.{verb}", f"server refused the credentials (auth, {exc.status})"
                    )
                ) from exc
            raise _Stop(O.failed(f"lane.{verb}", f"{method} {path} answered {exc.status}")) from exc
        except H.HttpError as exc:
            raise _Stop(
                self._unavailable(
                    verb,
                    f"server {H.server_label(lc.http_url)} did not answer: {exc.kind}",
                    error_kind=exc.kind,
                )
            ) from exc

    @staticmethod
    def _json(resp) -> Any:
        try:
            return json.loads(resp.body.decode() or "null")
        except ValueError:
            return None

    def _expect(self, resp, kind: type, what: str, verb: str) -> Any:
        """The decoded body when it is a ``kind``; a reply of another shape is a failure, never
        read as an empty or idle answer."""
        got = self._json(resp)
        if not isinstance(got, kind):
            raise _Stop(
                O.failed(f"lane.{verb}", f"the server's {what} reply is not a {kind.__name__}")
            )
        return got

    def _run(self, repo, lane, verb, agent, fn) -> O.Outcome:
        try:
            lc, session, routes, headers = self._setup(repo, lane, verb, agent)
            return fn(lc, session, routes, headers)
        except _Stop as stop:
            return stop.out
        except ValueError as exc:  # a session id that is not a plain token
            return O.refused(f"lane.{verb}", str(exc))

    # -- verbs ------------------------------------------------------------------------------
    def steer(self, repo, lane, text, agent=""):
        if not text.strip():
            return O.refused("lane.steer", "give the text to send")

        def go(lc, session, routes, headers):
            body = {"parts": [{"type": "text", "text": text}]}
            self._send(lc, routes, headers, "prompt", session, "steer", body=body)
            return O.ok(
                "lane.steer", lane=lane, session=session, text=f"Queued a prompt on {lane}."
            )

        return self._run(repo, lane, "steer", agent, go)

    def _children_of(self, resp, verb: str) -> list[str]:
        """The child ids of a children reply; a reply of the wrong shape or with a malformed row
        is a failure, never an empty list."""
        rows = self._expect(resp, list, "children", verb)
        try:
            return HS.child_ids(rows)
        except ValueError as exc:
            raise _Stop(
                O.failed(f"lane.{verb}", f"the server's children reply is bad: {exc}")
            ) from exc

    def _walk(self, lc, session, routes, headers, verb):
        """Descendants of ``session`` breadth first, at most `http_max_children`. A children
        request that fails is named in ``failed`` and the walk goes on with the rest."""
        seen: list[str] = []
        failed: dict[str, str] = {}
        queue = [session]
        cut = False
        while queue and not cut:
            cur = queue.pop(0)
            try:
                resp = self._send(lc, routes, headers, "children", cur, verb)
                kids = self._children_of(resp, verb)
            except _Stop as stop:
                failed[f"children of {cur}"] = stop.out.reason
                continue
            for kid in kids:
                if kid in seen or kid == session:
                    continue
                if len(seen) >= lc.http_max_children:
                    cut = True
                    break
                seen.append(kid)
                queue.append(kid)
        return seen, cut, failed

    def _abort(self, lc, routes, headers, ids, verb):
        done: list[str] = []
        failed: dict[str, str] = {}
        for sid in ids:
            try:
                resp = self._send(lc, routes, headers, "abort", sid, verb)
                confirmed = self._expect(resp, bool, "abort", verb)
                if not confirmed:
                    raise _Stop(
                        O.failed(f"lane.{verb}", f"the server's abort reply for {sid} is false")
                    )
                done.append(sid)
            except _Stop as stop:
                failed[sid] = stop.out.reason
        return done, failed

    def _stop(self, repo, lane, verb, agent, *, parent: bool):
        def go(lc, session, routes, headers):
            kids, cut, failed = self._walk(lc, session, routes, headers, verb)
            order = list(reversed(kids)) + ([session] if parent else [])
            done, bad = self._abort(lc, routes, headers, order, verb)
            failed |= bad
            data = {"lane": lane, "session": session, "aborted": done, "children_cut": cut}
            if failed:
                why = "; ".join(f"{k}: {v}" for k, v in failed.items())
                return O.failed(f"lane.{verb}", f"abort failed for {why}", failed=failed, **data)
            if cut:
                why = f"child list cut at lanes.http_max_children ({lc.http_max_children}); more remain"
                return O.failed(f"lane.{verb}", why, **data)
            if not done:
                return O.nothing(f"lane.{verb}", f"nothing to abort for {lane}.", **data)
            return O.ok(f"lane.{verb}", text=f"Aborted {len(done)} session(s) of {lane}.", **data)

        return self._run(repo, lane, verb, agent, go)

    def stop(self, repo, lane, agent=""):
        return self._stop(repo, lane, "stop", agent, parent=True)

    def unblock(self, repo, lane, agent=""):
        """Abort only the children: the route that frees a parent blocked on a subagent."""
        return self._stop(repo, lane, "unblock", agent, parent=False)

    def status(self, repo, lane, agent=""):
        def go(lc, session, routes, headers):
            resp = self._send(lc, routes, headers, "status", "", "status")
            state = HS.state_of(self._expect(resp, dict, "status", "status"), session)
            resp = self._send(lc, routes, headers, "children", session, "status")
            kids = self._children_of(resp, "status")
            return O.ok("lane.status", lane=lane, session=session, state=state, children=kids,
                        text=f"{lane}: {state}, {len(kids)} child session(s)")  # fmt: skip

        return self._run(repo, lane, "status", agent, go)

    def report(self, repo, lane, agent=""):
        def go(lc, session, routes, headers):
            resp = self._send(lc, routes, headers, "messages", session, "report")
            rep = HS.last_report(self._expect(resp, list, "messages", "report"))
            return O.ok(
                "lane.report",
                lane=lane,
                session=session,
                **rep | {"text": rep["text"] or "(no assistant text)"},
            )

        return self._run(repo, lane, "report", agent, go)

    def logs(self, repo, lane, agent=""):
        def go(lc, session, routes, headers):
            try:
                resp = self._send(
                    lc, routes, headers, "events", "", "logs", max_bytes=lc.http_events_max_bytes
                )
            except _Stop as stop:
                if stop.out.data.get("error_kind") == "timeout":
                    return self._unavailable(
                        "logs",
                        f"no events from {H.server_label(lc.http_url)} within {lc.http_timeout_s}s",
                    )
                raise
            body = resp.body.decode("utf-8", "replace")
            parsed, dropped = HS.parse_sse_counted(body)
            events = HS.for_session(parsed, session)
            if not events:
                dropped += sum(
                    not HS.event_session(event) and not isinstance(event.get("type"), str)
                    for event in parsed
                )
                if dropped:
                    return O.failed(
                        "lane.logs",
                        f"the events body yielded no events for {session} "
                        f"({dropped} dropped frame(s))",
                        lane=lane,
                        session=session,
                        parsed_frames=len(parsed),
                        dropped_frames=dropped,
                    )
                return O.nothing("lane.logs", f"no events for {session} in the window")
            s = HS.summarize(events, session)
            return O.ok("lane.logs", lane=lane, session=session, events=events, state=s["state"],
                        text=f"{len(events)} event(s), state {s['state']}")  # fmt: skip

        return self._run(repo, lane, "logs", agent, go)


HTTP_SESSION = HttpSessionBackend()
