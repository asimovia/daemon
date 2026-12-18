"""The relay core (localrelay.LocalRelay) in-process, over socket pairs.

No HTTP and no daemon: a member is admitted and one end of a socket pair is
handed to the relay's I/O thread, so limits can be lowered and timers
shortened. Guards: every limit is enforced and bounded; a peer that stops
reading loses its own connection and nobody else's delivery; a dead socket is
given up; cluster records are hashed, 0600 and survive a restart."""

from __future__ import annotations

import json
import os
import socket
import stat
import time

import pytest

import localrelay as lr
from relay_support import WSTestClient


@pytest.fixture
def relay(tmp_path):
    r = lr.LocalRelay(tmp_path / "relay")
    yield r
    r.shutdown()


def join(relay, cid, agent, *, did=None, meta=None, nonce=None, start=True):
    conn = relay.admit(cid, agent, did, meta, "", nonce)
    ours, theirs = socket.socketpair()
    relay.attach(conn, theirs)
    client = WSTestClient(ours, start=start)
    client.conn = conn
    return client


def test_records_are_hashed_private_and_survive_a_restart(tmp_path, relay) -> None:
    made = relay.create("dev")
    path = tmp_path / "relay" / "clusters.json"
    text = path.read_text()
    assert made["token"] not in text and made["admin_token"] not in text
    assert made["token"][3:] not in text and made["admin_token"][3:] not in text
    rec = json.loads(text)["clusters"][made["cluster_id"]]
    assert set(rec) == {"name", "token_hash", "admin_hash", "created", "idle_since"}
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    again = lr.LocalRelay(tmp_path / "relay")
    again.check_token(made["cluster_id"], made["token"])
    with pytest.raises(lr.RlRefused) as e:
        again.check_token(made["cluster_id"], made["admin_token"])
    assert e.value.status == 401, "the admin token is not a join token"
    with pytest.raises(lr.RlRefused) as e:
        again.delete(made["cluster_id"], made["token"])
    assert e.value.body == {"error": "invalid_admin_token"}
    again.delete(made["cluster_id"], made["admin_token"])
    assert made["cluster_id"] not in json.loads(path.read_text())["clusters"]
    with pytest.raises(lr.RlRefused) as e:
        again.check_token(made["cluster_id"], made["token"])
    assert e.value.status == 404


def test_a_relay_nobody_uses_creates_nothing(tmp_path) -> None:
    r = lr.LocalRelay(tmp_path / "relay")
    with pytest.raises(lr.RlRefused):
        r.check_token("c_missing", "ck_x")
    assert not (tmp_path / "relay").exists() and r._thread is None
    r.shutdown()


def test_unreadable_records_do_not_stop_the_relay(tmp_path) -> None:
    (tmp_path / "relay").mkdir()
    (tmp_path / "relay" / "clusters.json").write_text("{broken")
    r = lr.LocalRelay(tmp_path / "relay")
    assert r.create("x")["cluster_id"].startswith("c_")
    r.shutdown()


def test_cluster_count_and_creation_rate_are_bounded(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_MAX_CLUSTERS", 3)
    made = [relay.create("x") for _ in range(3)]
    with pytest.raises(lr.RlRefused) as e:
        relay.create("x")
    assert (e.value.status, e.value.body["error"]) == (429, "too_many_clusters")
    relay.delete(made[0]["cluster_id"], made[0]["admin_token"])
    relay.create("x")
    monkeypatch.setattr(lr, "RL_MAX_CLUSTERS", 10_000)
    relay._create_tokens = 2.0
    relay.create("x"), relay.create("x")
    with pytest.raises(lr.RlRefused) as e:
        relay.create("x")
    assert (e.value.status, e.value.body["error"]) == (429, "rate_limited")


def test_idle_clusters_expire_and_used_ones_do_not(
    tmp_path, relay, monkeypatch
) -> None:
    old, live = relay.create("old"), relay.create("live")
    a = join(relay, live["cluster_id"], "a")
    assert a.wait_frame("ready")
    relay._clusters[old["cluster_id"]].idle_since -= lr.RL_CLUSTER_IDLE_TTL_S + 5
    relay._clusters[live["cluster_id"]].created -= lr.RL_CLUSTER_IDLE_TTL_S + 5
    with relay._lock:
        relay._sweep_idle(int(time.time()))
    assert old["cluster_id"] not in relay._clusters
    assert live["cluster_id"] in relay._clusters, (
        "a cluster with a member never expires"
    )
    a.close()
    assert a.wait(lambda _c: relay._clusters[live["cluster_id"]].idle_since > 0, 3)


def test_connection_caps_per_cluster_and_total(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_MAX_CONNS_PER_CLUSTER", 2)
    c1, c2 = relay.create("one"), relay.create("two")
    a, b = join(relay, c1["cluster_id"], "a"), join(relay, c1["cluster_id"], "b")
    with pytest.raises(lr.RlRefused) as e:
        relay.admit(c1["cluster_id"], "c", None, None, "", None)
    assert (e.value.status, e.value.body["error"]) == (503, "too_many_connections")
    assert e.value.retry_after == 60
    monkeypatch.setattr(lr, "RL_MAX_CONNS_TOTAL", 3)
    d = join(relay, c2["cluster_id"], "d")
    with pytest.raises(lr.RlRefused) as e:
        relay.admit(c2["cluster_id"], "e", None, None, "", None)
    assert e.value.status == 503
    # a place is given back when a member leaves
    b.close()
    assert a.wait_frame("presence", agent="b", status="offline")
    f = join(relay, c2["cluster_id"], "f")
    assert f.wait_frame("ready")
    assert relay._total == 3 and relay._clusters[c1["cluster_id"]].count == 1
    for c in (a, d, f):
        c.close()


def test_a_takeover_fits_in_a_full_cluster(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_MAX_CONNS_PER_CLUSTER", 1)
    c = relay.create("x")
    meta = "eyJ2IjoxfQ"
    old = join(relay, c["cluster_id"], "owner", did="did:key:zA", meta=meta, nonce="n1")
    assert old.wait_frame("ready")
    new = join(relay, c["cluster_id"], "owner", did="did:key:zA", meta=meta, nonce="n2")
    assert new.wait_frame("ready")
    assert old.wait_frame("closed", reason="replaced", code=4001)
    assert (
        old.wait(lambda cl: cl.close_code, 3) == 4001 and old.close_reason == "replaced"
    )
    assert old.eof.wait(3), "the replaced socket is released once it answers the close"
    assert relay._clusters[c["cluster_id"]].count == 1 and relay._total == 1
    with pytest.raises(lr.RlRefused) as e:
        relay.admit(c["cluster_id"], "owner", "did:key:zA", meta, "", "n2")
    assert e.value.body["error"] == "proof_replayed"
    new.close()


def test_join_rate_per_cluster(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_JOINS_PER_S", 5)
    c = relay.create("x")
    for _ in range(5):
        relay.count_join(c["cluster_id"])
    with pytest.raises(lr.RlRefused) as e:
        relay.count_join(c["cluster_id"])
    assert (e.value.status, e.value.body["error"]) == (429, "join_rate_limited")
    assert len(relay._clusters[c["cluster_id"]].joins) == 5, "the window does not grow"
    other = relay.create("y")
    relay.count_join(other["cluster_id"])  # another cluster is not affected


def test_proof_checks_are_bounded_in_number(relay, monkeypatch) -> None:
    c = relay.create("x")
    relay._proof_queue = lr.RL_PROOF_CONCURRENCY + lr.RL_PROOF_WAITING
    with pytest.raises(lr.RlRefused) as e:
        relay.verify_proof(c["cluster_id"], "a", "did:key:zA", "x")
    assert (e.value.status, e.value.body["error"]) == (429, "join_rate_limited")
    relay._proof_queue = 0
    with pytest.raises(lr.RlRefused) as e:
        relay.verify_proof(c["cluster_id"], "a", "did:key:zA", "x")
    assert e.value.status == 401 and relay._proof_queue == 0


def test_nonce_memory_full_refuses_joins_with_meta(relay, monkeypatch) -> None:
    relay._nonces = lr.RpNonceCache(max_entries=1)
    c = relay.create("x")
    a = join(
        relay, c["cluster_id"], "a", did="did:key:zA", meta="eyJ2IjoxfQ", nonce="n1"
    )
    with pytest.raises(lr.RlRefused) as e:
        relay.admit(c["cluster_id"], "b", "did:key:zB", "eyJ2IjoxfQ", "", "n2")
    assert (e.value.status, e.value.body["error"]) == (429, "join_rate_limited")
    assert relay._clusters[c["cluster_id"]].count == 1, "the refused join left no trace"
    a.close()


def test_messages_per_second_per_socket(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_HANDLE_CAP", 10_000)
    c = relay.create("x")
    a, b = join(relay, c["cluster_id"], "a"), join(relay, c["cluster_id"], "b")
    assert b.wait_frame("ready") and a.wait_frame("presence", agent="b")
    for i in range(60):
        a.send({"payload": {"mk": "t", "i": i}})
    assert a.wait(lambda cl: len(cl.of("ack")) + len(cl.of("error")) >= 60)
    acks, errors = a.of("ack"), a.of("error")
    assert 40 <= len(acks) <= 45, "the burst, plus what refilled meanwhile"
    assert all(
        e["detail"].startswith("rate_limited: too many messages") for e in errors
    )
    assert len(b.of("message")) == len(acks), "a refused frame is not routed"
    a.close(), b.close()


def test_messages_per_handle_window(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_HANDLE_CAP", 5)
    c = relay.create("x")
    a, b = join(relay, c["cluster_id"], "a"), join(relay, c["cluster_id"], "b")
    assert b.wait_frame("ready") and a.wait_frame("presence", agent="b")
    for i in range(9):
        a.send({"payload": i})
    assert a.wait(lambda cl: len(cl.of("ack")) + len(cl.of("error")) >= 9)
    assert len(a.of("ack")) == 5
    assert all(
        e == {**e, "detail": "rate_limited", "retry_ms": 10000} for e in a.of("error")
    )
    assert len(relay._clusters[c["cluster_id"]].handle_rate["a"]) <= 6, (
        "bounded under a flood"
    )
    b.send({"payload": "mine"})  # another handle has its own window
    assert b.wait_frame("ack")
    a.close(), b.close()


def test_a_peer_that_stops_reading_loses_only_itself(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_OUT_MAX_BYTES", 256 * 1024)
    monkeypatch.setattr(lr, "RL_MSG_PER_S", 10_000.0)
    monkeypatch.setattr(lr, "RL_MSG_BURST", 10_000.0)
    monkeypatch.setattr(lr, "RL_HANDLE_CAP", 10_000)
    c = relay.create("x")
    cid = c["cluster_id"]
    stuck = join(relay, cid, "stuck", start=False)  # never reads its socket
    stuck.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    fast, sender = join(relay, cid, "fast"), join(relay, cid, "sender")
    assert sender.wait_frame("ready") and fast.wait_frame("presence", agent="sender")
    blob = "x" * 60_000
    started = time.time()
    for i in range(40):  # ~2.4 MB at the stuck peer: far past its queue
        sender.send({"payload": {"mk": "t", "i": i, "b": blob}})
        # paced by the healthy peer alone: the stuck one never holds it back
        assert fast.wait(lambda cl: len(cl.of("message")) == i + 1, 5), i
    assert time.time() - started < 10
    assert [m["payload"]["i"] for m in fast.of("message")] == list(range(40)), (
        "in order"
    )
    off = fast.wait_frame("presence", agent="stuck", status="offline")
    assert off, "the stuck peer was given up, and the others were told"
    assert stuck.conn.closed or stuck.conn.closing
    assert stuck.conn.out_bytes <= 256 * 1024
    assert sender.wait(lambda cl: len(cl.of("ack")) == 40, 5)
    assert sender.of("ack")[-1]["delivered"] == 1, (
        "later frames count the live peer only"
    )
    assert "stuck" not in relay._clusters[cid].members
    fast.close(), sender.close()
    stuck.sock.close()


def test_a_silent_socket_is_pinged_then_given_up(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_PING_AFTER_S", 0.2)
    monkeypatch.setattr(lr, "RL_DEAD_AFTER_S", 1.5)
    c = relay.create("x")
    alive, dead = (
        join(relay, c["cluster_id"], "alive"),
        join(relay, c["cluster_id"], "dead"),
    )
    dead.answer_pings = False
    assert dead.wait_frame("ready")
    assert alive.wait_frame("presence", agent="dead", status="offline", timeout=6)
    assert dead.eof.wait(3) and dead.pings >= 1
    assert alive.pings >= 1 and not alive.eof.is_set(), "answering pings keeps a socket"
    assert "alive" in relay._clusters[c["cluster_id"]].members
    alive.close()


def test_an_abrupt_disconnect_is_a_leave(relay) -> None:
    c = relay.create("x")
    a, b = join(relay, c["cluster_id"], "a"), join(relay, c["cluster_id"], "b")
    assert b.wait_frame("ready")
    b.kill()
    assert a.wait_frame("presence", agent="b", status="offline")
    assert relay._total == 1
    a.close()
    assert a.wait(lambda _c: relay._total == 0 and not relay._conns, 3)


def test_an_admitted_join_whose_handshake_fails_is_undone(relay) -> None:
    c = relay.create("x")
    a = join(relay, c["cluster_id"], "a")
    assert a.wait_frame("ready")
    conn = relay.admit(c["cluster_id"], "ghost", None, None, "", None)
    assert a.wait_frame("presence", agent="ghost", status="online")
    relay.abandon(conn)
    assert a.wait_frame("presence", agent="ghost", status="offline")
    assert relay._total == 1 and conn not in relay._conns
    a.close()


def test_an_admitted_join_that_never_attaches_expires(relay, monkeypatch) -> None:
    monkeypatch.setattr(lr, "RL_HANDSHAKE_GRACE_S", 0.3)
    c = relay.create("x")
    a = join(relay, c["cluster_id"], "a")  # starts the I/O thread
    assert a.wait_frame("ready")
    relay.admit(c["cluster_id"], "never", None, None, "", None)
    assert a.wait_frame("presence", agent="never", status="offline", timeout=5)
    assert relay._total == 1
    a.close()


def test_delete_tells_every_member_and_frees_the_places(relay) -> None:
    c = relay.create("x")
    a, b = join(relay, c["cluster_id"], "a"), join(relay, c["cluster_id"], "b")
    assert b.wait_frame("ready") and a.wait_frame("presence", agent="b")
    relay.delete(c["cluster_id"], c["admin_token"])
    for m in (a, b):
        assert m.wait_frame("closed", reason="cluster deleted by its admin")
        assert (
            m.wait(lambda cl: cl.close_code, 3) == 1000
            and m.close_reason == "cluster deleted"
        )
        assert m.eof.wait(3)
    assert not a.of("presence")[1:], "nobody is told who left a deleted cluster"
    assert relay._total == 0


def test_shutdown_closes_sockets_and_stops_the_thread(tmp_path) -> None:
    r = lr.LocalRelay(tmp_path / "relay")
    c = r.create("x")
    a = join(r, c["cluster_id"], "a")
    assert a.wait_frame("ready")
    thread = r._thread
    r.shutdown()
    assert a.eof.wait(3) and a.close_code == 1001
    assert thread is not None and not thread.is_alive()
    late = r.admit(c["cluster_id"], "late", None, None, "", None)
    ours, theirs = socket.socketpair()
    r.attach(late, theirs)
    assert ours.recv(10) == b"", "a relay that stopped takes no socket"
    ours.close()
