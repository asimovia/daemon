"""The cluster relay's wire rules (relayproto.py), against the collaboration
companion's shared vectors and the reference relay's own cases.

Guards: proof of key on connect verifies exactly what the companion signs and
refuses every `must_fail` case; a malformed frame is refused and never turned
into a broadcast; a sealed direct needs exactly one recipient; `meta` is
bounded and must be a JSON object."""

from __future__ import annotations

import json

import pytest

import relayproto as rp
from relay_support import Identity, b64u, b64u_json, load_vectors

V = load_vectors()
P = V["proof"]


# ── proof of key on connect ─────────────────────────────────────────────


def test_vector_message_and_param_are_what_the_relay_builds() -> None:
    assert (
        rp.rp_join_proof_message(P["cluster_id"], P["agent"], P["ts"], P["n"])
        == P["message"]
    )
    assert b64u(P["json"].encode()) == P["param"]


def test_vector_proof_verifies_inside_the_window() -> None:
    for skew in (0, 120, -120):
        ok, error, _detail, ts, n = rp.rp_verify_join_proof(
            P["cluster_id"], P["agent"], P["did"], P["param"], P["ts"] + skew
        )
        assert ok, error
        assert (ts, n) == (P["ts"], P["n"])


def test_vector_must_fail_cases() -> None:
    seen = set()
    for case in P["must_fail"]:
        error = case["error"]
        seen.add(error)
        if error == "proof_replayed":
            cache = rp.RpNonceCache()
            key = f"{P['cluster_id']}|{P['n']}"
            assert not cache.has(key, P["ts"])
            assert cache.add(key, P["ts"])
            assert cache.has(key, P["ts"] + 239), "remembered for 240 s"
            assert not cache.has(key, P["ts"] + 240)
            continue
        proof = None if error == "proof_required" else P["param"]
        ok, got, _d, _ts, _n = rp.rp_verify_join_proof(
            case.get("cluster_id", P["cluster_id"]),
            case.get("agent", P["agent"]),
            case.get("did", P["did"]),
            proof,
            case.get("now", P["ts"]),
        )
        assert not ok and got == error, case["case"]
    assert seen == {
        "proof_invalid",
        "proof_expired",
        "proof_replayed",
        "proof_required",
    }


@pytest.mark.parametrize(
    "did",
    [None, "", "did:web:example.com", "did:key:zSignerTest", "did:key:z" + "1" * 80,
     "did:key:z6LSbysY2xFMRpGMhb7tFTLMpeuPRaqaWM1yECx2AtzE3KCc"],  # x25519, not ed25519
)  # fmt: skip
def test_only_an_ed25519_did_key_can_prove(did) -> None:
    ok, error, _d, _ts, _n = rp.rp_verify_join_proof(
        "c_x", "a", did, P["param"], P["ts"]
    )
    assert not ok and error == "proof_invalid"


def test_malformed_proofs_are_invalid_not_crashes() -> None:
    idn = Identity(7)
    good = json.loads(P["json"])
    bad = [
        "not base64url!",
        b64u(b"[1,2]"),
        b64u(b"{not json"),
        b64u(b"\xff\xfe"),
        b64u_json({**good, "ts": "1797500000"}),
        b64u_json({**good, "ts": -1}),
        b64u_json({**good, "ts": 1.5}),
        b64u_json({**good, "ts": True}),
        b64u_json({**good, "n": "short"}),
        b64u_json({**good, "n": 5}),
        b64u_json({**good, "sig": "AAAA"}),
        b64u_json({**good, "sig": None}),
        b64u_json({"ts": good["ts"], "n": good["n"]}),
        "A" * 400,
    ]
    for proof in bad:
        ok, error, _d, _ts, _n = rp.rp_verify_join_proof(
            P["cluster_id"], P["agent"], idn.did, proof, P["ts"]
        )
        assert not ok and error == "proof_invalid", proof[:40]


def test_a_freshly_signed_proof_verifies_and_is_bound() -> None:
    a, b = Identity(0xA1), Identity(0xB2)
    proof = a.proof("c_one", "owner", ts=1000)
    assert rp.rp_verify_join_proof("c_one", "owner", a.did, proof, 1000)[0]
    assert (
        rp.rp_verify_join_proof("c_one", "owner", b.did, proof, 1000)[1]
        == "proof_invalid"
    )
    assert (
        rp.rp_verify_join_proof("c_two", "owner", a.did, proof, 1000)[1]
        == "proof_invalid"
    )
    assert (
        rp.rp_verify_join_proof("c_one", "other", a.did, proof, 1000)[1]
        == "proof_invalid"
    )
    assert (
        rp.rp_verify_join_proof("c_one", "owner", a.did, proof, 1121)[1]
        == "proof_expired"
    )


def test_expiry_and_shape_are_checked_before_the_signature() -> None:
    calls = []

    def verify(*a):
        calls.append(a)
        return True

    a = Identity(3)
    stale = a.proof("c", "x", ts=10)
    assert (
        rp.rp_verify_join_proof("c", "x", a.did, stale, 1000, verify)[1]
        == "proof_expired"
    )
    assert (
        rp.rp_verify_join_proof("c", "x", a.did, None, 1000, verify)[1]
        == "proof_required"
    )
    assert calls == [], "the expensive check never ran"
    assert rp.rp_verify_join_proof(
        "c", "x", a.did, a.proof("c", "x", ts=1000), 1000, verify
    )[0]
    assert len(calls) == 1


def test_a_verifier_that_raises_has_not_verified() -> None:
    a = Identity(4)

    def boom(*_a):
        raise TypeError("broken")

    r = rp.rp_verify_join_proof("c", "x", a.did, a.proof("c", "x", ts=5), 5, boom)
    assert r[:2] == (False, "proof_invalid")


def test_nonce_cache_is_bounded_and_refuses_when_full() -> None:
    cache = rp.RpNonceCache(max_entries=3, ttl=10)
    assert all(cache.add(f"k{i}", 100) for i in range(3))
    assert not cache.add("k3", 105), "full of live entries"
    assert cache.add("k3", 110), "expired entries make room"
    assert len(cache) == 1
    cache.add("c1|a", 110)
    cache.drop_prefix("c1|")
    assert not cache.has("c1|a", 111)


def test_did_key_decoding_matches_the_vectors() -> None:
    for ident in (
        V["identities"].values()
        if isinstance(V["identities"], dict)
        else V["identities"]
    ):
        did = ident.get("did") if isinstance(ident, dict) else None
        if did:
            key = rp.rp_ed25519_key_of_did(did)
            assert key is not None and len(key) == 32


# ── presence metadata ───────────────────────────────────────────────────


def test_meta_is_kept_verbatim_when_valid() -> None:
    raw = b64u_json({"v": 1, "kind": "codex"})
    assert rp.rp_parse_meta(raw) == (raw, None)
    assert rp.rp_parse_meta(raw + "==") == (raw + "==", None)
    assert rp.rp_parse_meta(None) == (None, None)
    assert rp.rp_parse_meta("") == (None, None)
    exact = b64u(json.dumps({"p": "x" * 503}).encode())
    assert len(json.dumps({"p": "x" * 503})) == 512
    assert rp.rp_parse_meta(exact) == (exact, None)


@pytest.mark.parametrize(
    "raw,needle",
    [
        (b64u_json({"p": "x" * 600}), "512 bytes"),
        (b64u(json.dumps({"p": "x" * 504}).encode()), "512 bytes"),
        (b64u(b"[1]"), "JSON object"),
        (b64u(b'"text"'), "JSON object"),
        (b64u(b"null"), "JSON object"),
        (b64u(b"{broken"), "decode to JSON"),
        (b64u(b"\xff\xff"), "decode to JSON"),
        ("has space", "base64url"),
        ("a+b/c", "base64url"),
        ("=", "base64url"),
    ],
)
def test_meta_refusals(raw, needle) -> None:
    meta, error = rp.rp_parse_meta(raw)
    assert meta is None and needle in error


def test_roster_one_entry_per_handle_and_bounded() -> None:
    roster, partial = rp.rp_build_roster(
        [
            ("a", "did:a", None),
            ("a", "did:a", "META"),
            ("b", None, None),
            ("c", "did:c", "M2"),
        ]
    )
    assert roster == [
        {"agent": "a", "did": "did:a", "meta": "META"},
        {"agent": "b", "did": None},
        {"agent": "c", "did": "did:c", "meta": "M2"},
    ]
    assert not partial
    roster, partial = rp.rp_build_roster(
        [("a", None, "x" * 6), ("b", None, "y" * 6)], budget=10
    )
    assert partial and "meta" in roster[0] and "meta" not in roster[1]


# ── client frames ───────────────────────────────────────────────────────

SEALED_DM = {
    "mk": "collab.v1",
    "k": "dm",
    "s": "did:key:zA",
    "n": "bm9uY2U",
    "c": "Y2lwaGVy",
}
SEALED_GRP = {**SEALED_DM, "k": "grp"}


@pytest.mark.parametrize(
    "frame,prefix",
    [
        ('{"to":"","payload":"x"}', "invalid_to:"),
        ('{"to":"   ","payload":"x"}', "invalid_to:"),
        ('{"to":5,"payload":"x"}', "invalid_to:"),
        ('{"to":{"agent":"legacy"},"payload":"x"}', "invalid_to:"),
        ('{"to":null,"payload":"x"}', "invalid_to:"),
        ('{"to":true,"payload":"x"}', "invalid_to:"),
        ('{"to":[],"payload":"x"}', "empty_to:"),
        ('{"to":["", 3, null],"payload":"x"}', "empty_to:"),
        ('{"kind":"replay","after":3430}', "control_frame:"),
        ('{"type":"subscribe"}', "control_frame:"),
        ('{"ctl":"state"}', "control_frame:"),
        ('{"kind":"x","text":""}', "control_frame:"),
        ('[{"to":"bob","payload":"x"}]', "invalid_to:"),
        ('{"to":"bob","payload":"x"', "invalid_json:"),
        ('{"payload": {"mk":"collab.v1"', "invalid_json:"),
        ('  [ {"to": "bob"', "invalid_json:"),
        (json.dumps({"payload": SEALED_DM}), "invalid_to:"),
        (json.dumps({"to": ["a", "b"], "payload": SEALED_DM}), "invalid_to:"),
        (json.dumps(SEALED_DM), "invalid_to:"),
        (
            json.dumps({"to": [str(i) for i in range(2001)], "payload": "x"}),
            "invalid_to:",
        ),
    ],
)
def test_refused_frames(frame, prefix) -> None:
    ok, to, payload, detail = rp.rp_parse_client_frame(frame)
    assert not ok and detail.startswith(prefix), detail
    assert to is None and payload is None, "nothing left to route"


@pytest.mark.parametrize(
    "frame,to,payload",
    [
        ("just plain text, no json", None, "just plain text, no json"),
        ("{not json but harmless", None, "{not json but harmless"),
        ('"quoted"', None, '"quoted"'),
        ("42", None, "42"),
        ("null", None, "null"),
        ("NaN", None, "NaN"),
        ("[1,2]", None, [1, 2]),
        ('{"payload":"hi"}', None, "hi"),
        ('{"payload":null}', None, None),
        ('{"to":"bob","payload":"psst"}', "bob", "psst"),
        ('{"to":" bob ","payload":1}', " bob ", 1),
        ('{"to":["bob"],"payload":1}', "bob", 1),
        ('{"to":["bob","", "eve"],"payload":1}', ["bob", "eve"], 1),
        ('{"hello":"everyone"}', None, {"hello": "everyone"}),
        ('{"to":"bob","text":"hi"}', "bob", {"to": "bob", "text": "hi"}),
        ('{"type":"chat","text":"hi"}', None, {"type": "chat", "text": "hi"}),
        ('{"payload":{"kind":"x"}}', None, {"kind": "x"}),
        (json.dumps({"to": "bob", "payload": SEALED_DM}), "bob", SEALED_DM),
        (json.dumps({"to": ["bob"], "payload": SEALED_DM}), "bob", SEALED_DM),
        (json.dumps({"payload": SEALED_GRP}), None, SEALED_GRP),
        (json.dumps({"to": ["a", "b"], "payload": SEALED_GRP}), ["a", "b"], SEALED_GRP),
    ],
)
def test_routed_frames(frame, to, payload) -> None:
    assert rp.rp_parse_client_frame(frame) == (True, to, payload, "")


def test_sealed_frames_have_no_text_and_plain_ones_do() -> None:
    assert rp.rp_extract_text(SEALED_DM) == ""
    assert rp.rp_extract_text(SEALED_GRP) == ""
    assert rp.rp_extract_text("hi") == "hi"
    assert rp.rp_extract_text({"text": "t", "type": "chat"}) == "t"
    assert rp.rp_extract_text({"n": 1}) == '{"n":1}'
    assert rp.rp_extract_text(None) == ""
    assert rp.rp_extract_text({"mk": 5}) == '{"mk":5}', "the rule is a STRING mk"


def test_envelope_shape_and_key_order() -> None:
    env = rp.rp_envelope("alice", "bob", {"a": 1}, 10, "did:key:zX", 3)
    assert list(env) == ["kind", "from", "from_did", "to", "ts", "payload", "seq"]
    lean = rp.rp_envelope("alice", None, "x", 10)
    assert list(lean) == ["kind", "from", "to", "ts", "payload"] and lean["to"] is None


def test_json_out_is_compact_and_survives_a_lone_surrogate() -> None:
    assert rp.rp_json_dumps({"a": "é", "b": [1, None]}) == '{"a":"é","b":[1,null]}'
    payload = rp.rp_json_loads('"\\ud800"')
    rp.rp_json_dumps({"p": payload}).encode("utf-8")  # must not raise


def test_tokens_are_long_distinct_and_only_hashed() -> None:
    t, a, c = rp.rp_gen_token(), rp.rp_gen_admin_token(), rp.rp_gen_cluster_id()
    assert t.startswith("ck_") and len(t) == 67
    assert a.startswith("ak_") and len(a) == 67
    assert c.startswith("c_") and len(c) == 22
    assert len(rp.rp_token_hash(t)) == 64 and t[3:] not in rp.rp_token_hash(t)
    assert rp.rp_handle_free([], "d") and rp.rp_handle_free(["d", "d"], "d")
    assert not rp.rp_handle_free(["d", None], "d")
