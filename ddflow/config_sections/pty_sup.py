"""The `[pty_sup]` section: the pty supervisor that owns a lane's terminal (RS-pty-supervisor).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _bool(v: object) -> str:
    return "" if isinstance(v, bool) else "must be true or false"


def _seconds(floor: float):
    def check(v: object) -> str:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return "must be a number of seconds"
        return "" if v >= floor else f"must be at least {floor:g}"

    return check


def _key(v: object) -> str:
    if isinstance(v, str) and len(v) == 1 and v.isascii() and not v.isprintable():
        return ""
    return 'must be one control character (a single byte a terminal sends for Ctrl+key, such as the default Ctrl-backslash, written "\\u001c")'


@declare("pty_sup")
@dataclass
class PtySupConfig:
    """A small ddflow-owned daemon that holds a lane's pty so the lane outlives its control agent."""

    enabled: bool = knob(
        True,
        doc="Whether `ddflow lanes pty <lane> --cmd ...` (and the `pty` lane transport) may start a pty supervisor. The supervisor forks the lane's command on a pty it owns, writes every output byte through the lane's io log (`[lane_io]`), serves a private Unix socket for attach, detach, resize, send and status, and keeps draining the pty when nobody is attached, so a lane is not blocked by a missing viewer and survives the death of the control agent that started it. Off refuses a start and leaves running supervisors alone.",
        check=_bool,
    )
    rows: int = knob(
        50,
        doc="Terminal rows a new lane's pty starts with; an attaching client's resize replaces them while it is attached.",
        check=int_at_least(1),
    )
    cols: int = knob(
        200,
        doc="Terminal columns a new lane's pty starts with; an attaching client's resize replaces them while it is attached.",
        check=int_at_least(1),
    )
    ring_bytes: int = knob(
        262_144,
        doc="Bytes of the newest raw output the supervisor keeps in memory for replay to an attaching client. Raw bytes are replayed (there is no terminal emulator): a screen redrawn since the oldest kept byte can show stale state, which is why an attach also asks the lane for a redraw (`redraw_on_attach`). The io log, not this ring, is the durable record.",
        check=int_at_least(0),
    )
    replay_bytes: int = knob(
        16_384,
        doc="Bytes of the newest output (at most `ring_bytes`) sent to a client when it attaches, so it sees the tail of what the lane said while it was away. 0 sends none; a client may ask for less.",
        check=int_at_least(0),
    )
    redraw_on_attach: bool = knob(
        True,
        doc="Whether an attach sets the pty's size to the client's and signals the lane's process group with SIGWINCH, so a full-screen program repaints. Raw replay alone can leave stale screen state.",
        check=_bool,
    )
    max_clients: int = knob(
        8,
        doc="Most clients attached to one lane at a time (one may write, the others are read-only). A client past it is refused with a reason.",
        check=int_at_least(1),
    )
    client_buffer_bytes: int = knob(
        1_048_576,
        doc="Bytes of output queued for one client that is not reading. Past it the client is disconnected (it can reattach and replay); the lane is never slowed down to wait for it.",
        check=int_at_least(4096),
    )
    input_buffer_bytes: int = knob(
        65_536,
        doc="Bytes of input waiting to be written to the pty while the lane is not reading it. Input past it is refused to the writer with a reason, never dropped silently.",
        check=int_at_least(1024),
    )
    max_packet_bytes: int = knob(
        262_144,
        doc="Largest packet the socket protocol accepts from a client (an input chunk, a send). A client that sends a larger one, or breaks the framing, is disconnected.",
        check=int_at_least(1024),
    )
    hello_timeout_s: float = knob(
        5.0,
        doc="Seconds a client may take to say hello after connecting, before it is dropped (a connection that never speaks cannot hold a slot).",
        check=_seconds(0.1),
    )
    idle_flush_s: float = knob(
        1.0,
        doc="Seconds of silence after which an unfinished output line (a prompt without a newline) is written to the io log, so the tail of the log is current while the lane waits for input.",
        check=_seconds(0.05),
    )
    log_input: bool = knob(
        False,
        doc="Whether the bytes a client types or sends are written to the io log (as redacted `in` frames). Off by default: input includes passwords typed with echo off, which the pty does not echo, so no redaction can see them. Off still records each attach, detach and send (who, how many bytes) as `meta` frames. On, the injected secrets and the session's secret patterns are removed first, as for output.",
        check=_bool,
    )
    detach_key: str = knob(
        "\x1c",
        doc="The one control character that detaches an interactive `ddflow lanes pty <lane> --attach` (default Ctrl-backslash). It is never sent to the lane.",
        check=_key,
    )
    stop_grace_s: float = knob(
        10.0,
        doc="Seconds the supervisor waits after SIGTERM to the lane's process group before it sends SIGKILL (`ddflow lanes pty <lane> --kind stop`). The exit is recorded either way.",
        check=_seconds(0.0),
    )
    exit_linger_s: float = knob(
        30.0,
        doc="Seconds the supervisor stays up after the lane's process ended, so an attached client sees the output tail and the exit; its state file (exit code, signal, log head) is kept afterwards. 0 exits at once.",
        check=_seconds(0.0),
    )
    start_timeout_s: float = knob(
        20.0,
        doc="Seconds a launcher waits for a new supervisor to report that it is running before it reports the start as failed and says what the supervisor wrote.",
        check=_seconds(0.5),
    )
    call_timeout_s: float = knob(
        5.0,
        doc="Seconds one call to a supervisor's socket (connect, hello, the answer) may take in `ddflow lanes pty`, the MCP `view=pty` and the `pty` lane transport. A supervisor that does not answer in time is reported unreachable, never waited for.",
        check=_seconds(0.1),
    )
    anchor_interval_s: int = knob(
        900,
        doc="Seconds between the notes (`session.note`, source `lane-io-anchor`) in which a running supervisor records the head of the lane's io log in the committed event log (as `[lane_io] anchor_interval_s` does for a headless lane). One more is written when the lane ends. 0 writes only the one at the end.",
        check=int_at_least(0),
    )
