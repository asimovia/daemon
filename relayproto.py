"""relayproto.py — the cluster relay's wire rules, as pure functions.

The daemon can act as the meeting point of a private cluster on loopback
(`localrelay.py`). The rules a meeting point applies to what clients send are
the ones of the collaboration companion (`collaboration.md` §3, §9): this
module is their one implementation in the daemon, with no socket, no thread
and no clock of its own, so every rule is unit-testable against the shared
vectors.

    rp_parse_meta           `?meta=` — size and shape, never the fields
    rp_build_roster         `ready.roster`, bounded
    rp_parse_client_frame   one client text frame → route it, or refuse it
    rp_extract_text         what counts as a text message (sealed frames do not)
    rp_verify_join_proof    proof of key on connect (Ed25519, ±120 s)
    RpNonceCache            nonces of accepted proofs, in memory, bounded
    rp_gen_* / rp_token_hash   ids and credentials; only hashes are kept

Every top-level name carries the `rp_` / `Rp` / `RP_` prefix: the bundle is
one flat namespace and refuses a name defined twice.

Deps: crypto_ed25519 (the vendored verifier the signed self-update uses).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple, Union

from crypto_ed25519 import ed25519_verify

RP_META_MAX_BYTES = 512
RP_META_MAX_CHARS = -(-(RP_META_MAX_BYTES * 4) // 3) + 2  # + optional padding
RP_ROSTER_META_BUDGET = 256 * 1024
RP_PROOF_MAX_BYTES = 256
RP_PROOF_WINDOW_S = 120
# A proof is acceptable for at most 2 × the window, so a nonce is remembered that long.
RP_NONCE_TTL_S = 2 * RP_PROOF_WINDOW_S
RP_NONCE_CACHE_MAX = 4096
RP_MAX_TARGETS = 2000
RP_CONTENT_KEYS = ("text", "message", "msg", "content")
# Keys of the frames the relay SENDS. A client frame built around one of them,
# with no payload and no content, is a guess at a control plane that does not exist.
RP_CONTROL_KEYS = ("kind", "type", "ctl")

_RP_B64U = re.compile(r"^[A-Za-z0-9_-]*$")
_RP_META_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
_RP_ENVELOPE_START = re.compile(r"^\s*[\[{]")
_RP_ENVELOPE_KEY = re.compile(r'"(?:to|payload|kind|ctl|type)"\s*:')
_RP_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
# What a handle is trimmed of before it counts as empty: the ECMAScript
# WhiteSpace and LineTerminator sets, so the rule is the reference relay's.
_RP_WS = "\t\n\x0b\x0c\r \xa0                　﻿"
_RP_SAFE_INT = 2**53 - 1


# ── ids and credentials ─────────────────────────────────────────────────


def rp_gen_cluster_id() -> str:
    return "c_" + secrets.token_hex(10)


def rp_gen_token() -> str:
    """The join credential every member holds (256 bits)."""
    return "ck_" + secrets.token_hex(32)


def rp_gen_admin_token() -> str:
    """The creator-only credential: the only one that deletes the cluster."""
    return "ak_" + secrets.token_hex(32)


def rp_token_hash(token: str) -> str:
    """What is persisted in place of a token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ── JSON as the reference relay reads and writes it ─────────────────────


def _rp_no_constant(name: str) -> Any:
    raise ValueError(f"not JSON: {name}")


def rp_json_loads(text: str) -> Any:
    """Strict JSON: `NaN` and `Infinity` are not values. Raises ValueError."""
    try:
        return json.loads(text, parse_constant=_rp_no_constant)
    except RecursionError as e:  # absurd nesting: not a frame we route
        raise ValueError("nesting too deep") from e


def rp_json_dumps(obj: Any) -> str:
    """Compact, and non-ASCII left as it is, like the reference relay. A lone
    surrogate cannot be written as UTF-8, so such a value is escaped."""
    out = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    try:
        out.encode("utf-8")
    except UnicodeEncodeError:
        out = json.dumps(obj, separators=(",", ":"), ensure_ascii=True)
    return out


def _rp_b64u_bytes(s: str) -> Optional[bytes]:
    """Unpadded base64url → bytes; None for anything else."""
    if not isinstance(s, str) or not _RP_B64U.match(s) or len(s) % 4 == 1:
        return None
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except ValueError:
        return None


def _rp_utf8(data: bytes) -> str:
    """Strict UTF-8, a leading byte-order mark dropped (as the reference relay)."""
    text = data.decode("utf-8")
    return text[1:] if text.startswith("\ufeff") else text


# ── presence metadata (§3.1) ────────────────────────────────────────────


def rp_parse_meta(raw: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """`(meta, error)`. The relay checks size and shape, keeps the string with
    the socket and echoes it unmodified; it never reads the fields."""
    if raw is None or raw == "":
        return None, None
    too_long = f"meta exceeds {RP_META_MAX_BYTES} bytes decoded"
    if len(raw) > RP_META_MAX_CHARS:
        return None, too_long
    if not _RP_META_RE.match(raw):
        return None, "meta must be base64url"
    data = _rp_b64u_bytes(raw.rstrip("="))
    if data is None:
        return None, "meta must be base64url"
    if len(data) > RP_META_MAX_BYTES:
        return None, too_long
    try:
        value = rp_json_loads(_rp_utf8(data))
    except (UnicodeDecodeError, ValueError):
        return None, "meta must decode to JSON"
    if not isinstance(value, dict):
        return None, "meta must decode to a JSON object"
    return raw, None


def rp_build_roster(
    members: List[Tuple[str, Optional[str], Optional[str]]],
    budget: int = RP_ROSTER_META_BUDGET,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Visible members as `(agent, did, meta)`, one entry per handle (the first
    socket that carries a `meta` speaks for the handle). Past `budget`
    characters of `meta` the rest are listed without it: `(roster, partial)`."""
    by_handle: Dict[str, List[Optional[str]]] = {}
    for agent, did, meta in members:
        seen = by_handle.get(agent)
        if seen is None:
            by_handle[agent] = [did, meta]
        elif not seen[1] and meta:
            seen[1] = meta
    used = 0
    partial = False
    roster: List[Dict[str, Any]] = []
    for agent, (did, meta) in by_handle.items():
        entry: Dict[str, Any] = {"agent": agent, "did": did}
        if meta:
            if used + len(meta) <= budget:
                entry["meta"] = meta
                used += len(meta)
            else:
                partial = True
        roster.append(entry)
    return roster, partial


# ── client frames (§3.1.1) ──────────────────────────────────────────────


def rp_extract_text(payload: Any) -> str:
    """The text a message counts as ("" = it is not counted). An object payload
    with a string `mk` (a sealed frame) is opaque: it has no text."""
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("mk"), str):
            return ""
        for k in RP_CONTENT_KEYS:
            if isinstance(payload.get(k), str):
                return payload[k]
        return rp_json_dumps(payload)
    if isinstance(payload, list):
        return rp_json_dumps(payload)
    return str(payload)


RpTo = Union[str, List[str], None]


def _rp_handle_ok(h: Any) -> bool:
    return isinstance(h, str) and bool(h.strip(_RP_WS))


def rp_parse_client_frame(message: str) -> Tuple[bool, RpTo, Any, str]:
    """Classify one client text frame: `(ok, to, payload, detail)`.

    A bare string (or a JSON scalar) is a broadcast of the text as sent; a JSON
    array is a broadcast of that array; `{to?, payload}` is the envelope; a bare
    JSON object is its own payload. A malformed frame is refused and never
    routed: falling back to a broadcast would publish an intended direct
    message, or a protocol guess, to the whole cluster."""
    try:
        parsed = rp_json_loads(message)
    except ValueError:
        # Bare chat stays chat; a damaged envelope is never published as a line.
        if _RP_ENVELOPE_START.match(message) and _RP_ENVELOPE_KEY.search(message):
            return False, None, None, "invalid_json: malformed envelope"
        return True, None, message, ""
    if isinstance(parsed, list):
        if any(isinstance(v, dict) and "to" in v for v in parsed):
            return False, None, None, "invalid_to: nested recipient"
        return True, None, parsed, ""
    if not isinstance(parsed, dict):
        return True, None, message, ""
    to: RpTo = None
    if "to" in parsed:
        raw = parsed["to"]
        if _rp_handle_ok(raw):
            to = raw
        elif isinstance(raw, list):
            handles = [h for h in raw if _rp_handle_ok(h)]
            if not handles:
                return (
                    False,
                    None,
                    None,
                    "empty_to: `to` array had no valid handles — message NOT sent "
                    "(refusing to broadcast an intended direct message)",
                )
            if len(handles) > RP_MAX_TARGETS:
                return False, None, None, "invalid_to: too many targets"
            to = handles[0] if len(handles) == 1 else handles
        else:
            return (
                False,
                None,
                None,
                "invalid_to: `to` must be a non-empty handle or an array of handles "
                "— message NOT sent (omit `to` to broadcast)",
            )
    has_payload = "payload" in parsed
    body = parsed["payload"] if has_payload else parsed
    if (
        isinstance(body, dict)
        and body.get("mk") == "collab.v1"
        and body.get("k") == "dm"
        and not isinstance(to, str)
    ):
        return (
            False,
            None,
            None,
            "invalid_to: sealed direct messages require one recipient",
        )
    if has_payload:
        return True, to, parsed["payload"], ""
    control = next((k for k in RP_CONTROL_KEYS if k in parsed), None)
    if control and not any(
        isinstance(parsed.get(k), str) and parsed[k] for k in RP_CONTENT_KEYS
    ):
        return (
            False,
            None,
            None,
            f"control_frame: `{control}` is not a client command — the channel is "
            "live only and has no control plane; send { to?, payload }. Frame NOT sent",
        )
    return True, to, parsed, ""


def rp_envelope(
    sender: str,
    to: RpTo,
    payload: Any,
    ts: int,
    from_did: Optional[str] = None,
    seq: Optional[int] = None,
) -> Dict[str, Any]:
    """The message frame members receive. `from_did` and `seq` are omitted when
    absent; key order is the reference relay's."""
    out: Dict[str, Any] = {"kind": "message", "from": sender}
    if from_did:
        out["from_did"] = from_did
    out["to"] = to
    out["ts"] = ts
    out["payload"] = payload
    if seq is not None:
        out["seq"] = seq
    return out


def rp_handle_free(existing: List[Optional[str]], did: Optional[str]) -> bool:
    """May a socket with `did` share a handle whose live sockets carry `existing`?"""
    return all(d == did for d in existing)


# ── proof of key on connect (§3.1.2) ────────────────────────────────────


def _rp_base58(s: str) -> Optional[bytes]:
    n = 0
    for ch in s:
        i = _RP_B58.find(ch)
        if i < 0:
            return None
        n = n * 58 + i
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * (len(s) - len(s.lstrip("1"))) + body


def rp_ed25519_key_of_did(did: Optional[str]) -> Optional[bytes]:
    """The 32-byte Ed25519 key of a `did:key:z…` (base58btc, multicodec
    0xed 0x01); None for any other DID."""
    if not did or not did.startswith("did:key:z") or len(did) > 80:
        return None
    raw = _rp_base58(did[len("did:key:z") :])
    if raw is None or len(raw) != 34 or raw[0] != 0xED or raw[1] != 0x01:
        return None
    return raw[2:]


def rp_join_proof_message(cluster_id: str, agent: str, ts: int, n: str) -> str:
    return f"collab.v1 join|{cluster_id}|{agent}|{ts}|{n}"


def rp_verify_join_proof(
    cluster_id: str,
    agent: str,
    did: Optional[str],
    proof: Optional[str],
    now: int,
    verify=ed25519_verify,
) -> Tuple[bool, str, str, int, str]:
    """`(ok, error, detail, ts, n)`. Checks everything about a join proof
    except whether its nonce was seen before (the caller owns that memory).
    The cheap checks run first; the signature is last. `now` is Unix seconds."""

    def bad(error: str, detail: str) -> Tuple[bool, str, str, int, str]:
        return False, error, detail, 0, ""

    key = rp_ed25519_key_of_did(did)
    if key is None:
        return bad(
            "proof_invalid",
            "a connection with meta needs did=did:key:z… holding an Ed25519 key",
        )
    if not proof:
        return bad(
            "proof_required",
            "a connection with meta needs proof=<base64url JSON {ts, n, sig}>",
        )
    if len(proof) > -(-(RP_PROOF_MAX_BYTES * 4) // 3):
        return bad("proof_invalid", f"proof exceeds {RP_PROOF_MAX_BYTES} bytes decoded")
    data = _rp_b64u_bytes(proof)
    if data is None or len(data) > RP_PROOF_MAX_BYTES:
        return bad("proof_invalid", "proof must be unpadded base64url")
    try:
        p = rp_json_loads(_rp_utf8(data))
    except (UnicodeDecodeError, ValueError):
        return bad("proof_invalid", "proof must decode to JSON")
    if not isinstance(p, dict):
        return bad("proof_invalid", "proof must decode to a JSON object")
    ts, n, sig = p.get("ts"), p.get("n"), p.get("sig")
    if isinstance(ts, float) and ts.is_integer():
        ts = int(ts)
    if isinstance(ts, bool) or not isinstance(ts, int) or not 0 <= ts <= _RP_SAFE_INT:
        return bad("proof_invalid", "proof.ts must be integer Unix seconds")
    n_bytes = _rp_b64u_bytes(n) if isinstance(n, str) else None
    if n_bytes is None or len(n_bytes) != 16:
        return bad("proof_invalid", "proof.n must be 16 bytes, unpadded base64url")
    sig_bytes = _rp_b64u_bytes(sig) if isinstance(sig, str) else None
    if sig_bytes is None or len(sig_bytes) != 64:
        return bad(
            "proof_invalid",
            "proof.sig must be a 64-byte Ed25519 signature, unpadded base64url",
        )
    if abs(now - ts) > RP_PROOF_WINDOW_S:
        return bad(
            "proof_expired",
            f"proof.ts is more than {RP_PROOF_WINDOW_S} s from the relay's clock ({now})",
        )
    message = rp_join_proof_message(cluster_id, agent, ts, n).encode("utf-8")
    try:
        valid = bool(verify(key, message, sig_bytes))
    except Exception:  # noqa: BLE001 — a verifier that raises has not verified
        valid = False
    if not valid:
        return bad(
            "proof_invalid",
            "signature does not verify for this did, cluster, agent, ts and n",
        )
    return True, "", "", ts, n


class RpNonceCache:
    """Nonces of accepted proofs, in memory, bounded. `add` returns False when
    the cache is full of live entries: the caller refuses the join."""

    def __init__(
        self, max_entries: int = RP_NONCE_CACHE_MAX, ttl: int = RP_NONCE_TTL_S
    ):
        self._seen: Dict[str, int] = {}  # key → expiry (Unix seconds)
        self._max = max_entries
        self._ttl = ttl

    def has(self, key: str, now: int) -> bool:
        return self._seen.get(key, 0) > now

    def add(self, key: str, now: int) -> bool:
        if len(self._seen) >= self._max:
            for k in [k for k, exp in self._seen.items() if exp <= now]:
                del self._seen[k]
            if len(self._seen) >= self._max:
                return False
        self._seen[key] = now + self._ttl
        return True

    def drop_prefix(self, prefix: str) -> None:
        for k in [k for k in self._seen if k.startswith(prefix)]:
            del self._seen[k]

    def __len__(self) -> int:
        return len(self._seen)
