"""test_delegation_live.py — HD-1/2/3 against a real spawned daemon.

The thing the operator asked for, end to end: a principal conv delegates a
step to a catalog member with ONE call, the child runs (a fake CLI here),
ends with a ⟦report⟧, and the PARENT — a plain custom conv, not a
roadmap-architect — is woken with that report as a `[delegate-wake]` turn.
Plus the two guards that only show over HTTP: a cycle and the depth cap.
"""

from __future__ import annotations

import json
import time

import pytest

from conftest import Daemon, store_call

REPORT = {
    "outcome": "success",
    "commit": None,
    "files": ["x.py"],
    "tests": "green",
    "next": "-",
}

# Every reply (parent and child alike) ends with a report line; a parent with
# no parent of its own simply has nobody to wake.
RESULT_TEXT = "done\n⟦report⟧ " + json.dumps(REPORT) + "\n"

# `!r` embeds the reply as a valid Python literal — a naive f-string put raw
# double quotes inside a double-quoted literal and the fake died with exit=1
# (which, pleasingly, the wake reported as ✗ no-report exit=1).
FAKE_CLAUDE = f"""#!/usr/bin/env python3
import sys, json
sys.stdin.read()
print(json.dumps({{
    "type": "result",
    "result": {RESULT_TEXT!r},
    "usage": {{"input_tokens": 1, "output_tokens": 1,
              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
}}), flush=True)
"""


def _install_fake_claude(daemon: Daemon) -> None:
    binp = daemon.work / "bin" / "claude"
    binp.write_text(FAKE_CLAUDE)
    binp.chmod(0o755)


def _ensure_members(daemon: Daemon, *ids: str) -> None:
    """GA-6 — a project is seeded with ONE member, so a test that delegates
    to `developer` has to put a developer on the roster first. That is the
    real contract now: teammates exist because the operator wrote them."""
    have = {m["id"] for m in store_call(daemon.root, "query", "members")["results"]}
    for mid in ids:
        if mid not in have:
            store_call(
                daemon.root,
                "new",
                "members",
                f"id={mid}",
                f"title={mid.title()}",
                "model=opus",
            )


def _messages(daemon: Daemon, conv: str) -> list:
    r = daemon.get(f"/chat/conv/{conv}/messages", headers=daemon.auth)
    return r.json().get("messages", []) if r.status_code == 200 else []


def _wait(pred, timeout: float = 25.0, what: str = ""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(0.25)
    raise AssertionError(f"timed out waiting for {what}")


def _idle(daemon: Daemon, conv: str) -> bool:
    convs = daemon.get("/chat/convs", headers=daemon.auth).json()["convs"]
    me = next((c for c in convs if c["conv"] == conv), None)
    return bool(me) and not me["live"]


@pytest.mark.cluster("populated")
def test_delegate_child_reports_and_wakes_a_custom_parent(daemon: Daemon) -> None:
    _ensure_members(daemon, "developer")
    _install_fake_claude(daemon)
    parent = "principal-dev"

    # The parent exists as an ordinary conv (the operator's tab).
    r = daemon.post(
        "/chat/dispatch", headers=daemon.auth, json={"conv": parent, "text": "start"}
    )
    assert r.status_code in (200, 202), r.text
    _wait(lambda: _idle(daemon, parent), what="parent's first turn")
    turns_before = sum(
        1 for m in _messages(daemon, parent) if m.get("type") == "chat.user"
    )

    # ONE call hands a step to a catalog member.
    r = daemon.post(
        "/chat/delegate",
        headers=daemon.auth,
        json={"parent_conv": parent, "member": "developer", "brief": "add x.py"},
    )
    assert r.status_code == 202, r.text
    child = r.json()["conv"]
    # BT-19 — a per-brief member (the default) gets a fresh session per
    # brief, named for the member.
    assert child.startswith("mb-developer-") and r.json()["depth"] == 1
    assert r.json()["reused"] is False and r.json()["open_requests"] == 1
    request_id = r.json()["request_id"]

    # The child's report is persisted on its conv and it wakes the parent.
    def _woken():
        return [
            m
            for m in _messages(daemon, parent)
            if m.get("type") == "chat.user" and m.get("author") == "delegate-wake"
        ]

    wakes = _wait(_woken, what="delegate-wake on the parent")
    assert len(wakes) == 1, wakes
    text = wakes[0]["text"]
    assert f"[delegate-wake] `{child}` (developer)" in text
    assert request_id in text
    assert "VERDICT: ✓ success" in text
    assert '"files": [\n    "x.py"\n  ]' in text or '"x.py"' in text
    # The marker itself never reaches the chat.
    child_final = next(
        m for m in _messages(daemon, child) if m.get("type") == "chat.assistant.final"
    )
    assert "report" not in child_final["text"]
    # Exactly one wake per finished child turn, even after the parent's own
    # (report-carrying) wake turn finishes.
    _wait(lambda: _idle(daemon, parent), what="parent's wake turn")
    time.sleep(1.0)
    assert len(_woken()) == 1
    assert (
        sum(1 for m in _messages(daemon, parent) if m.get("type") == "chat.user")
        == turns_before + 1
    )

    # The snapshot exposes the tree + the report for the cockpit.
    snap = daemon.get("/chat/snapshot", headers=daemon.auth).json()
    row = next(c for c in snap["convs"] if c["conv"] == child)
    # HD-12 — the edge lives in the ledger while the brief is open, and the
    # ledger is empty again once it has been reported on.
    assert row["open_requests"] == []
    parent_row = next(c for c in snap["convs"] if c["conv"] == parent)
    assert parent_row["conv"] == parent


@pytest.mark.cluster("populated")
def test_child_inherits_the_parents_anchor_and_trailers(daemon: Daemon) -> None:
    """HD-11 — one unit of work, one roadmap entry. A delegated step that
    anchors itself elsewhere splits the work across two entries, which is
    what §24 exists to prevent."""
    _ensure_members(daemon, "deployer", "tester")
    _install_fake_claude(daemon)
    parent = "anchored-parent"
    r = daemon.post(
        "/chat/dispatch",
        headers=daemon.auth,
        json={
            "conv": parent,
            "text": "start",
            "initiative_id": "alpha",
            "task_id": "T-7",
        },
    )
    assert r.status_code in (200, 202), r.text
    _wait(lambda: _idle(daemon, parent), what="parent idle")

    r = daemon.post(
        "/chat/delegate",
        headers=daemon.auth,
        json={"parent_conv": parent, "member": "deployer", "brief": "ship it"},
    )
    assert r.status_code == 202, r.text
    out = r.json()
    assert out["initiative_id"] == "alpha" and out["task_id"] == "T-7"
    child = out["conv"]

    brief = next(m for m in _messages(daemon, child) if m.get("type") == "chat.user")[
        "text"
    ]
    assert '⟦anchor⟧ {"i":"alpha","t":"T-7"}' in brief
    assert "do NOT create a new initiative or task" in brief
    assert "`Agent: deployer`" in brief and "`Parent: " in brief
    assert "Do not write a diary entry" in brief

    snap = daemon.get("/chat/snapshot", headers=daemon.auth).json()
    row = next(c for c in snap["convs"] if c["conv"] == child)
    assert row["initiative_id"] == "alpha" and row["task_id"] == "T-7"

    # An explicit override still wins (a parent may re-anchor a side step).
    r = daemon.post(
        "/chat/delegate",
        headers=daemon.auth,
        json={
            "parent_conv": parent,
            "member": "tester",
            "brief": "verify",
            "task_id": "T-9",
        },
    )
    assert r.status_code == 202, r.text
    assert r.json()["task_id"] == "T-9"
    assert r.json()["initiative_id"] == "alpha"


@pytest.mark.cluster("populated")
def test_cycle_and_depth_are_refused_over_http(daemon: Daemon) -> None:
    _ensure_members(daemon, "developer")
    _install_fake_claude(daemon)
    daemon.post(
        "/chat/dispatch", headers=daemon.auth, json={"conv": "root", "text": "go"}
    )
    _wait(lambda: _idle(daemon, "root"), what="root idle")

    # root → d1 → d2 → d3 (depth 3 = cap) …
    prev = "root"
    for name in ("d1", "d2", "d3"):
        r = daemon.post(
            "/chat/dispatch",
            headers=daemon.auth,
            json={"conv": name, "text": "go", "parent_conv": prev},
        )
        assert r.status_code in (200, 202), (name, r.text)
        _wait(lambda: _idle(daemon, name), what=f"{name} idle")
        prev = name
    # … d4 would be depth 4.
    r = daemon.post(
        "/chat/dispatch",
        headers=daemon.auth,
        json={"conv": "d4", "text": "go", "parent_conv": "d3"},
    )
    assert r.status_code == 409 and r.json()["error"] == "delegation-depth-exceeded", (
        r.text
    )

    # root under its own descendant is a cycle.
    r = daemon.post(
        "/chat/dispatch",
        headers=daemon.auth,
        json={"conv": "root", "text": "go", "parent_conv": "d2"},
    )
    assert r.status_code == 409 and r.json()["error"] == "delegation-cycle", r.text

    # /chat/delegate validates its inputs before touching the tree.
    r = daemon.post("/chat/delegate", headers=daemon.auth, json={"parent_conv": "root"})
    assert r.status_code == 400 and r.json()["missing"] == ["member", "brief"]
    r = daemon.post(
        "/chat/delegate",
        headers=daemon.auth,
        json={"parent_conv": "nope", "member": "developer", "brief": "x"},
    )
    assert r.status_code == 404
