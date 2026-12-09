# The `http-session` lane backend

CP-backend-opencode. A lane backend (`docs/ddflow/lane-backend.md`) that steers a lane through the session
HTTP API of the agent server it is attached to (a `serve` command: sessions, an SSE event stream, basic
auth). Registered as `http-session` in `BACKENDS`; any agent whose server speaks the routes below uses it,
no agent is named in code (the routes are data: `[lanes].http_routes`).

| verb | what it does |
| --- | --- |
| `steer` | queue a prompt on the lane's session (`POST /session/{id}/prompt_async`, body `{"parts":[{"type":"text","text":...}]}`) |
| `stop` | abort the lane's child sessions, deepest first, then the session (`POST /session/{id}/abort`) |
| `unblock` (method, not a registry verb) | abort only the children: frees a parent blocked on a subagent |
| `status` | `GET /session/status` (a session absent from the map is idle) and `GET /session/{id}/children` |
| `report` | last assistant text, summed cost and tokens from `GET /session/{id}/message` |
| `logs` | a bounded read of `GET /event` (SSE), filtered to the session |
| `start` | unavailable: the spawn engine starts a lane, attached to this server |

The session id is the lane's foreign id (`http-session/session-id`, else any `<harness>/session-id`); a
lane without one is `unavailable`, never guessed. A lane run standalone (not attached to the server) has a
session the server does not know: the server answers 404 and the verb fails with that status.

## Knobs (`[lanes]`)

`http_url` (empty by default: unavailable until the operator sets it; operator-only), `http_user`, `http_password_env` (the variable NAME; the
password is sent as a basic-auth header and never put in an outcome), `http_allow_remote` (off: a
non-loopback address is refused), `http_timeout_s`, `http_events_max_bytes`, `http_max_children`,
`http_routes`.

`http_url` must not carry `user:password@` (such an address is refused: use `http_user` and
`http_password_env`), and an outcome names the server by `host:port` only, never by the configured URL.
Requests are made with `redirects="same-origin"`: a redirect within the server's own origin is
followed for GET, any other (another origin, a non-GET method) is refused as a failure, so the credential
never leaves the address the operator configured.

A children reply is read strictly: every row must be an object with a plain non-empty id, else the verb
fails (`stop`, `unblock` and `status` never report "Aborted 0" for a list they could not read).
An abort is confirmed only by a JSON `true` response body: `false`, non-boolean JSON and malformed replies
are failures for that session, while successful aborts of the remaining ids continue. A `stop` or `unblock`
with no confirmed aborts, failures or child-list truncation has nothing to do (exit 2).

## Ports and adapters

No new port. All HTTP goes through the existing `HttpClient` port (`adapters/http.py`, fake `FakeHttpClient`)
and the password is read through the `Env` port (fake `FakeEnv`). `services/lanes/http_session.py` is the
pure protocol layer (routes, basic-auth header, SSE parse, summaries: no I/O); `api/lane_backend_http.py`
holds the backend and is the only code that reaches the network. The backend keeps no state: the session id
is the lane's foreign id and every call re-reads it.

## Unverified

No server binary was available and no model was called: tests run against `FakeHttpClient` and a
fixture written from the server's API document (`tests/fixtures/xagent/opencode-sse/`, `recorded: false`).
Unverified: the prompt body shape, the default port (4096), the default user name of the basic auth, that
`/session/status` lists only working sessions, that a child abort frees a blocked parent
(R-opencode-blocking-observed saw the background route return false), and the SSE event field names.
Streaming: the HTTP port returns a whole body, so `logs` is a bounded read that ends at the byte cap or
the timeout; a live tail needs a streaming method on the port (filed as a follow-up).
