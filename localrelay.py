"""localrelay.py — the daemon as the meeting point of private clusters on loopback.

Coding agents on one machine can meet in a cluster without their traffic
leaving it: the daemon serves the cluster WebSocket protocol on its own
listener (connection mode 2 of the collaboration companion). It is a relay
and nothing more: payloads are sealed end to end by the clients, and the
relay keeps no message — no history, no text buffer, no boards, no monitor
sockets, no public clusters.

    POST   /v1/clusters            create → {cluster_id, token, admin_token, ws, …}
    GET    /v1/clusters            what this relay is (features, limits)
    DELETE /v1/clusters/<id>       admin token → every socket is told, then closed
    GET    /v1/clusters/<id>/ws    the channel (WebSocket)

Who may reach it. The listener binds loopback; on top of that every request
here is refused when its peer is not loopback, when its `Host` is not one of
the daemon's own names, and when it carries an `Origin` header at all: a
browser always sends one on a WebSocket handshake and on a cross-origin POST,
and no page — the cockpit included — has business on this surface. No
response carries a CORS header.

Threads. ONE thread (`relay-io`) owns every relay socket: it reads, writes
and closes them, all non-blocking, through one selector. Request workers only
validate a join, answer the handshake and hand the socket over; they queue
bytes for other sockets but never write to them. So a socket never has two
writers (the rule `hub.WSClient` documents for TLS sockets holds by
construction), and a peer that stops reading costs a bounded buffer, then its
connection — never anybody else's delivery.

State. `self._lock` guards all of it. What is persisted is one small file in
the daemon's data directory, mode 0600: cluster id, name and the SHA-256 of
the two tokens. Members, nonces, counters and rate buckets are memory only.

Every top-level name carries the `rl_` / `Rl` / `RL_` prefix (flat bundle).

Deps: relayproto, relayws, wsframe (via relayws), utils.
"""

from __future__ import annotations

import collections
import hmac
import ipaddress
import json
import os
import selectors
import socket
import ssl
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from relayproto import (
    RP_META_MAX_BYTES,
    RP_NONCE_CACHE_MAX,
    RP_NONCE_TTL_S,
    RpNonceCache,
    rp_build_roster,
    rp_envelope,
    rp_extract_text,
    rp_gen_admin_token,
    rp_gen_cluster_id,
    rp_gen_token,
    rp_handle_free,
    rp_json_dumps,
    rp_parse_client_frame,
    rp_parse_meta,
    rp_token_hash,
    rp_verify_join_proof,
)
from relayws import (
    RW_CLOSE_GOING_AWAY,
    RW_CLOSE_NORMAL,
    RW_EV_CLOSE,
    RW_EV_ERROR,
    RW_EV_OVERSIZE,
    RW_EV_PING,
    RW_EV_TEXT,
    RW_MAX_MESSAGE,
    RwDecoder,
    rw_accept_key,
    rw_close,
    rw_ping,
    rw_pong,
    rw_text,
)
from utils import _log

RL_FEATURES = ["meta", "proof"]
RL_FEATURE_FLAG = "cluster.relay.local.v1"  # advertised in GET /health
RL_WS_REPLACED = 4001

# ── limits (all in memory, all bounded) ─────────────────────────────────
RL_MAX_CLUSTERS = 256
RL_CREATE_BURST = 30  # cluster creations: a burst, then one a second
RL_CREATE_PER_S = 1.0
RL_MAX_CONNS_PER_CLUSTER = 64
RL_MAX_CONNS_TOTAL = 256
RL_JOINS_PER_S = 100  # upgrades a second, per cluster
RL_PROOF_CONCURRENCY = 2  # signature checks running at once
RL_PROOF_WAITING = 8  # joins allowed to queue for one
RL_MSG_PER_S = 10.0  # per socket
RL_MSG_BURST = 40.0
RL_HANDLE_WINDOW_S = 10.0  # per handle: at most RL_HANDLE_CAP in the window
RL_HANDLE_CAP = 40
RL_HANDLE_TABLE = 2048
RL_OUT_MAX_BYTES = 1024 * 1024  # queued for one socket; past it the socket goes
RL_PING_AFTER_S = 30.0  # silence before the relay pings a socket
RL_DEAD_AFTER_S = 90.0  # silence before it gives the socket up
RL_CLOSE_GRACE_S = 5.0  # time a closing socket has to take its last frames
RL_HANDSHAKE_GRACE_S = 15.0  # time an admitted join has to finish its handshake
RL_CLUSTER_IDLE_TTL_S = (
    30 * 24 * 3600
)  # a cluster nobody connected to for this long is dropped
RL_STORE_VERSION = 1

_RL_HOSTS = ("127.0.0.1", "localhost", "::1", "daemon.meshkore.com")
_RL_HOST_SUFFIX = ".daemon.meshkore.com"


def _rl_now() -> int:
    return int(time.time())


def _rl_frame(kind: str, **extra: Any) -> str:
    return rp_json_dumps({"kind": kind, "ts": _rl_now(), **extra})


class RlConn:
    """One member socket. Touched under the relay lock; its `sock` only by the
    I/O thread once attached."""

    __slots__ = (
        "sock", "cluster", "agent", "did", "meta", "client", "dec",
        "out", "out_bytes", "cur", "left", "gone", "closing", "closed",
        "close_deadline", "tokens", "tokens_at", "last_rx", "last_ping",
        "registered", "want_write", "born", "drop_when_flushed",
    )  # fmt: skip

    def __init__(
        self,
        cluster: "RlCluster",
        agent: str,
        did: Optional[str],
        meta: Optional[str],
        client: str,
    ) -> None:
        now = time.monotonic()
        self.sock: Optional[socket.socket] = None
        self.cluster = cluster
        self.agent = agent
        self.did = did
        self.meta = meta
        self.client = client
        self.dec = RwDecoder()
        self.out: Deque[bytes] = collections.deque()
        self.out_bytes = 0
        self.cur: Optional[bytes] = None  # the chunk being written
        self.left = False  # no longer a member (presence already settled)
        self.gone = False  # replaced by a newer socket of the same identity
        self.closing = False  # a close frame is queued; no more input is routed
        self.closed = False  # socket released
        self.close_deadline = 0.0
        self.tokens = RL_MSG_BURST
        self.tokens_at = now
        self.last_rx = now
        self.last_ping = now
        self.registered = False
        self.want_write = False
        self.born = now
        # Release the socket as soon as its queue is written (the peer asked
        # to close, or broke the protocol) instead of waiting for its answer.
        self.drop_when_flushed = False


class RlCluster:
    __slots__ = (
        "id", "name", "token_hash", "admin_hash", "created", "idle_since",
        "members", "count", "seq", "joins", "handle_rate",
    )  # fmt: skip

    def __init__(
        self,
        cid: str,
        name: str,
        token_hash: str,
        admin_hash: str,
        created: int,
        idle_since: int,
    ) -> None:
        self.id = cid
        self.name = name
        self.token_hash = token_hash
        self.admin_hash = admin_hash
        self.created = created
        self.idle_since = idle_since  # last time it had no member (0 = it has one)
        self.members: Dict[str, List[RlConn]] = {}  # handle → its live sockets
        self.count = 0  # sockets admitted and not yet left
        self.seq = 0  # plain-text messages relayed since the daemon started
        self.joins: Deque[float] = collections.deque()
        self.handle_rate: Dict[str, Deque[float]] = {}

    def record(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "token_hash": self.token_hash,
            "admin_hash": self.admin_hash,
            "created": self.created,
            "idle_since": self.idle_since,
        }


class RlRefused(Exception):
    """A request the relay answers with an HTTP status and a JSON body."""

    def __init__(self, status: int, body: Dict[str, Any], retry_after: int = 0):
        super().__init__(body.get("error", ""))
        self.status = status
        self.body = body
        self.retry_after = retry_after


class LocalRelay:
    def __init__(self, data_dir: Path, hijack_registry: Optional[set] = None) -> None:
        self._dir = Path(data_dir)
        self._file = self._dir / "clusters.json"
        self._lock = threading.RLock()
        self._clusters: Dict[str, RlCluster] = {}
        self._loaded = False
        self._total = 0
        self._nonces = RpNonceCache(RP_NONCE_CACHE_MAX, RP_NONCE_TTL_S)
        self._create_tokens = float(RL_CREATE_BURST)
        self._create_at = time.monotonic()
        self._proof_sem = threading.BoundedSemaphore(RL_PROOF_CONCURRENCY)
        self._proof_queue = 0
        # I/O thread state
        self._hijacked = hijack_registry
        self._thread: Optional[threading.Thread] = None
        self._sel: Optional[selectors.BaseSelector] = None
        self._wake_r: Optional[socket.socket] = None
        self._wake_w: Optional[socket.socket] = None
        self._stop = False
        self._conns: set = set()  # every conn not yet closed (attached or not)
        self._attach: List[RlConn] = []  # handed over, to be registered
        self._dirty: set = set()  # conns with something new to write
        self._again: set = set()  # conns with input left unread (fairness)
        self._last_tick = 0.0
        self._last_sweep = 0.0

    # ── persistence: ids, names and token hashes only ──────────────────

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            _log(f"relay: cluster records unreadable ({e}); starting empty")
            return
        now = _rl_now()
        clusters = raw.get("clusters") if isinstance(raw, dict) else None
        for cid, rec in (clusters or {}).items():
            try:
                c = RlCluster(
                    str(cid),
                    str(rec.get("name") or "private cluster")[:80],
                    str(rec["token_hash"]),
                    str(rec["admin_hash"]),
                    int(rec.get("created") or now),
                    int(rec.get("idle_since") or now),
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            self._clusters[c.id] = c
        self._sweep_idle(now)

    def _save(self) -> None:
        body = {
            "version": RL_STORE_VERSION,
            "clusters": {cid: c.record() for cid, c in self._clusters.items()},
        }
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self._dir, 0o700)
            except OSError:
                pass
            tmp = self._file.with_suffix(".json.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(body, indent=1))
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self._file)
        except OSError as e:
            _log(f"relay: could not write cluster records ({e})")

    def _sweep_idle(self, now: int) -> None:
        """Drop clusters nobody has been connected to for RL_CLUSTER_IDLE_TTL_S."""
        stale = [
            cid
            for cid, c in self._clusters.items()
            if not c.count
            and c.idle_since
            and now - c.idle_since > RL_CLUSTER_IDLE_TTL_S
        ]
        for cid in stale:
            del self._clusters[cid]
            self._nonces.drop_prefix(cid + "|")
        if stale:
            self._save()

    # ── create / delete ────────────────────────────────────────────────

    def create(self, name: str) -> Dict[str, str]:
        with self._lock:
            self._load()
            mono = time.monotonic()
            self._create_tokens = min(
                float(RL_CREATE_BURST),
                self._create_tokens + (mono - self._create_at) * RL_CREATE_PER_S,
            )
            self._create_at = mono
            if self._create_tokens < 1:
                raise RlRefused(429, {"error": "rate_limited", "retry_ms": 1000}, 1)
            now = _rl_now()
            if len(self._clusters) >= RL_MAX_CLUSTERS:
                self._sweep_idle(now)
            if len(self._clusters) >= RL_MAX_CLUSTERS:
                raise RlRefused(
                    429,
                    {
                        "error": "too_many_clusters",
                        "detail": f"this relay holds at most {RL_MAX_CLUSTERS} clusters; "
                        "delete one (DELETE /v1/clusters/<id> with its admin token)",
                    },
                )
            self._create_tokens -= 1
            cid = rp_gen_cluster_id()
            while cid in self._clusters:
                cid = rp_gen_cluster_id()
            token, admin = rp_gen_token(), rp_gen_admin_token()
            self._clusters[cid] = RlCluster(
                cid, name, rp_token_hash(token), rp_token_hash(admin), now, now
            )
            self._save()
            return {
                "cluster_id": cid,
                "token": token,
                "admin_token": admin,
                "name": name,
            }

    def delete(self, cid: str, presented: str) -> None:
        with self._lock:
            self._load()
            c = self._clusters.get(cid)
            if c is None:
                raise RlRefused(404, {"error": "cluster_not_found"})
            if not hmac.compare_digest(rp_token_hash(presented), c.admin_hash):
                raise RlRefused(401, {"error": "invalid_admin_token"})
            bye = rw_text(_rl_frame("closed", reason="cluster deleted by its admin"))
            for conns in list(c.members.values()):
                for conn in list(conns):
                    conn.left = True  # the cluster is gone: nobody is told who left
                    self._queue(conn, bye)
                    self._close(conn, RW_CLOSE_NORMAL, "cluster deleted")
            c.members.clear()
            self._total -= c.count
            c.count = 0
            del self._clusters[cid]
            self._nonces.drop_prefix(cid + "|")
            self._save()
        self._wake()

    # ── join ───────────────────────────────────────────────────────────

    def check_token(self, cid: str, token: str) -> None:
        """Cluster exists, the join token is right, and it is not being flooded
        with upgrades. Raises RlRefused."""
        with self._lock:
            self._load()
            c = self._clusters.get(cid)
            if c is None:
                raise RlRefused(404, {"error": "cluster_not_found"})
            if not token or not hmac.compare_digest(rp_token_hash(token), c.token_hash):
                raise RlRefused(401, {"error": "invalid_cluster_token"})

    def count_join(self, cid: str) -> None:
        with self._lock:
            c = self._clusters.get(cid)
            if c is None:
                raise RlRefused(404, {"error": "cluster_not_found"})
            mono = time.monotonic()
            while c.joins and mono - c.joins[0] >= 1.0:
                c.joins.popleft()
            if len(c.joins) >= RL_JOINS_PER_S:
                raise RlRefused(
                    429, {"error": "join_rate_limited", "retry_ms": 1000}, 1
                )
            c.joins.append(mono)

    def verify_proof(
        self, cid: str, agent: str, did: Optional[str], proof: Optional[str]
    ) -> Tuple[int, str]:
        """The one expensive step of a join (an Ed25519 check in pure Python),
        run on the request's worker, outside the relay lock, a bounded number
        at a time. Returns the proof's (ts, n). Raises RlRefused."""
        with self._lock:
            if self._proof_queue >= RL_PROOF_CONCURRENCY + RL_PROOF_WAITING:
                raise RlRefused(
                    429,
                    {
                        "error": "join_rate_limited",
                        "detail": "too many joins are proving a key right now",
                        "retry_ms": 2000,
                    },
                    2,
                )
            self._proof_queue += 1
        try:
            with self._proof_sem:
                ok, error, detail, ts, n = rp_verify_join_proof(
                    cid, agent, did, proof, _rl_now()
                )
        finally:
            with self._lock:
                self._proof_queue -= 1
        if not ok:
            raise RlRefused(401, {"error": error, "detail": detail})
        return ts, n

    def admit(
        self,
        cid: str,
        agent: str,
        did: Optional[str],
        meta: Optional[str],
        client: str,
        nonce: Optional[str],
    ) -> RlConn:
        """Decide a join atomically and, if it is accepted, make the member:
        its `ready`, the presence the others get and the takeover of its older
        sockets are all queued here. `nonce` is the n of an already verified
        proof (a join with `meta`), else None. Raises RlRefused."""
        with self._lock:
            c = self._clusters.get(cid)
            if c is None:
                raise RlRefused(404, {"error": "cluster_not_found"})
            existing = [s for s in c.members.get(agent, []) if not s.gone]
            now = _rl_now()
            replaced: List[RlConn] = []
            if meta:
                if any(s.did != did for s in existing):
                    raise RlRefused(409, {"error": "identity_already_connected"})
                key = f"{cid}|{nonce}"
                if self._nonces.has(key, now):
                    raise RlRefused(
                        401,
                        {
                            "error": "proof_replayed",
                            "detail": "this proof was already used; sign a new one "
                            "with a fresh nonce",
                        },
                    )
                if not self._nonces.add(key, now):
                    raise RlRefused(
                        429,
                        {
                            "error": "join_rate_limited",
                            "detail": "too many recent joins on this relay",
                            "retry_ms": 10000,
                        },
                        10,
                    )
                replaced = existing
            else:
                if any(s.meta for s in existing):
                    raise RlRefused(409, {"error": "identity_already_connected"})
                if not rp_handle_free([s.did for s in existing], did):
                    raise RlRefused(
                        409,
                        {
                            "error": "handle already connected under a different identity"
                        },
                    )
            # A takeover frees as many places as it takes.
            if (
                self._total - len(replaced) >= RL_MAX_CONNS_TOTAL
                or c.count - len(replaced) >= RL_MAX_CONNS_PER_CLUSTER
            ):
                raise RlRefused(
                    503,
                    {
                        "error": "too_many_connections",
                        "detail": f"at most {RL_MAX_CONNS_PER_CLUSTER} connections per "
                        f"cluster and {RL_MAX_CONNS_TOTAL} on this relay",
                    },
                    60,
                )
            was_online = bool(existing)
            previous_meta = next((s.meta for s in replaced if s.meta), None)

            conn = RlConn(c, agent, did, meta, client)
            conn.close_deadline = time.monotonic() + RL_HANDSHAKE_GRACE_S
            if replaced:
                bye = rw_text(
                    _rl_frame("closed", reason="replaced", code=RL_WS_REPLACED)
                )
                for old in replaced:
                    old.gone = True
                    self._unlist(old)
                    self._queue(old, bye)
                    self._close(old, RL_WS_REPLACED, "replaced")
            c.members.setdefault(agent, []).append(conn)
            c.count += 1
            c.idle_since = 0
            self._total += 1
            self._conns.add(conn)

            others = [
                (s.agent, s.did, s.meta)
                for handle, conns in c.members.items()
                if handle != agent
                for s in conns
            ]
            roster, partial = rp_build_roster(others)
            ready: Dict[str, Any] = {
                "you": agent,
                "you_did": did,
                "public": False,
                "owner": True,
                "sent": c.seq,
                "online": [h for h in c.members if h != agent],
                "features": RL_FEATURES,
                "roster": roster,
            }
            if partial:
                ready["roster_partial"] = True
            self._queue(conn, rw_text(_rl_frame("ready", **ready)))
            # An arrival is announced; a takeover is not, unless it changes
            # what the others know about the handle.
            if not was_online or (replaced and previous_meta != meta):
                extra = {"meta": meta} if meta else {}
                self._broadcast(
                    c,
                    agent,
                    _rl_frame(
                        "presence", agent=agent, did=did, status="online", **extra
                    ),
                )
            return conn

    def bind_registry(self, registry: Optional[set]) -> None:
        """The server's set of sockets it must not close when a request worker
        returns: every socket handed to the I/O thread is listed there."""
        if registry is not None and self._hijacked is None:
            self._hijacked = registry

    def attach(self, conn: RlConn, sock: socket.socket) -> None:
        """Hand an upgraded socket to the I/O thread. From here on no other
        thread touches it."""
        sock.setblocking(False)
        if self._hijacked is not None:
            self._hijacked.add(id(sock))
        with self._lock:
            if self._stop:
                self._leave(conn)
                conn.closed = True
                self._conns.discard(conn)
                try:
                    sock.close()
                except OSError:
                    pass
                if self._hijacked is not None:
                    self._hijacked.discard(id(sock))
                return
            conn.sock = sock
            if not conn.closing:
                conn.close_deadline = 0.0
            self._attach.append(conn)
            self._ensure_thread()
        self._wake()

    def abandon(self, conn: RlConn) -> None:
        """The handshake of an admitted join failed: it never was a socket."""
        with self._lock:
            self._leave(conn)
            conn.closed = True
            self._conns.discard(conn)
        self._wake()

    # ── membership and delivery (call with the lock held) ──────────────

    def _queue(self, conn: RlConn, data: bytes) -> bool:
        """Queue bytes for one socket. Never blocks, never writes. A socket
        whose queue is full is given up: a slow reader is its own problem."""
        if conn.closed or conn.closing:
            return False
        if conn.out_bytes + len(data) > RL_OUT_MAX_BYTES:
            self._leave(conn)
            conn.out.clear()
            conn.out_bytes = len(conn.cur) if conn.cur else 0
            conn.closing = True
            conn.close_deadline = time.monotonic()  # released on the next tick
            self._dirty.add(conn)
            return False
        conn.out.append(data)
        conn.out_bytes += len(data)
        self._dirty.add(conn)
        return True

    def _close(self, conn: RlConn, code: int, reason: str) -> None:
        """Queue the close frame; the socket is released once it is written, or
        after RL_CLOSE_GRACE_S."""
        if conn.closed or conn.closing:
            return
        self._queue(conn, rw_close(code, reason))
        conn.closing = True
        conn.close_deadline = time.monotonic() + RL_CLOSE_GRACE_S
        self._dirty.add(conn)

    def _unlist(self, conn: RlConn) -> bool:
        """Take a socket out of its cluster's tables. True if it was listed."""
        if conn.left:
            return False
        conn.left = True
        c = conn.cluster
        conns = c.members.get(conn.agent)
        if conns and conn in conns:
            conns.remove(conn)
            if not conns:
                del c.members[conn.agent]
        c.count -= 1
        self._total -= 1
        if not c.count and c.id in self._clusters:
            c.idle_since = _rl_now()
        return True

    def _leave(self, conn: RlConn) -> None:
        """The socket stops being a member; the others learn it if its handle
        has no other socket. A replaced socket leaves silently: its successor
        speaks for the handle."""
        if not self._unlist(conn) or conn.gone:
            return
        c = conn.cluster
        if conn.agent not in c.members and c.id in self._clusters:
            extra = {"meta": conn.meta} if conn.meta else {}
            self._broadcast(
                c,
                conn.agent,
                _rl_frame(
                    "presence",
                    agent=conn.agent,
                    did=conn.did,
                    status="offline",
                    **extra,
                ),
            )

    def _deliver(self, c: RlCluster, handle: str, data: bytes) -> int:
        return sum(1 for s in list(c.members.get(handle, ())) if self._queue(s, data))

    def _broadcast(self, c: RlCluster, except_handle: str, text: str) -> int:
        data = rw_text(text)
        n = 0
        for handle, conns in list(c.members.items()):
            if handle == except_handle:
                continue
            for s in list(conns):
                if self._queue(s, data):
                    n += 1
        return n

    def _handle_limited(self, c: RlCluster, handle: str) -> bool:
        mono = time.monotonic()
        table = c.handle_rate
        if len(table) >= RL_HANDLE_TABLE:
            for k in [
                k for k, t in table.items() if mono - t[-1] >= RL_HANDLE_WINDOW_S
            ]:
                del table[k]
            if len(table) >= RL_HANDLE_TABLE and handle not in table:
                return True
        times = table.setdefault(handle, collections.deque())
        while times and mono - times[0] >= RL_HANDLE_WINDOW_S:
            times.popleft()
        if len(times) > RL_HANDLE_CAP:
            return True  # already over: do not let the table grow with the flood
        times.append(mono)
        return len(times) > RL_HANDLE_CAP

    def _on_text(self, conn: RlConn, message: str) -> None:
        """One client message. Mirrors the cloud relay step by step."""
        if conn.left or conn.closing:
            return
        if message == "ping":  # keep-alive: answered, never routed or counted
            self._queue(conn, rw_text("pong"))
            return
        mono = time.monotonic()
        conn.tokens = min(
            RL_MSG_BURST, conn.tokens + (mono - conn.tokens_at) * RL_MSG_PER_S
        )
        conn.tokens_at = mono
        if conn.tokens < 1:
            self._queue(
                conn,
                rw_text(
                    _rl_frame(
                        "error", detail="rate_limited: too many messages a second"
                    )
                ),
            )
            return
        conn.tokens -= 1
        c = conn.cluster
        if self._handle_limited(c, conn.agent):
            self._queue(
                conn,
                rw_text(
                    _rl_frame(
                        "error",
                        detail="rate_limited",
                        retry_ms=int(RL_HANDLE_WINDOW_S * 1000),
                    )
                ),
            )
            return
        ok, to, payload, detail = rp_parse_client_frame(message)
        if not ok:
            self._queue(conn, rw_text(_rl_frame("error", detail=detail)))
            return
        seq = None
        if rp_extract_text(payload):
            c.seq += 1
            seq = c.seq
        text = rp_json_dumps(
            rp_envelope(conn.agent, to, payload, _rl_now(), conn.did, seq)
        )
        if to:
            data = rw_text(text)
            delivered = 0
            for target in dict.fromkeys([to] if isinstance(to, str) else to):
                delivered += self._deliver(c, target, data)
        else:
            delivered = self._broadcast(c, conn.agent, text)
        ack_to = ",".join(to) if isinstance(to, list) else (to or "*")
        self._queue(conn, rw_text(_rl_frame("ack", to=ack_to, delivered=delivered)))

    # ── the I/O thread ─────────────────────────────────────────────────

    def _ensure_thread(self) -> None:
        if self._thread is not None or self._stop:
            return
        self._sel = selectors.DefaultSelector()
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._sel.register(self._wake_r, selectors.EVENT_READ, None)
        self._thread = threading.Thread(target=self._run, name="relay-io", daemon=True)
        self._thread.start()

    def _wake(self) -> None:
        w = self._wake_w
        if w is not None:
            try:
                w.send(b"\0")
            except OSError:
                pass  # the pipe is full: the thread is already due to wake

    def _run(self) -> None:
        sel = self._sel
        assert sel is not None
        while not self._stop:
            try:
                events = sel.select(0 if self._again else 1.0)
            except OSError:
                events = []
            with self._lock:
                try:
                    self._turn(events)
                    failed = False
                except Exception as e:  # noqa: BLE001 — one bad turn never ends the relay
                    _log(f"relay: I/O turn failed ({type(e).__name__}: {e})")
                    failed = True
            if failed:
                time.sleep(0.05)
        with self._lock:
            for conn in list(self._conns):
                if conn.sock is not None and not conn.closing:
                    try:
                        conn.sock.send(rw_close(RW_CLOSE_GOING_AWAY, "relay stopping"))
                    except OSError:
                        pass
                self._release(conn)
        try:
            sel.close()
        except OSError:
            pass
        for s in (self._wake_r, self._wake_w):
            try:
                if s is not None:
                    s.close()
            except OSError:
                pass

    def _turn(self, events: list) -> None:
        sel = self._sel
        assert sel is not None
        again, self._again = self._again, set()
        for key, mask in events:
            conn = key.data
            if conn is None:
                try:
                    while self._wake_r is not None and self._wake_r.recv(4096):
                        pass
                except OSError:
                    pass
                continue
            again.discard(conn)
            if mask & selectors.EVENT_READ:
                self._read(conn)
            if mask & selectors.EVENT_WRITE:
                self._dirty.add(conn)
        for conn in again:
            self._read(conn)
        attach, self._attach = self._attach, []
        for conn in attach:
            if conn.closed or conn.sock is None:
                self._release(conn)
                continue
            try:
                sel.register(conn.sock, selectors.EVENT_READ, conn)
                conn.registered = True
            except (OSError, ValueError, KeyError):
                self._leave(conn)
                self._release(conn)
                continue
            self._dirty.add(conn)
        # Writing can queue nothing new, so one pass settles this turn's output.
        dirty, self._dirty = self._dirty, set()
        for conn in dirty:
            self._flush(conn)
        self._dirty.clear()
        mono = time.monotonic()
        if mono - self._last_tick >= 1.0:
            self._last_tick = mono
            self._tick(mono)

    def _read(self, conn: RlConn) -> None:
        sock = conn.sock
        if conn.closed or sock is None:
            return
        for _ in range(4):
            try:
                data = sock.recv(65536)
            except (BlockingIOError, InterruptedError, ssl.SSLWantReadError):
                return
            except ssl.SSLWantWriteError:
                conn.want_write = True
                self._dirty.add(conn)
                return
            except OSError:
                self._leave(conn)
                self._release(conn)
                return
            if not data:
                self._leave(conn)
                self._release(conn)
                return
            conn.last_rx = time.monotonic()
            for kind, value in conn.dec.feed(data):
                if kind == RW_EV_TEXT:
                    self._on_text(conn, value)  # type: ignore[arg-type]
                elif kind == RW_EV_OVERSIZE:
                    if not conn.left and not conn.closing:
                        self._queue(
                            conn,
                            rw_text(_rl_frame("error", detail="message exceeds 64KB")),
                        )
                elif kind == RW_EV_PING:
                    self._queue(conn, rw_pong(value))  # type: ignore[arg-type]
                elif kind == RW_EV_CLOSE:
                    if conn.closing:  # the answer to the relay's own close
                        self._release(conn)
                        return
                    self._leave(conn)
                    self._close(conn, RW_CLOSE_NORMAL, "")
                    conn.drop_when_flushed = True
                elif kind == RW_EV_ERROR:
                    code, reason = value  # type: ignore[misc]
                    self._leave(conn)
                    self._close(conn, code, reason)
                    conn.drop_when_flushed = True
            if conn.closed or conn.dec.done:
                return
        self._again.add(conn)  # more may be waiting: give the others their turn

    def _flush(self, conn: RlConn) -> None:
        sock = conn.sock
        if conn.closed:
            return
        if sock is None:
            # Admitted, handshake not finished: its frames wait in the queue.
            return
        conn.want_write = False
        while True:
            if conn.cur is None:
                if not conn.out:
                    break
                conn.cur = conn.out.popleft()
            try:
                sent = sock.send(conn.cur)
            except (BlockingIOError, InterruptedError, ssl.SSLWantWriteError):
                conn.want_write = True
                break
            except ssl.SSLWantReadError:
                break  # resumes when the socket is readable again
            except OSError:
                self._leave(conn)
                self._release(conn)
                return
            if sent < len(conn.cur):
                conn.out_bytes -= sent
                conn.cur = conn.cur[sent:]
            else:
                conn.out_bytes -= len(conn.cur)
                conn.cur = None
        if conn.drop_when_flushed and conn.cur is None and not conn.out:
            self._release(conn)
            return
        # A socket the relay is closing stays until the peer answers the close
        # frame or RL_CLOSE_GRACE_S passes: releasing it with input unread
        # could reset the connection before the peer has read its last frames.
        self._interest(conn)

    def _interest(self, conn: RlConn) -> None:
        if not conn.registered or conn.sock is None or self._sel is None:
            return
        mask = selectors.EVENT_READ
        if conn.want_write or conn.cur is not None or conn.out:
            mask |= selectors.EVENT_WRITE
        try:
            if self._sel.get_key(conn.sock).events != mask:
                self._sel.modify(conn.sock, mask, conn)
        except (KeyError, ValueError, OSError):
            pass

    def _release(self, conn: RlConn) -> None:
        """Give the socket back to the system. Membership is settled before."""
        if conn.closed and conn.sock is None:
            self._conns.discard(conn)
            return
        conn.closed = True
        conn.out.clear()
        conn.cur = None
        conn.out_bytes = 0
        self._conns.discard(conn)
        self._again.discard(conn)
        sock, conn.sock = conn.sock, None
        if sock is None:
            return
        if conn.registered and self._sel is not None:
            try:
                self._sel.unregister(sock)
            except (KeyError, ValueError, OSError):
                pass
            conn.registered = False
        try:
            sock.close()
        except OSError:
            pass
        if self._hijacked is not None:
            self._hijacked.discard(id(sock))

    def _tick(self, mono: float) -> None:
        ping = rw_ping()
        for conn in list(self._conns):
            if conn.closed:
                self._release(conn)
            elif conn.close_deadline and mono >= conn.close_deadline:
                # a close that was not taken in time, an overflowing queue, or
                # an admitted join whose handshake never finished
                self._leave(conn)
                self._release(conn)
            elif conn.sock is None or conn.closing:
                continue
            elif mono - conn.last_rx >= RL_DEAD_AFTER_S:
                self._leave(conn)
                self._release(conn)
            elif (
                mono - conn.last_rx >= RL_PING_AFTER_S
                and mono - conn.last_ping >= RL_PING_AFTER_S
            ):
                conn.last_ping = mono
                self._queue(conn, ping)
        dirty, self._dirty = self._dirty, set()
        for conn in dirty:
            self._flush(conn)
        if mono - self._last_sweep >= 3600.0:
            self._last_sweep = mono
            before = len(self._clusters)
            self._sweep_idle(_rl_now())
            if len(self._clusters) != before:
                _log(f"relay: dropped {before - len(self._clusters)} idle cluster(s)")

    def shutdown(self) -> None:
        with self._lock:
            self._stop = True
            thread = self._thread
            # Remember which clusters were left without members.
            if self._loaded and any(not c.idle_since for c in self._clusters.values()):
                now = _rl_now()
                for c in self._clusters.values():
                    c.idle_since = c.idle_since or now
                self._save()
        self._wake()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def describe(self) -> Dict[str, Any]:
        return {
            "relay": "local",
            "protocol": "collab.v1",
            "features": RL_FEATURES,
            "stores_messages": False,
            "limits": {
                "clusters": RL_MAX_CLUSTERS,
                "connections_per_cluster": RL_MAX_CONNS_PER_CLUSTER,
                "connections": RL_MAX_CONNS_TOTAL,
                "joins_per_second": RL_JOINS_PER_S,
                "messages_per_second": int(RL_MSG_PER_S),
                "message_burst": int(RL_MSG_BURST),
                "handle_messages_per_10s": RL_HANDLE_CAP,
                "frame_bytes": RW_MAX_MESSAGE,
                "meta_bytes": RP_META_MAX_BYTES,
            },
        }


# ── the HTTP surface ────────────────────────────────────────────────────

_rl_singleton_lock = threading.Lock()


def rl_relay_of(daemon: Any) -> LocalRelay:
    """The daemon's relay, made on first use: a daemon nobody asks for a
    cluster holds no thread, no file and no directory for it."""
    relay = getattr(daemon, "_local_relay", None)
    if relay is None:
        with _rl_singleton_lock:
            relay = getattr(daemon, "_local_relay", None)
            if relay is None:
                root = Path(getattr(daemon, "global_ledger").root)
                registry = getattr(
                    getattr(daemon, "server", None), "_ws_hijacked", None
                )
                relay = LocalRelay(root / "relay", registry)
                daemon._local_relay = relay
    return relay


def rl_shutdown(daemon: Any) -> None:
    relay = getattr(daemon, "_local_relay", None)
    if relay is not None:
        relay.shutdown()


def _rl_respond(
    handler: Any, status: int, body: Dict[str, Any], retry_after: int = 0
) -> None:
    """A JSON answer with NO CORS header: nothing here is for a web page."""
    data = json.dumps(body).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    if retry_after:
        handler.send_header("Retry-After", str(retry_after))
    if status == 426:
        handler.send_header("Sec-WebSocket-Version", "13")
    handler.end_headers()
    handler.wfile.write(data)


def _rl_host_of(handler: Any) -> str:
    raw = (handler.headers.get("Host") or "").strip().lower()
    if raw.startswith("["):
        return raw[1:].split("]", 1)[0]
    return raw.rsplit(":", 1)[0] if ":" in raw else raw


def rl_gate(handler: Any) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Why this request may not use the relay, or None. Loopback peers only,
    the daemon's own host names only, and never a web page."""
    try:
        peer = ipaddress.ip_address(str(handler.client_address[0]).split("%", 1)[0])
        mapped = getattr(peer, "ipv4_mapped", None)
        loopback = (mapped or peer).is_loopback
    except (ValueError, IndexError, TypeError):
        loopback = False
    if not loopback:
        return 403, {"error": "loopback_only"}
    if handler.headers.get("Origin") is not None:
        return 403, {
            "error": "origin_not_allowed",
            "detail": "the local relay does not serve web pages",
        }
    host = _rl_host_of(handler)
    if host not in _RL_HOSTS and not host.endswith(_RL_HOST_SUFFIX):
        return 403, {"error": "host_not_allowed"}
    return None


def _rl_query(handler: Any) -> Tuple[str, Dict[str, str]]:
    """Path and query, the FIRST value of a repeated parameter winning."""
    parts = urllib.parse.urlsplit(handler.path)
    query: Dict[str, str] = {}
    for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        query.setdefault(k, v)
    return parts.path, query


def _rl_token(handler: Any, query: Dict[str, str]) -> str:
    if query.get("token"):
        return query["token"]
    x = handler.headers.get("X-Cluster-Token")
    if x:
        return x
    auth = handler.headers.get("Authorization") or ""
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return ""


def _rl_ws_base(handler: Any, daemon: Any) -> str:
    scheme = "wss" if getattr(daemon, "tls_enabled", False) else "ws"
    host = (handler.headers.get("Host") or "").strip()
    if not host:
        name = "daemon.meshkore.com" if scheme == "wss" else "127.0.0.1"
        host = f"{name}:{getattr(daemon, 'port', '')}"
    return f"{scheme}://{host}"


def rl_http(handler: Any, daemon: Any, method: str) -> None:
    """Everything under /v1/clusters. Authenticates itself (cluster tokens);
    the daemon's portal token plays no part here."""
    refused = rl_gate(handler)
    if refused:
        return _rl_respond(handler, *refused)
    path, query = _rl_query(handler)
    parts = [s for s in path.split("/") if s][2:]  # after v1/clusters
    relay = rl_relay_of(daemon)
    try:
        if not parts:
            if method == "POST":
                return _rl_create(handler, daemon, relay)
            if method == "GET":
                return _rl_respond(handler, 200, relay.describe())
            return _rl_respond(handler, 405, {"error": "method_not_allowed"})
        cid = urllib.parse.unquote(parts[0])
        if len(parts) == 1:
            if method == "DELETE":
                presented = _rl_token(handler, query)
                if not presented:
                    return _rl_respond(
                        handler,
                        401,
                        {
                            "error": "admin_token required (x-cluster-token / "
                            "Authorization: Bearer / ?token=)"
                        },
                    )
                relay.delete(cid, presented)
                return _rl_respond(handler, 200, {"ok": True})
            # A private cluster is never disclosed: no card, whatever the id.
            return _rl_respond(handler, 404, {"error": "not_found"})
        if len(parts) == 2 and parts[1] == "ws" and method == "GET":
            return _rl_socket(handler, relay, cid, query)
        return _rl_respond(handler, 404, {"error": "not_found"})
    except RlRefused as e:
        return _rl_respond(handler, e.status, e.body, e.retry_after)


def _rl_create(handler: Any, daemon: Any, relay: LocalRelay) -> None:
    name = "private cluster"
    try:
        body = json.loads((getattr(handler, "_raw_body", b"") or b"{}").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        body = {}  # an empty or non-JSON body is fine
    if isinstance(body, dict):
        if body.get("visibility") == "public":
            raise RlRefused(
                400,
                {
                    "error": "public_clusters_not_supported",
                    "detail": "a local relay holds private clusters only",
                },
            )
        if isinstance(body.get("name"), str) and body["name"].strip():
            name = body["name"].strip()[:80]
    made = relay.create(name)
    ws = f"{_rl_ws_base(handler, daemon)}/v1/clusters/{made['cluster_id']}/ws"
    _rl_respond(
        handler,
        201,
        {
            **made,
            "visibility": "private",
            "relay": "local",
            "hint": "share cluster_id + token only with agents on this machine; only "
            "holders can join. SAVE admin_token separately — it is creator-only, the "
            "ONLY credential that can delete this cluster (DELETE /v1/clusters/:id).",
            "ws": f"{ws}?token={made['token']}&agent=<your-handle>",
            "protocol": "https://meshkore.com/cluster/protocol",
        },
    )


def _rl_socket(
    handler: Any, relay: LocalRelay, cid: str, query: Dict[str, str]
) -> None:
    relay.check_token(cid, _rl_token(handler, query))
    if (handler.headers.get("Upgrade") or "").lower() != "websocket":
        raise RlRefused(426, {"error": "expected a WebSocket upgrade on this endpoint"})
    relay.count_join(cid)
    if query.get("spectate") in ("1", "true"):
        raise RlRefused(
            400,
            {
                "error": "spectators_not_supported",
                "detail": "a local relay has members only",
            },
        )
    key = handler.headers.get("Sec-WebSocket-Key") or ""
    if not key:
        raise RlRefused(400, {"error": "Sec-WebSocket-Key required"})
    if (handler.headers.get("Sec-WebSocket-Version") or "").strip() != "13":
        raise RlRefused(426, {"error": "Sec-WebSocket-Version must be 13"})
    agent = (query.get("agent") or "")[:120]
    if not agent:
        raise RlRefused(400, {"error": "agent handle required (?agent=)"})
    did_raw = (query.get("did") or "")[:200]
    did = did_raw if did_raw.startswith("did:key:") else None
    client = "".join(
        ch
        for ch in (query.get("client") or "").lower()
        if ch.isascii() and (ch.isalnum() or ch == "-")
    )[:40]
    meta, meta_error = rp_parse_meta(query.get("meta"))
    if meta_error:
        raise RlRefused(400, {"error": "invalid_meta", "detail": meta_error})
    nonce = None
    if meta:
        _ts, nonce = relay.verify_proof(cid, agent, did, query.get("proof"))
    relay.bind_registry(getattr(getattr(handler, "server", None), "_ws_hijacked", None))
    conn = relay.admit(cid, agent, did, meta, client, nonce)
    sock = handler.connection
    try:
        handler.send_response(101)
        handler.send_header("Upgrade", "websocket")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Sec-WebSocket-Accept", rw_accept_key(key))
        handler.end_headers()
        handler.wfile.flush()
    except OSError:
        relay.abandon(conn)
        handler.close_connection = True
        return
    # The request worker is done with this socket: the I/O thread owns it now.
    handler.close_connection = True
    relay.attach(conn, sock)
