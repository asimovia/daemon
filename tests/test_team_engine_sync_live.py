"""test_team_engine_sync_live.py — ATM14g, against a real spawned daemon.

The unit tests next door pin the rules. This one pins the thing that actually
broke: a SECOND project. The coordinator binding used to run once, at boot,
for the boot project only, so every other project the shared daemon serves
kept `_onboarding_v1` unbound — its turns silently ran the default CLI while
the member card said otherwise, and the chat header had nothing to show.
That is only visible through the real registry + the X-MeshKore-Project route,
which is why it survived four cockpit-side fixes.

Covered end-to-end over HTTP:
  1. the coordinator conv of a non-boot project resolves architect-master,
  2. /chat/snapshot reports its engine (what the chat header reads),
  3. saving the member's engine moves that conv, permanently and for everyone.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def _headers(daemon, project: str) -> dict:
    return {**daemon.auth, "X-MeshKore-Project": project}


def _patch(daemon, path: str, headers: dict, body: dict):
    return daemon.client.request(
        "PATCH", daemon.base + path, headers=headers, json=body
    )


def _conv(daemon, project: str, conv: str) -> dict:
    r = daemon.get("/chat/snapshot", headers=_headers(daemon, project))
    assert r.status_code == 200, r.text
    for c in r.json().get("convs", []):
        if c.get("conv") == conv:
            return c
    raise AssertionError(f"conv {conv!r} absent from {project}'s snapshot")


@pytest.mark.cluster("populated")
def test_second_project_master_chat_follows_its_member_card(
    daemon, tmp_path: Path
) -> None:
    b_root = tmp_path / "project-b"
    b_root.mkdir(parents=True, exist_ok=True)
    r = daemon.post(
        "/projects", headers=daemon.auth, json={"path": str(b_root), "name": "B"}
    )
    assert r.status_code == 201, r.text
    b_id = r.json()["id"]
    hb = _headers(daemon, b_id)

    # The scaffold seeds the default roster, architect-master included.
    r = _patch(
        daemon,
        "/team/architect-master",
        hb,
        {"client": "muse", "model": "muse-spark-1.3-contributor"},
    )
    assert r.status_code == 200, r.text

    # A turn on the coordinator conv, exactly as the cockpit sends it: no
    # `member` field — it is a fixed system conv, not one picked from the
    # roster. The daemon is what has to know whose instance it is.
    r = daemon.post(
        "/chat/dispatch",
        headers=hb,
        json={"conv": "_onboarding_v1", "text": "hello"},
    )
    assert r.status_code in (200, 202), r.text

    # 1 + 2 — bound AND engine-stamped, so the header has something true to
    # show without waiting for a turn to finish.
    snap = _conv(daemon, b_id, "_onboarding_v1")
    assert snap.get("member") == "architect-master"
    assert snap.get("client") == "muse"
    assert snap.get("model") == "muse-spark-1.3-contributor"

    # 3 — change the card's engine; the open conv moves with it.
    r = _patch(
        daemon, "/team/architect-master", hb, {"client": "claude-code", "model": "opus"}
    )
    assert r.status_code == 200, r.text
    snap = _conv(daemon, b_id, "_onboarding_v1")
    assert snap.get("client") == "claude-code"
    assert snap.get("model") == "opus"
