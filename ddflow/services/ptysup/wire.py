"""The socket protocol of the pty supervisor: length-prefixed packets (RS-pty-supervisor).

A packet is one type byte, a 4-byte big-endian payload length and the payload. The payload of a
control packet is a small JSON object; of an input or output packet, raw bytes. The decoder is
incremental and bounded: a length past ``max_packet`` or an unknown type is a `WireError`, and the
holder drops that connection (a client that breaks the framing is never resynchronised).

Client to supervisor: HELLO (JSON: mode ro|rw, owner, epoch, client, rows, cols, replay), INPUT,
RESIZE (JSON rows, cols), SIGNAL (JSON sig), REDRAW, STATUS, DETACH. Supervisor to client: ACCEPT
(JSON status), REFUSE (JSON reason), OUTPUT, STATUS_REPLY (JSON), EXIT (JSON code, signal), BYE.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from typing import Any

HELLO, INPUT, RESIZE, SIGNAL, REDRAW, STATUS, DETACH = b"H", b"I", b"Z", b"K", b"R", b"S", b"D"
ACCEPT, REFUSE, OUTPUT, REPLY, EXIT, BYE = b"A", b"E", b"O", b"N", b"X", b"B"
TYPES = frozenset(
    {HELLO, INPUT, RESIZE, SIGNAL, REDRAW, STATUS, DETACH, ACCEPT, REFUSE, OUTPUT, REPLY, EXIT, BYE}
)
_HEAD = struct.Struct(">cI")
PROTOCOL = 1  #: the protocol version a hello names; a supervisor refuses another


class WireError(ValueError):
    """The peer broke the framing: an oversized length or an unknown packet type."""


def pack(kind: bytes, payload: bytes = b"") -> bytes:
    return _HEAD.pack(kind, len(payload)) + payload


def pack_json(kind: bytes, obj: dict[str, Any]) -> bytes:
    return pack(kind, json.dumps(obj, separators=(",", ":")).encode())


def unjson(payload: bytes) -> dict[str, Any]:
    """The JSON object of a control payload; an empty or invalid one is `{}` (the caller refuses)."""
    try:
        got = json.loads(payload.decode("utf-8", "replace")) if payload else {}
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


@dataclass
class Decoder:
    """Feeds on bytes, yields whole packets; never holds more than one packet plus a header."""

    max_packet: int
    _buf: bytearray = field(default_factory=bytearray)

    def feed(self, data: bytes) -> list[tuple[bytes, bytes]]:
        self._buf += data
        out: list[tuple[bytes, bytes]] = []
        while len(self._buf) >= _HEAD.size:
            kind, size = _HEAD.unpack_from(self._buf)
            if kind not in TYPES:
                raise WireError(f"unknown packet type {kind!r}")
            if size > self.max_packet:
                raise WireError(f"packet of {size} bytes is over the {self.max_packet} byte cap")
            if len(self._buf) < _HEAD.size + size:
                break
            out.append((kind, bytes(self._buf[_HEAD.size : _HEAD.size + size])))
            del self._buf[: _HEAD.size + size]
        return out
