"""The daemon as a local cluster relay, end to end: a real daemon on a
temporary port and home, two (and three) Python WebSocket clients over its
own TLS listener.

Guards: the relay speaks the collaboration companion's wire (discovery with
`meta` and a proof of key, a sealed direct delivered verbatim to one peer,
broadcast, takeover, every refusal); it is unreachable from a web page; it
writes token hashes only, under the daemon's own data directory."""

from __future__ import annotations

import json
import stat
import time

import pytest

from conftest import Daemon
from relay_support import Identity, frame_bytes, meta_of, upgrade, ws_path

pytestmark = pytest.mark.slow

ID_A, ID_B = Identity(0xA1), Identity(0xB2)
META_A, META_B = meta_of("claude-code", "A"), meta_of("codex", "B")


def sealed(kind: str) -> dict:
    return {
        "mk": "collab.v1",
        "k": kind,
        "s": ID_A.did,
        "n": "bm9uY2Utbm9uY2U",
        "c": "Y2lwaGVydGV4dC1hbmQtdGFn",
    }


def create(daemon: Daemon, name: str = "dev") -> dict:
    r = daemon.post("/v1/clusters", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def connect(
    daemon: Daemon, c: dict, agent: str, ident: Identity | None = None, meta: str = ""
):
    path = ws_path(
        c["cluster_id"], c["token"], agent,
        did=ident.did if ident else "", meta=meta,
        proof=ident.proof(c["cluster_id"], agent) if ident and meta else "",
    )  # fmt: skip
    up = upgrade(daemon.base, path)
    assert up.status == 101, (up.status, up.body)
    assert up.headers["sec-websocket-accept"] == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    assert up.ws.wait_frame("ready"), "no ready frame"
    return up.ws


def test_create_shape_records_and_who_may_reach_it(daemon: Daemon) -> None:
    assert "cluster.relay.local.v1" in daemon.get("/health").json()["features"]
    info = daemon.get("/v1/clusters").json()
    assert info["relay"] == "local" and info["features"] == ["meta", "proof"]
    assert info["stores_messages"] is False and info["limits"]["frame_bytes"] == 65536

    c = create(daemon, "  integration  ")
    assert set(c) == {
        "cluster_id", "token", "admin_token", "name", "visibility", "relay", "hint", "ws", "protocol",
    }  # fmt: skip
    assert c["cluster_id"].startswith("c_") and c["token"].startswith("ck_")
    assert c["admin_token"].startswith("ak_") and c["token"] != c["admin_token"]
    assert (c["name"], c["visibility"], c["relay"]) == (
        "integration",
        "private",
        "local",
    )
    assert c["ws"] == (
        f"wss://127.0.0.1:{daemon.port}/v1/clusters/{c['cluster_id']}/ws"
        f"?token={c['token']}&agent=<your-handle>"
    )
    # an empty body is fine; a public cluster is not something a local relay holds
    assert daemon.post("/v1/clusters").status_code == 201
    r = daemon.post("/v1/clusters", json={"visibility": "public"})
    assert (r.status_code, r.json()["error"]) == (400, "public_clusters_not_supported")

    # records: the daemon's own data directory, 0600, hashes only
    path = daemon.work / "global-ledger" / "relay" / "clusters.json"
    text = path.read_text()
    assert (
        c["cluster_id"] in text
        and c["token"][3:] not in text
        and c["admin_token"][3:] not in text
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(daemon.root.rglob("clusters.json")), "nothing in the project"

    # no response carries a CORS header, and the portal token plays no part
    r = daemon.get("/v1/clusters", headers=daemon.auth)
    assert r.status_code == 200 and not [
        h for h in r.headers if h.lower().startswith("access-control")
    ]

    # a web page cannot reach it — whatever its origin, the cockpit's included
    ws = ws_path(c["cluster_id"], c["token"], "page")
    for origin in (
        "https://evil.example",
        "https://architect.meshkore.com",
        "http://localhost:3000",
        "null",
    ):
        for r in (
            daemon.post("/v1/clusters", json={}, headers={"Origin": origin}),
            daemon.get("/v1/clusters", headers={"Origin": origin}),
            daemon.client.delete(daemon.base + f"/v1/clusters/{c['cluster_id']}?token={c['admin_token']}", headers={"Origin": origin}),
            daemon.client.options(daemon.base + "/v1/clusters", headers={"Origin": origin, "Access-Control-Request-Method": "POST"}),
        ):  # fmt: skip
            assert r.status_code == 403, (origin, r.request.method)
            assert not [h for h in r.headers if h.lower().startswith("access-control")]
        up = upgrade(daemon.base, ws, {"Origin": origin})
        assert (up.status, up.json.get("error")) == (403, "origin_not_allowed"), origin
    # … nor a page that points its own name at loopback
    up = upgrade(daemon.base, ws, {"Host": "evil.example:5573"})
    assert (up.status, up.json.get("error")) == (403, "host_not_allowed")
    r = daemon.post("/v1/clusters", json={}, headers={"Host": "rebind.example"})
    assert r.status_code == 403
    up = upgrade(daemon.base, ws, {"Host": f"daemon.meshkore.com:{daemon.port}"})
    assert up.status == 101
    up.ws.close()

    # the handshake's refusals, in the cloud relay's words
    cid, tok = c["cluster_id"], c["token"]
    cases = [
        (ws_path("c_doesnotexist0000000", tok, "a"), {}, 404, "cluster_not_found"),
        (ws_path(cid, "ck_wrong", "a"), {}, 401, "invalid_cluster_token"),
        (ws_path(cid, c["admin_token"], "a"), {}, 401, "invalid_cluster_token"),
        (f"/v1/clusters/{cid}/ws?agent=a", {}, 401, "invalid_cluster_token"),
        (
            ws_path(cid, tok, "a"),
            {"Upgrade": None},
            426,
            "expected a WebSocket upgrade on this endpoint",
        ),
        (
            ws_path(cid, tok, "a"),
            {"Sec-WebSocket-Version": "8"},
            426,
            "Sec-WebSocket-Version must be 13",
        ),
        (
            ws_path(cid, tok, "a"),
            {"Sec-WebSocket-Key": None},
            400,
            "Sec-WebSocket-Key required",
        ),
        (
            f"/v1/clusters/{cid}/ws?token={tok}",
            {},
            400,
            "agent handle required (?agent=)",
        ),
        (
            f"/v1/clusters/{cid}/ws?token={tok}&spectate=1",
            {},
            400,
            "spectators_not_supported",
        ),
    ]
    for path_q, headers, status, error in cases:
        up = upgrade(daemon.base, path_q, headers)
        assert (up.status, up.json.get("error")) == (status, error), path_q
    # the join token also travels in a header
    up = upgrade(
        daemon.base, f"/v1/clusters/{cid}/ws?agent=hdr", {"X-Cluster-Token": tok}
    )
    assert up.status == 101
    up.ws.close()

    # nothing else lives under /v1/clusters: no card, no HTTP send, no history
    for method, path_q in [
        ("GET", f"/v1/clusters/{cid}"), ("GET", f"/v1/clusters/{cid}/members?token={tok}"),
        ("GET", f"/v1/clusters/{cid}/history?token={tok}"), ("POST", f"/v1/clusters/{cid}/send?token={tok}&agent=x"),
        ("GET", f"/v1/clusters/{cid}/boards"), ("POST", f"/v1/clusters/{cid}"),
    ]:  # fmt: skip
        r = daemon.client.request(method, daemon.base + path_q)
        assert (r.status_code, r.json()) == (404, {"error": "not_found"}), path_q


def test_two_agents_meet_and_exchange_sealed_frames(daemon: Daemon) -> None:
    c = create(daemon)
    a = connect(daemon, c, "claude-backend", ID_A, META_A)
    ra = a.of("ready")[0]
    assert list(ra) == [
        "kind",
        "ts",
        "you",
        "you_did",
        "public",
        "owner",
        "sent",
        "online",
        "features",
        "roster",
    ]
    assert (ra["you"], ra["you_did"], ra["public"], ra["owner"], ra["sent"]) == (
        "claude-backend",
        ID_A.did,
        False,
        True,
        0,
    )
    assert (
        ra["online"] == []
        and ra["roster"] == []
        and ra["features"] == ["meta", "proof"]
    )
    assert abs(ra["ts"] - time.time()) < 5

    # discovery
    b = connect(daemon, c, "codex-frontend", ID_B, META_B)
    rb = b.of("ready")[0]
    assert rb["online"] == ["claude-backend"]
    assert rb["roster"] == [
        {"agent": "claude-backend", "did": ID_A.did, "meta": META_A}
    ]
    pres = a.wait_frame("presence", agent="codex-frontend")
    assert pres == {
        "kind": "presence",
        "ts": pres["ts"],
        "agent": "codex-frontend",
        "did": ID_B.did,
        "status": "online",
        "meta": META_B,
    }

    # a member without meta: the old session, next to the capable ones
    legacy = connect(daemon, c, "legacy")
    rl = legacy.of("ready")[0]
    assert (
        sorted(rl["online"]) == ["claude-backend", "codex-frontend"]
        and rl["you_did"] is None
    )
    assert len(rl["roster"]) == 2 and all(
        isinstance(e["meta"], str) for e in rl["roster"]
    )
    lp = a.wait_frame("presence", agent="legacy")
    assert list(lp) == ["kind", "ts", "agent", "did", "status"] and lp["did"] is None

    # sealed direct: verbatim, to one peer, counted nowhere
    ma, mb, ml = a.mark(), b.mark(), legacy.mark()
    a.send({"to": "codex-frontend", "payload": sealed("dm")})
    ack = a.wait(lambda cl: cl.since(ma, "ack"))[0]
    assert (ack["to"], ack["delivered"]) == ("codex-frontend", 1)
    dm = b.wait(lambda cl: cl.since(mb, "message"))[0]
    assert dm == {
        "kind": "message",
        "from": "claude-backend",
        "from_did": ID_A.did,
        "to": "codex-frontend",
        "ts": dm["ts"],
        "payload": sealed("dm"),
    }
    assert list(dm) == ["kind", "from", "from_did", "to", "ts", "payload"], (
        "no seq on a sealed frame"
    )

    # sealed broadcast: every other member, not the sender
    a.send({"payload": sealed("grp")})
    for peer, mark in ((b, mb), (legacy, ml)):
        got = peer.wait(
            lambda cl: [
                m for m in cl.since(mark, "message") if m["payload"].get("k") == "grp"
            ]
        )
        assert got and got[0]["to"] is None and got[0]["payload"] == sealed("grp")
    ack = a.wait(lambda cl: [f for f in cl.since(ma, "ack") if f["to"] == "*"])[0]
    assert ack["delivered"] == 2
    assert not a.since(ma, "message"), "a broadcast is not echoed to its sender"
    assert not [
        m for m in legacy.since(ml, "message") if m["payload"].get("k") == "dm"
    ], "the direct reached one peer only"

    # refusals: an error to the sender, no ack, nothing routed
    bad = [
        '{"to":"","payload":"x"}', '{"to":5,"payload":"x"}', '{"to":{"agent":"legacy"},"payload":"x"}',
        '{"to":null,"payload":"x"}', '{"to":[],"payload":"x"}', '{"kind":"replay","after":3430}',
        '{"type":"subscribe"}', '{"ctl":"state"}',
        json.dumps({"payload": sealed("dm")}),  # a sealed direct with no recipient
        json.dumps({"to": ["codex-frontend", "legacy"], "payload": sealed("dm")}),
        '{"to":"codex-frontend","payload":{"mk":"collab.v1"',  # a damaged envelope
    ]  # fmt: skip
    ma, mb, ml = a.mark(), b.mark(), legacy.mark()
    for f in bad:
        a.send_text(f)
    errs = a.wait(
        lambda cl: len(cl.since(ma, "error")) == len(bad) and cl.since(ma, "error")
    )
    assert errs and all(
        e["detail"].split(":")[0]
        in ("invalid_to", "empty_to", "control_frame", "invalid_json")
        for e in errs
    )
    a.send({"to": "nobody-here", "payload": "anyone?"})
    ack = a.wait(lambda cl: cl.since(ma, "ack"))[0]
    assert (ack["to"], ack["delivered"]) == ("nobody-here", 0), (
        "the only ack is the one for the valid frame"
    )
    assert len(a.since(ma, "ack")) == 1
    assert not b.since(mb, "message") and not legacy.since(ml, "message")

    # plain text still works next to it, and is the only thing counted
    legacy.send_text("plain hello")
    plain = b.wait(
        lambda cl: [m for m in cl.of("message") if m["payload"] == "plain hello"]
    )[0]
    assert (plain["from"], plain["to"], plain["seq"]) == ("legacy", None, 2)
    assert "from_did" not in plain
    b.send({"to": ["claude-backend", "legacy", "claude-backend"], "payload": {"n": 1}})
    ack = b.wait_frame("ack", to="claude-backend,legacy,claude-backend")
    assert ack["delivered"] == 2, "a handle named twice is delivered once"

    # keep-alive: the text ping the cloud relay answers, and RFC 6455 ping/pong
    a.send_text("ping")
    assert a.wait(lambda cl: "pong" in cl.texts)
    a.ping(b"abc")
    assert a.wait(lambda cl: cl.pongs == 1)
    assert not [m for m in b.of("message") if m["payload"] == "ping"], (
        "a keep-alive is never routed"
    )

    # fragmentation, with a control frame in between
    mb = b.mark()
    raw = json.dumps({"to": "codex-frontend", "payload": "in three parts"}).encode()
    a.send_raw(
        frame_bytes(raw[:5], 0x1, fin=False)
        + frame_bytes(b"k", 0x9)
        + frame_bytes(raw[5:20], 0x0, fin=False)
        + frame_bytes(raw[20:], 0x0)
    )
    assert b.wait(
        lambda cl: [
            m for m in cl.since(mb, "message") if m["payload"] == "in three parts"
        ]
    )
    assert a.wait(lambda cl: cl.pongs == 2)

    # the 64 KiB frame limit: refused with an error, and the socket lives on
    ma, mb = a.mark(), b.mark()
    a.send({"to": "codex-frontend", "payload": "x" * 70_000})
    err = a.wait(lambda cl: cl.since(ma, "error"))[0]
    assert err["detail"] == "message exceeds 64KB"
    fits = "y" * 65_000
    a.send({"to": "codex-frontend", "payload": fits})
    assert b.wait(
        lambda cl: [m for m in cl.since(mb, "message") if m["payload"] == fits]
    )
    assert not [m for m in b.since(mb, "message") if m["payload"] != fits]

    # leaving: one offline presence, with the meta
    b.close()
    off = a.wait_frame("presence", agent="codex-frontend", status="offline")
    assert off["meta"] == META_B and off["did"] == ID_B.did
    a.close(), legacy.close()

    # nothing was stored: the records still hold hashes and names, no traffic
    text = (daemon.work / "global-ledger" / "relay" / "clusters.json").read_text()
    assert "plain hello" not in text and "Y2lwaGVy" not in text
    assert [p.name for p in (daemon.work / "global-ledger" / "relay").iterdir()] == [
        "clusters.json"
    ]


def test_proof_of_key_and_takeover(daemon: Daemon) -> None:
    c, other = create(daemon, "proof"), create(daemon, "other")
    cid = c["cluster_id"]

    def attempt(agent="owner", ident=ID_A, meta=META_A, proof=None, did=True):
        path = ws_path(
            cid,
            c["token"],
            agent,
            did=ident.did if did else "",
            meta=meta,
            proof=proof or "",
        )
        up = upgrade(daemon.base, path)
        return up.status, up.json.get("error")

    now = int(time.time())
    assert attempt() == (401, "proof_required")
    assert attempt(proof=ID_A.proof(cid, "owner"), did=False) == (401, "proof_invalid")
    assert attempt(proof=ID_B.proof(cid, "owner")) == (401, "proof_invalid")
    assert attempt(proof=ID_A.proof(other["cluster_id"], "owner")) == (
        401,
        "proof_invalid",
    )
    assert attempt(proof=ID_A.proof(cid, "someone-else")) == (401, "proof_invalid")
    assert attempt(proof=ID_A.proof(cid, "owner", ts=now - 300)) == (
        401,
        "proof_expired",
    )
    assert attempt(proof=ID_A.proof(cid, "owner", ts=now + 300)) == (
        401,
        "proof_expired",
    )
    up = upgrade(
        daemon.base, ws_path(cid, c["token"], "big", meta=meta_of("x", "A" * 20))
    )
    assert (up.status, up.json.get("error")) == (
        400,
        "invalid_meta",
    ) and "512 bytes" in up.json["detail"]

    watcher = connect(daemon, c, "watcher")
    proof1 = ID_A.proof(cid, "owner")
    up = upgrade(
        daemon.base,
        ws_path(cid, c["token"], "owner", did=ID_A.did, meta=META_A, proof=proof1),
    )
    assert up.status == 101
    first = up.ws
    assert first.wait_frame("ready")["you_did"] == ID_A.did
    assert watcher.wait_frame("presence", agent="owner", status="online")

    assert attempt(proof=proof1) == (401, "proof_replayed")
    assert attempt(ident=ID_B, meta=META_B, proof=ID_B.proof(cid, "owner")) == (
        409,
        "identity_already_connected",
    )
    assert attempt(meta="") == (409, "identity_already_connected"), (
        "no meta, no proof: never into a proven handle"
    )
    assert first.close_code is None and not first.of("closed"), (
        "refused attempts did not disturb the occupant"
    )

    # takeover by the same identity: told in a frame, then closed 4001; silent for the peers
    mw = watcher.mark()
    second = connect(daemon, c, "owner", ID_A, META_A)
    assert first.wait_frame("closed", reason="replaced", code=4001)
    assert (
        first.wait(lambda cl: cl.close_code, 3) == 4001
        and first.close_reason == "replaced"
    )
    assert first.eof.wait(3)
    assert second.of("ready")[0]["online"] == ["watcher"]
    watcher.send({"to": "owner", "payload": "after takeover"})
    assert second.wait(
        lambda cl: [m for m in cl.of("message") if m["payload"] == "after takeover"]
    )
    assert watcher.wait_frame("ack", to="owner")["delivered"] == 1
    assert not first.of("message")
    assert not watcher.since(mw, "presence"), "the handle never left"

    # a takeover that changes what peers know is announced once
    third = connect(daemon, c, "owner", ID_A, META_B)
    changed = watcher.wait(lambda cl: cl.since(mw, "presence"))
    assert changed[0]["status"] == "online" and changed[0]["meta"] == META_B
    assert second.wait_frame("closed", reason="replaced")

    third.close()
    assert watcher.wait(
        lambda cl: [p for p in cl.since(mw, "presence") if p["status"] == "offline"]
    )
    time.sleep(0.3)
    assert (
        len([p for p in watcher.since(mw, "presence") if p["status"] == "offline"]) == 1
    )

    # a handle without meta may be shared by the same self-asserted did, not by another
    l1 = connect(daemon, c, "shared", ID_B)
    l2 = connect(daemon, c, "shared", ID_B)
    up = upgrade(daemon.base, ws_path(cid, c["token"], "shared", did=ID_A.did))
    assert (up.status, up.json.get("error")) == (
        409,
        "handle already connected under a different identity",
    )
    watcher.send({"to": "shared", "payload": "both"})
    assert watcher.wait_frame("ack", to="shared")["delivered"] == 2
    for cl in (l1, l2, watcher):
        cl.close()


def test_delete_needs_the_admin_token_and_ends_the_cluster(daemon: Daemon) -> None:
    c = create(daemon)
    cid = c["cluster_id"]
    a, b = connect(daemon, c, "a"), connect(daemon, c, "b")
    url = daemon.base + f"/v1/clusters/{cid}"
    assert daemon.client.delete(url).status_code == 401
    r = daemon.client.delete(url, headers=daemon.auth)
    assert (r.status_code, r.json()["error"]) == (401, "invalid_admin_token"), (
        "the portal token deletes nothing here"
    )
    r = daemon.client.delete(url, headers={"X-Cluster-Token": c["token"]})
    assert (r.status_code, r.json()["error"]) == (401, "invalid_admin_token"), (
        "a member cannot delete"
    )
    assert a.close_code is None
    r = daemon.client.delete(
        url, headers={"Authorization": f"Bearer {c['admin_token']}"}
    )
    assert (r.status_code, r.json()) == (200, {"ok": True})
    for m in (a, b):
        assert m.wait_frame("closed", reason="cluster deleted by its admin")
        assert m.wait(lambda cl: cl.close_code, 3) == 1000
        assert m.eof.wait(3)
    up = upgrade(daemon.base, ws_path(cid, c["token"], "a"))
    assert (up.status, up.json.get("error")) == (404, "cluster_not_found")
    assert daemon.client.delete(url + f"?token={c['admin_token']}").status_code == 404
    assert (
        cid
        not in (daemon.work / "global-ledger" / "relay" / "clusters.json").read_text()
    )
    # the daemon is none the worse for it
    assert daemon.get("/health").status_code == 200


def fill_to_the_caps(base: str, http) -> dict:
    """Fill a real daemon's relay to both connection caps (64 in a cluster,
    256 in all), exchange one sealed broadcast per cluster, then leave every
    way a member can: a closing handshake, a dropped connection, a deleted
    cluster. `http` is an httpx client. Returns what it measured."""

    def health_ms() -> float:
        t = time.monotonic()
        assert http.get(base + "/health").status_code == 200
        return (time.monotonic() - t) * 1000

    def join(c: dict, agent: str):
        for _ in range(20):
            up = upgrade(base, ws_path(c["cluster_id"], c["token"], agent))
            if up.status != 429:  # the per-cluster join rate: wait as told
                return up
            time.sleep(0.3)
        return up

    per, total = 64, 256
    clusters = []
    for i in range(total // per + 1):
        r = http.post(base + "/v1/clusters", json={"name": f"load-{i}"})
        assert r.status_code == 201, r.text
        clusters.append(r.json())
    spare = clusters.pop()
    members: list[list] = []
    t0 = time.monotonic()
    for c in clusters:
        row = []
        for k in range(per):
            up = join(c, f"m{k}")
            assert up.status == 101, (c["name"], k, up.status, up.body)
            row.append(up.ws)
        members.append(row)
    fill_s = time.monotonic() - t0
    for row in members:
        ready = row[-1].wait_frame("ready")
        assert ready and len(ready["online"]) == per - 1
    busy_health = health_ms()

    # one more in a full cluster, one more on a full relay
    for c in (clusters[0], spare):
        up = join(c, "one-too-many")
        assert (up.status, up.json.get("error")) == (503, "too_many_connections")

    # every member of a full cluster gets a broadcast; nobody else does
    for i, row in enumerate(members):
        marks = [m.mark() for m in row]
        row[0].send({"payload": {**sealed("bc"), "c": f"cluster-{i}"}})
        ack = row[0].wait(lambda cl, mk=marks[0]: cl.since(mk, "ack"))[0]
        assert ack["delivered"] == per - 1, ack
        for m, mk in zip(row[1:], marks[1:]):
            got = m.wait(lambda cl, mk=mk: cl.since(mk, "message"))[0]
            assert got["payload"]["c"] == f"cluster-{i}"
        assert not row[0].since(marks[0], "message")

    # leaving: half of the first cluster says goodbye, half just vanishes
    first = members[0]
    for m in first[: per // 2]:
        m.close()
        assert m.close_code == 1000, "the relay answers a close with a close"
    for m in first[per // 2 :]:
        m.kill()
    deadline = time.monotonic() + 10
    while True:  # the places come back, all of them
        up = join(clusters[0], "after")
        if up.status == 101:
            ready = up.ws.wait_frame("ready")
            if ready["online"] == []:
                break
            up.ws.close()
        assert time.monotonic() < deadline, (up.status, up.body)
        time.sleep(0.2)
    up.ws.close()

    # a deleted cluster tells its 64 members and closes them
    c = clusters[1]
    r = http.delete(
        base + f"/v1/clusters/{c['cluster_id']}",
        headers={"Authorization": f"Bearer {c['admin_token']}"},
    )
    assert r.status_code == 200
    for m in members[1]:
        assert m.wait_frame("closed")
        assert m.wait(lambda cl: cl.close_code, 5) == 1000
        assert m.eof.wait(5)
    # the freed places are usable at once
    up = join(spare, "now-there-is-room")
    assert up.status == 101, (up.status, up.body)
    up.ws.close()
    for row in members[2:]:
        for m in row:
            m.close()
    for c in [clusters[0], *clusters[2:], spare]:
        r = http.delete(
            base + f"/v1/clusters/{c['cluster_id']}?token={c['admin_token']}"
        )
        assert r.status_code == 200
    return {"fill_s": fill_s, "busy_health_ms": busy_health, "idle_ms": health_ms()}


def test_full_to_both_connection_caps_and_empty_again(daemon: Daemon) -> None:
    got = fill_to_the_caps(daemon.base, daemon.client)
    assert got["busy_health_ms"] < 2000, "256 open sockets do not slow the daemon"
    assert (daemon.work / "global-ledger" / "relay" / "clusters.json").read_text()
    records = json.loads(
        (daemon.work / "global-ledger" / "relay" / "clusters.json").read_text()
    )
    assert "load-" not in json.dumps(records), "every test cluster is gone"
