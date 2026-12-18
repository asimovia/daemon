"""The relay's RFC 6455 server half (relayws.py).

Guards: a client frame must be masked; fragments reassemble with control
frames in between; input may arrive one byte at a time; a message above
64 KiB is discarded without being buffered and the stream stays usable; a
broken stream ends with the right close code."""

from __future__ import annotations

import os
import struct

import pytest

import relayws as rw
import wsframe
from relay_support import frame_bytes

T, B, C = wsframe.OP_TEXT, wsframe.OP_BINARY, wsframe.OP_CONT


def feed_all(dec: rw.RwDecoder, data: bytes, step: int = 0):
    if not step:
        return dec.feed(data)
    out = []
    for i in range(0, len(data), step):
        out += dec.feed(data[i : i + step])
    return out


def test_accept_key_rfc_example() -> None:
    assert (
        rw.rw_accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    )


def test_unmask_matches_the_reference_xor() -> None:
    for n in (0, 1, 3, 4, 5, 127, 1000):
        data, key = os.urandom(n), os.urandom(4)
        assert rw.rw_unmask(data, key) == wsframe.mask_payload(data, key)
    assert rw.rw_unmask(b"\x00\x00abc", b"\x00\x00\x00\x00") == b"\x00\x00abc"


@pytest.mark.parametrize("step", [0, 1, 7])
@pytest.mark.parametrize("size", [0, 5, 125, 126, 300, 65535, 65536])
def test_text_of_every_length_encoding(size, step) -> None:
    text = "a" * size
    events = feed_all(
        rw.RwDecoder(), frame_bytes(text.encode(), T), step if size < 2000 else 0
    )
    assert events == [(rw.RW_EV_TEXT, text)]


def test_two_frames_in_one_chunk_and_utf8() -> None:
    data = frame_bytes("héllo ✓".encode(), T) + frame_bytes(b"two", T)
    assert rw.RwDecoder().feed(data) == [
        (rw.RW_EV_TEXT, "héllo ✓"),
        (rw.RW_EV_TEXT, "two"),
    ]


@pytest.mark.parametrize("step", [0, 1])
def test_fragmented_message_with_a_ping_in_the_middle(step) -> None:
    data = (
        frame_bytes(b"hel", T, fin=False)
        + frame_bytes(b"p1", wsframe.OP_PING)
        + frame_bytes(b"lo ", C, fin=False)
        + frame_bytes(b"", C, fin=False)
        + frame_bytes(b"world", C)
    )
    assert feed_all(rw.RwDecoder(), data, step) == [
        (rw.RW_EV_PING, b"p1"),
        (rw.RW_EV_TEXT, "hello world"),
    ]


def test_utf8_split_across_fragments_is_one_valid_text() -> None:
    raw = "✓".encode()
    data = frame_bytes(raw[:1], T, fin=False) + frame_bytes(raw[1:], C)
    assert rw.RwDecoder().feed(data) == [(rw.RW_EV_TEXT, "✓")]


def test_pong_binary_and_close() -> None:
    dec = rw.RwDecoder()
    assert dec.feed(frame_bytes(b"", wsframe.OP_PONG)) == [(rw.RW_EV_PONG, None)]
    assert dec.feed(frame_bytes(b"\x00\x01", B)) == [(rw.RW_EV_BINARY, None)]
    assert dec.feed(
        frame_bytes(struct.pack(">H", 1001) + b"bye", wsframe.OP_CLOSE)
    ) == [(rw.RW_EV_CLOSE, 1001)]
    assert dec.done and dec.feed(frame_bytes(b"late", T)) == []
    assert rw.RwDecoder().feed(frame_bytes(b"", wsframe.OP_CLOSE)) == [
        (rw.RW_EV_CLOSE, 1005)
    ]


def _error(data: bytes):
    dec = rw.RwDecoder()
    events = dec.feed(data)
    assert dec.done and events[-1][0] == rw.RW_EV_ERROR
    return events[-1][1][0]


def test_protocol_errors() -> None:
    assert _error(frame_bytes(b"hi", T, mask=False)) == 1002, "unmasked client frame"
    rsv = bytearray(frame_bytes(b"hi", T))
    rsv[0] |= 0x40
    assert _error(bytes(rsv)) == 1002
    assert _error(frame_bytes(b"x", C)) == 1002, "continuation of nothing"
    assert _error(frame_bytes(b"a", T, fin=False) + frame_bytes(b"b", T)) == 1002
    assert _error(frame_bytes(b"x", 0x3)) == 1002, "reserved data opcode"
    assert _error(frame_bytes(b"x", 0xB)) == 1002, "reserved control opcode"
    assert _error(frame_bytes(b"x", wsframe.OP_PING, fin=False)) == 1002
    assert _error(frame_bytes(b"x" * 126, wsframe.OP_PING)) == 1002
    assert _error(frame_bytes(b"\x03", wsframe.OP_CLOSE)) == 1002, "1-byte close body"
    assert _error(b"\x81\xff" + b"\xff" * 8 + b"abcd") == 1002, (
        "length with the top bit"
    )
    assert _error(frame_bytes(b"\xff\xfe", T)) == 1007, "invalid UTF-8"


def test_oversize_message_is_discarded_and_the_stream_goes_on() -> None:
    dec = rw.RwDecoder()
    big = frame_bytes(b"x" * (rw.RW_MAX_MESSAGE + 1), T)
    events = []
    for i in range(0, len(big), 4096):
        events += dec.feed(big[i : i + 4096])
        assert len(dec._msg) == 0 and len(dec._frame) == 0, "nothing of it is kept"
        assert len(dec._buf) <= 4096 + 14
    assert events == [(rw.RW_EV_OVERSIZE, None)]
    assert dec.feed(frame_bytes(b"still here", T)) == [(rw.RW_EV_TEXT, "still here")]


def test_oversize_across_fragments_keeps_control_frames_working() -> None:
    dec = rw.RwDecoder(max_message=10)
    data = (
        frame_bytes(b"12345678", T, fin=False)
        + frame_bytes(b"9ab", C, fin=False)  # crosses the limit here
        + frame_bytes(b"k", wsframe.OP_PING)
        + frame_bytes(b"tail", C)
        + frame_bytes(b"ok", T)
    )
    assert feed_all(dec, data, 3) == [
        (rw.RW_EV_PING, b"k"),
        (rw.RW_EV_OVERSIZE, None),
        (rw.RW_EV_TEXT, "ok"),
    ]


def test_a_message_past_the_hard_limit_ends_the_connection() -> None:
    dec = rw.RwDecoder(max_message=10, hard_limit=100)
    header = b"\x81\xfe" + struct.pack(">H", 101) + b"abcd"
    assert dec.feed(header)[-1] == (rw.RW_EV_ERROR, (1009, "message too big"))
    # declared, never sent: refused from the header alone
    dec2 = rw.RwDecoder()
    huge = b"\x81\xff" + struct.pack(">Q", 2**40) + b"abcd"
    assert dec2.feed(huge)[-1][1][0] == 1009


def test_server_frames_are_unmasked_and_well_formed() -> None:
    def parse(data: bytes):
        it = iter(data)
        return wsframe.read_frame(lambda n: bytes(next(it) for _ in range(n)))

    assert not rw.rw_text("x")[1] & 0x80
    f = parse(rw.rw_text("héllo"))
    assert (f.opcode, f.payload.decode(), f.fin) == (T, "héllo", True)
    f = parse(rw.rw_close(4001, "replaced"))
    assert (
        f.opcode == wsframe.OP_CLOSE
        and f.payload == struct.pack(">H", 4001) + b"replaced"
    )
    assert len(parse(rw.rw_close(1000, "r" * 500)).payload) == 125
    assert parse(rw.rw_ping(b"a")).opcode == wsframe.OP_PING
    assert parse(rw.rw_pong(b"a" * 200)).payload == b"a" * 125
    assert len(parse(rw.rw_text("y" * 70000)).payload) == 70000
