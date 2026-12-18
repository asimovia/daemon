"""relayws.py — the server half of RFC 6455 for the local cluster relay.

`wsframe.py` holds the frame arithmetic the daemon already had (one
unfragmented frame, blocking reads). The relay needs more of the protocol and
needs it without blocking: its sockets are all driven by one I/O thread
(`localrelay.py`), so input arrives in arbitrary chunks.

    rw_accept_key     the `Sec-WebSocket-Accept` value of a handshake
    RwDecoder         bytes in → events out: masking enforced, fragments
                      reassembled, control frames interleaved, a size limit
                      per message that never buffers what it refuses
    rw_text / rw_ping / rw_pong / rw_close   server frames (never masked)

A message above the limit is not a reason to drop the peer: its bytes are
discarded as they arrive and one `oversize` event is reported when it ends,
so the relay can answer with an `error` frame, as the cloud relay does. Past
`hard_limit` the peer is not worth keeping: protocol error 1009.

Every top-level name carries the `rw_` / `Rw` / `RW_` prefix (flat bundle).

Deps: wsframe (encode, opcodes).
"""

from __future__ import annotations

import base64
import hashlib
import struct
from typing import List, Optional, Tuple

from wsframe import OP_BINARY, OP_CLOSE, OP_CONT, OP_PING, OP_PONG, OP_TEXT, encode

RW_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
RW_MAX_MESSAGE = 64 * 1024  # bytes of one client message, across its fragments
RW_HARD_LIMIT = 4 * 1024 * 1024  # a message this long ends the connection
RW_MAX_CONTROL = 125

# Close codes (RFC 6455 §7.4.1) the relay uses.
RW_CLOSE_NORMAL = 1000
RW_CLOSE_GOING_AWAY = 1001
RW_CLOSE_PROTOCOL = 1002
RW_CLOSE_BAD_DATA = 1007
RW_CLOSE_POLICY = 1008
RW_CLOSE_TOO_BIG = 1009

# Events RwDecoder.feed returns, as (kind, value).
RW_EV_TEXT = "text"  # value: str
RW_EV_BINARY = "binary"  # value: None — the relay carries text only
RW_EV_OVERSIZE = "oversize"  # value: None — a message above the limit ended
RW_EV_PING = "ping"  # value: bytes to echo
RW_EV_PONG = "pong"  # value: None
RW_EV_CLOSE = "close"  # value: int close code the peer sent (1005 = none)
RW_EV_ERROR = "error"  # value: (close code, reason) — the stream is over

RwEvent = Tuple[str, object]


def rw_accept_key(sec_websocket_key: str) -> str:
    digest = hashlib.sha1((sec_websocket_key + RW_GUID).encode("ascii", "replace"))
    return base64.b64encode(digest.digest()).decode("ascii")


def rw_unmask(data: bytes, key: bytes) -> bytes:
    """XOR `data` with the 4-byte `key`, as one big-integer operation."""
    n = len(data)
    if not n:
        return b""
    pad = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big")


def rw_text(text: str) -> bytes:
    return encode(text.encode("utf-8"), opcode=OP_TEXT)


def rw_ping(payload: bytes = b"") -> bytes:
    return encode(payload[:RW_MAX_CONTROL], opcode=OP_PING)


def rw_pong(payload: bytes = b"") -> bytes:
    return encode(payload[:RW_MAX_CONTROL], opcode=OP_PONG)


def rw_close(code: int = RW_CLOSE_NORMAL, reason: str = "") -> bytes:
    body = struct.pack(">H", code) + reason.encode("utf-8")[: RW_MAX_CONTROL - 2]
    return encode(body, opcode=OP_CLOSE)


class RwDecoder:
    """Incremental decoder of the frames a CLIENT sends.

    `feed(data)` returns the events completed by those bytes. After an `error`
    or a `close` event the decoder is finished and ignores further input."""

    def __init__(
        self, max_message: int = RW_MAX_MESSAGE, hard_limit: int = RW_HARD_LIMIT
    ) -> None:
        self._max = max_message
        self._hard = max(hard_limit, max_message)
        self._buf = bytearray()  # bytes not yet parsed into a header
        self._done = False
        # the frame being read
        self._need = 0  # payload bytes of the current frame still to come
        self._in_frame = False
        self._opcode = 0
        self._fin = False
        self._key = b""
        self._frame = bytearray()  # its payload so far (masked); empty if skipping
        # the data message being assembled across fragments
        self._msg_opcode: Optional[int] = None
        self._msg = bytearray()
        self._msg_len = 0
        self._skipping = False

    @property
    def done(self) -> bool:
        return self._done

    def feed(self, data: bytes) -> List[RwEvent]:
        events: List[RwEvent] = []
        if self._done or not data:
            return events
        self._buf += data
        while not self._done:
            if not self._in_frame and not self._header(events):
                break
            if self._need:
                take = min(self._need, len(self._buf))
                if not take:
                    break
                if not (self._skipping and self._opcode < 0x8):
                    self._frame += self._buf[:take]
                del self._buf[:take]
                self._need -= take
                if self._need:
                    break
            self._end_frame(events)
        return events

    def _fail(self, events: List[RwEvent], code: int, reason: str) -> bool:
        self._done = True
        self._buf.clear()
        events.append((RW_EV_ERROR, (code, reason)))
        return False

    def _header(self, events: List[RwEvent]) -> bool:
        """Parse one frame header off the buffer. False = need more bytes (or
        the stream failed)."""
        buf = self._buf
        if len(buf) < 2:
            return False
        b0, b1 = buf[0], buf[1]
        if b0 & 0x70:
            return self._fail(events, RW_CLOSE_PROTOCOL, "reserved bits set")
        if not b1 & 0x80:
            return self._fail(events, RW_CLOSE_PROTOCOL, "client frames must be masked")
        opcode = b0 & 0x0F
        fin = bool(b0 & 0x80)
        length = b1 & 0x7F
        pos = 2
        if length == 126:
            if len(buf) < 4:
                return False
            length = struct.unpack_from(">H", buf, 2)[0]
            pos = 4
        elif length == 127:
            if len(buf) < 10:
                return False
            length = struct.unpack_from(">Q", buf, 2)[0]
            pos = 10
            if length >> 63:
                return self._fail(events, RW_CLOSE_PROTOCOL, "invalid length")
        if opcode >= 0x8:
            if opcode not in (OP_CLOSE, OP_PING, OP_PONG):
                return self._fail(events, RW_CLOSE_PROTOCOL, "unknown opcode")
            if not fin or (b1 & 0x7F) > RW_MAX_CONTROL:
                return self._fail(events, RW_CLOSE_PROTOCOL, "invalid control frame")
        elif opcode == OP_CONT:
            if self._msg_opcode is None:
                return self._fail(events, RW_CLOSE_PROTOCOL, "continuation of nothing")
        elif opcode in (OP_TEXT, OP_BINARY):
            if self._msg_opcode is not None:
                return self._fail(events, RW_CLOSE_PROTOCOL, "message interleaved")
        else:
            return self._fail(events, RW_CLOSE_PROTOCOL, "unknown opcode")
        if len(buf) < pos + 4:
            return False
        self._key = bytes(buf[pos : pos + 4])
        del buf[: pos + 4]
        self._opcode, self._fin, self._need = opcode, fin, length
        self._in_frame = True
        self._frame.clear()
        if opcode < 0x8:
            if opcode != OP_CONT:
                self._msg_opcode = opcode
                self._msg.clear()
                self._msg_len = 0
                self._skipping = False
            self._msg_len += length
            if self._msg_len > self._hard:
                return self._fail(events, RW_CLOSE_TOO_BIG, "message too big")
            if self._msg_len > self._max and not self._skipping:
                self._skipping = True
                self._msg.clear()
        return True

    def _end_frame(self, events: List[RwEvent]) -> None:
        self._in_frame = False
        opcode = self._opcode
        if opcode >= 0x8:
            payload = rw_unmask(bytes(self._frame), self._key)
            self._frame.clear()
            if opcode == OP_PING:
                events.append((RW_EV_PING, payload))
            elif opcode == OP_PONG:
                events.append((RW_EV_PONG, None))
            else:
                code = 1005
                if len(payload) == 1:
                    self._fail(events, RW_CLOSE_PROTOCOL, "invalid close frame")
                    return
                if len(payload) >= 2:
                    code = struct.unpack_from(">H", payload)[0]
                self._done = True
                self._buf.clear()
                events.append((RW_EV_CLOSE, code))
            return
        if not self._skipping:
            self._msg += rw_unmask(bytes(self._frame), self._key)
        self._frame.clear()
        if not self._fin:
            return
        kind, skipped = self._msg_opcode, self._skipping
        body = bytes(self._msg)
        self._msg_opcode = None
        self._msg.clear()
        self._msg_len = 0
        self._skipping = False
        if skipped:
            events.append((RW_EV_OVERSIZE, None))
        elif kind == OP_BINARY:
            events.append((RW_EV_BINARY, None))
        else:
            try:
                events.append((RW_EV_TEXT, body.decode("utf-8")))
            except UnicodeDecodeError:
                self._fail(events, RW_CLOSE_BAD_DATA, "invalid UTF-8")
