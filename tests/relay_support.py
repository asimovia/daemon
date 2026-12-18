"""Test support for the local cluster relay: a small RFC 6455 CLIENT and a
collaboration identity (Ed25519 `did:key`, join proofs), stdlib only.

The client is deliberately independent of `relayws.RwDecoder` (it reads with
blocking `wsframe.read_frame`), so the relay's codec is checked against a
second implementation."""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import crypto_ed25519 as ed  # noqa: E402
import wsframe  # noqa: E402

VECTORS_CANDIDATES = [
    Path(__file__).resolve().parents[2]
    / "api/edge/src/standard/companions/collab-vectors.json",
    Path(__file__).resolve().parent / "fixtures" / "collab-vectors.json",
]


def load_vectors() -> Dict[str, Any]:
    """The shared vectors: the standard's own file when the repos sit side by
    side, else the copy kept with the tests."""
    for p in VECTORS_CANDIDATES:
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    raise FileNotFoundError("collab-vectors.json")


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def b64u_json(obj: Any) -> str:
    return b64u(json.dumps(obj, separators=(",", ":")).encode())


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


class Identity:
    """A deterministic test identity: an Ed25519 key and its `did:key`."""

    def __init__(self, seed_byte: int) -> None:
        self.seed = bytes([seed_byte]) * 32
        self.pub = ed.ed25519_publickey(self.seed)
        self.did = "did:key:z" + _b58(b"\xed\x01" + self.pub)

    def proof(
        self,
        cluster_id: str,
        agent: str,
        ts: Optional[int] = None,
        n: Optional[str] = None,
    ) -> str:
        ts = int(time.time()) if ts is None else ts
        n = n or b64u(os.urandom(16))
        msg = f"collab.v1 join|{cluster_id}|{agent}|{ts}|{n}".encode()
        sig = b64u(ed.ed25519_sign(msg, self.seed, self.pub))
        return b64u_json({"ts": ts, "n": n, "sig": sig})


def meta_of(kind: str, fill: str) -> str:
    return b64u_json(
        {
            "v": 1,
            "proto": ["collab.v1"],
            "kind": kind,
            "pk": fill * 43,
            "mac": fill.lower() * 43,
        }
    )


class WSTestClient:
    """A WebSocket client over an already connected socket. A reader thread
    collects JSON frames in `frames`, raw non-JSON text in `texts`, and answers
    protocol pings (unless `answer_pings` is off)."""

    def __init__(
        self, sock: socket.socket, *, start: bool = True, pending: bytes = b""
    ) -> None:
        self.sock = sock
        # bytes read past the handshake's blank line: on a plain socket the
        # relay's first frame can arrive in the same segment as its 101
        self._pending = bytearray(pending)
        self.frames: List[Dict[str, Any]] = []
        self.texts: List[str] = []
        self.pongs = 0
        self.pings = 0
        self.close_code: Optional[int] = None
        self.close_reason = ""
        self.eof = threading.Event()
        self.answer_pings = True
        self._cv = threading.Condition()
        self._wlock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        if start:
            self.start()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    # ── reading ──
    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray(self._pending[:n])
        del self._pending[:n]
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                return b""
            buf += chunk
        return bytes(buf)

    def _reader(self) -> None:
        parts: List[bytes] = []
        try:
            while True:
                fr = wsframe.read_frame(self._recv_exact)
                if fr is None:
                    break
                if fr.opcode == wsframe.OP_PING:
                    self.pings += 1
                    if self.answer_pings:
                        self._send(fr.payload, wsframe.OP_PONG)
                    continue
                if fr.opcode == wsframe.OP_PONG:
                    with self._cv:
                        self.pongs += 1
                        self._cv.notify_all()
                    continue
                if fr.opcode == wsframe.OP_CLOSE:
                    with self._cv:
                        if len(fr.payload) >= 2:
                            self.close_code = struct.unpack(">H", fr.payload[:2])[0]
                            self.close_reason = fr.payload[2:].decode(
                                "utf-8", "replace"
                            )
                        else:
                            self.close_code = 1005
                        self._cv.notify_all()
                    try:
                        self._send(fr.payload[:2], wsframe.OP_CLOSE)
                    except OSError:
                        pass
                    continue
                parts.append(fr.payload)
                if not fr.fin:
                    continue
                text = b"".join(parts).decode("utf-8")
                parts = []
                with self._cv:
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict):
                        self.frames.append(obj)
                    else:
                        self.texts.append(text)
                    self._cv.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self._cv:
                self.eof.set()
                self._cv.notify_all()

    def wait(self, pred: Callable[["WSTestClient"], Any], timeout: float = 5.0) -> Any:
        """Block until `pred(self)` is truthy; return its value (None on timeout)."""
        deadline = time.time() + timeout
        with self._cv:
            while True:
                got = pred(self)
                if got:
                    return got
                left = deadline - time.time()
                if left <= 0:
                    return None
                self._cv.wait(left)

    def wait_frame(
        self, kind: str, timeout: float = 5.0, **match: Any
    ) -> Optional[Dict[str, Any]]:
        def find(c: "WSTestClient") -> Optional[Dict[str, Any]]:
            for f in c.frames:
                if f.get("kind") == kind and all(
                    f.get(k) == v for k, v in match.items()
                ):
                    return f
            return None

        return self.wait(find, timeout)

    def of(self, kind: str) -> List[Dict[str, Any]]:
        with self._cv:
            return [f for f in self.frames if f.get("kind") == kind]

    def mark(self) -> int:
        with self._cv:
            return len(self.frames)

    def since(self, mark: int, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._cv:
            return [
                f for f in self.frames[mark:] if kind is None or f.get("kind") == kind
            ]

    # ── writing (masked, as a client must) ──
    def _send(self, payload: bytes, opcode: int) -> None:
        with self._wlock:
            self.sock.sendall(wsframe.encode(payload, opcode=opcode, mask=True))

    def send_text(self, text: str) -> None:
        self._send(text.encode("utf-8"), wsframe.OP_TEXT)

    def send(self, obj: Any) -> None:
        self.send_text(json.dumps(obj))

    def send_raw(self, data: bytes) -> None:
        with self._wlock:
            self.sock.sendall(data)

    def ping(self, payload: bytes = b"hi") -> None:
        self._send(payload, wsframe.OP_PING)

    def close(self) -> None:
        try:
            self._send(struct.pack(">H", 1000), wsframe.OP_CLOSE)
        except OSError:
            pass
        self.eof.wait(3.0)
        try:
            self.sock.close()
        except OSError:
            pass

    def kill(self) -> None:
        """Drop the TCP connection with no close frame."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def frame_bytes(
    payload: bytes, opcode: int, *, fin: bool = True, mask: bool = True
) -> bytes:
    """One client frame with full control of FIN (for fragmentation tests)."""
    data = bytearray(wsframe.encode(payload, opcode=opcode, mask=mask))
    if not fin:
        data[0] &= 0x7F
    return bytes(data)


class Upgrade:
    """Result of an HTTP upgrade attempt."""

    def __init__(
        self,
        status: int,
        headers: Dict[str, str],
        body: bytes,
        ws: Optional[WSTestClient],
    ):
        self.status = status
        self.headers = headers
        self.body = body
        self.ws = ws

    @property
    def json(self) -> Dict[str, Any]:
        try:
            return json.loads(self.body.decode("utf-8"))
        except ValueError:
            return {}


def upgrade(
    base: str,
    path_and_query: str,
    headers: Optional[Dict[str, str]] = None,
    *,
    method: str = "GET",
) -> Upgrade:
    """Open a TCP (or TLS, unverified: the test daemon is reached by address)
    connection to `base` and send a WebSocket handshake."""
    u = urlsplit(base)
    raw = socket.create_connection((u.hostname, u.port), timeout=10)
    if u.scheme == "https":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = ctx.wrap_socket(raw, server_hostname=u.hostname)
    hdrs = {
        "Host": f"{u.hostname}:{u.port}",
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Sec-WebSocket-Version": "13",
    }
    for k, v in (headers or {}).items():
        if v is None:
            hdrs.pop(k, None)
        else:
            hdrs[k] = v
    req = (
        f"{method} {path_and_query} HTTP/1.1\r\n"
        + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        + "\r\n"
    )
    raw.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = raw.recv(4096)
        if not chunk:
            break
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = (
        int(lines[0].split(" ")[1]) if lines and len(lines[0].split(" ")) > 1 else 0
    )
    got = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        got[k.strip().lower()] = v.strip()
    if status == 101:
        raw.settimeout(None)
        return Upgrade(status, got, b"", WSTestClient(raw, pending=rest))
    want = int(got.get("content-length", "0"))
    while len(rest) < want:
        chunk = raw.recv(4096)
        if not chunk:
            break
        rest += chunk
    raw.close()
    return Upgrade(status, got, rest, None)


def ws_path(
    cid: str,
    token: str,
    agent: str,
    *,
    did: str = "",
    meta: str = "",
    proof: str = "",
    extra: str = "",
) -> str:
    q = f"/v1/clusters/{cid}/ws?token={token}&agent={quote(agent)}"
    if did:
        q += f"&did={quote(did)}"
    if meta:
        q += f"&meta={meta}"
    if proof:
        q += f"&proof={proof}"
    return q + extra
