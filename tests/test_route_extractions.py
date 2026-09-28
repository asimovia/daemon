"""test_route_extractions.py — audit 2026-09-27: the policies that used to
live inline in the HTTP routers, tested as the functions they now are.

Each of these was 25-50 lines inside `route_get` / `route_post` — the only
code in the daemon that knew the local-token origin rule, the debug query
grammar, the queue URL grammar or the upload MIME map — and none of it was
reachable without spawning a daemon. They are plain functions now, next to
the state they act on, and the routers know a path prefix and nothing else.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatqueue import queue_route_get, queue_route_post  # noqa: E402
from readapi import QueryMixin  # noqa: E402
from uploads import content_type_for  # noqa: E402


# ── /auth/local-token ─────────────────────────────────────────────────


class _Daemon(QueryMixin):
    def __init__(self, data):
        self.token = "tok-123"
        self.cluster = type("C", (), {"data": data})()


def test_local_token_goes_only_to_the_cockpit_origins() -> None:
    d = _Daemon({})
    assert d.auth_local_token("https://architect.meshkore.com") == (
        200,
        {"token": "tok-123"},
    )
    assert d.auth_local_token("http://localhost:4173")[0] == 200
    assert d.auth_local_token("https://127.0.0.1")[0] == 200
    # The CORS allowlist is wider than this on purpose: a preview build on
    # pages.dev is not this machine's cockpit.
    assert d.auth_local_token("https://abc.meshkore-portal.pages.dev")[0] == 403
    assert d.auth_local_token("https://evil.example")[0] == 403
    assert d.auth_local_token("")[0] == 403


def test_local_token_respects_the_cluster_opt_out() -> None:
    d = _Daemon({"daemon": {"local_token_auto": False}})
    assert d.auth_local_token("https://architect.meshkore.com")[0] == 403
    # Any other value of the flag (absent, True, garbage) means enabled.
    assert (
        _Daemon({"daemon": {"local_token_auto": "no"}}).auth_local_token(
            "https://architect.meshkore.com"
        )[0]
        == 200
    )
    assert _Daemon("not a dict").auth_local_token("https://localhost")[0] == 200


# ── /chat/conv/<id>/queue… ────────────────────────────────────────────


class _Manager:
    def __init__(self):
        self.calls = []

    def list(self, cid):
        self.calls.append(("list", cid))
        return [{"id": "q1"}]

    def enqueue(self, cid, text, attachments=None):
        if text == "boom":
            raise ValueError("queue full")
        return {"id": "q2", "text": text}

    def edit(self, cid, item_id, text):
        return None if item_id == "missing" else {"id": item_id, "text": text}

    def move(self, cid, item_id, pos):
        return {"id": item_id, "position": pos}

    def promote(self, cid, item_id):
        return {"id": item_id, "promoted": True}


def test_queue_get_is_none_for_non_queue_paths_and_200_for_an_empty_queue() -> None:
    m = _Manager()
    assert queue_route_get(m, "abc/messages") is None
    code, body = queue_route_get(m, "abc/queue")
    assert code == 200 and body["conv"] == "abc" and body["items"] == [{"id": "q1"}]
    assert queue_route_get(m, "/queue") == (400, {"error": "conv id required"})


def test_queue_post_grammar() -> None:
    m = _Manager()
    assert queue_route_post(m, "abc/messages", {}) is None
    assert queue_route_post(m, "abc/queue", {"text": " hi "}) == (
        200,
        {"conv": "abc", "item": {"id": "q2", "text": "hi"}},
    )
    assert queue_route_post(m, "abc/queue", {}) == (400, {"error": "text required"})
    assert queue_route_post(m, "abc/queue", {"text": "boom"}) == (
        400,
        {"error": "queue full"},
    )
    assert queue_route_post(m, "abc/queue/q1/edit", {"text": "x"})[0] == 200
    assert queue_route_post(m, "abc/queue/missing/edit", {"text": "x"})[0] == 404
    assert queue_route_post(m, "abc/queue/q1/move", {"position": "2"})[1]["item"] == {
        "id": "q1",
        "position": 2,
    }
    assert queue_route_post(m, "abc/queue/q1/move", {})[0] == 400
    assert queue_route_post(m, "abc/queue/q1/promote", None)[1]["item"]["promoted"]
    # A verb the grammar does not know falls through to the router.
    assert queue_route_post(m, "abc/queue/q1/explode", {}) is None
    # Percent-encoded conv ids are decoded once.
    assert queue_route_post(m, "a%20b/queue/q1/promote", {})[1]["conv"] == "a b"


# ── /chat/uploads/… ───────────────────────────────────────────────────


def test_content_type_is_by_extension_and_case_insensitive() -> None:
    assert content_type_for(Path("x/shot.PNG")) == "image/png"
    assert content_type_for(Path("x/photo.jpeg")) == "image/jpeg"
    assert content_type_for(Path("x/report.pdf")) == "application/octet-stream"
    assert content_type_for(Path("x/noext")) == "application/octet-stream"
