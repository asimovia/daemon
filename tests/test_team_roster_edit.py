"""test_team_roster_edit.py — team-roster-editable (TMR1/TMR2/TMR3).

The roster is the source of truth for who each agent may delegate to and
which engine each open session runs on, so every editing operation has a
blast radius beyond its own file:

1. TMR1 — creating a member from the cockpit sends a NAME and no id. The
   daemon minted none, so `POST /team` answered 400 for EVERY create the
   New-member form ever made: nobody could add a member at all.
2. TMR1 — duplicating copies the whole card but must not copy the three
   fields that would make the twin invalid or dangerous (singleton,
   required, external exposure).
3. TMR2 — deleting a member must leave nobody delegating to a ghost and
   no live conv bound to a member that no longer exists (a dispatch
   naming one is a 400 on every subsequent turn).
4. TMR3 — a save reports where it landed: which live instances take the
   change now and which are mid-turn.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from convmeta import ConvMetaMixin  # noqa: E402
from team import TeamStore, slug_member_id  # noqa: E402
from teamsvc import TeamMixin  # noqa: E402


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = root / ".runtime"
        self.team_dir = root / "team"
        self.credentials = root / "credentials"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.credentials.mkdir(parents=True, exist_ok=True)


class _Archive:
    def is_archived(self, conv: str) -> bool:
        return conv == "archived-conv"


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _Sessions:
    def __init__(self, live: Optional[set] = None) -> None:
        self._live = live or set()

    def has(self, conv: str) -> bool:
        return conv in self._live


class _Daemon(TeamMixin, ConvMetaMixin):
    def __init__(self, root: Path, live: Optional[set] = None) -> None:
        self.paths = _Paths(root)
        self.hub = _Hub()
        self.chat_archive = _Archive()
        self.chat_sessions = _Sessions(live)
        self.team_store = TeamStore(self.paths)
        self._req_local = threading.local()

    def _set_req_project(self, project_id: Optional[str]) -> None:
        self._req_local.project_id = project_id


def _sidecar(d: _Daemon) -> Dict[str, Dict[str, Any]]:
    return json.loads((d.paths.runtime / "conv_meta.json").read_text())


# ── TMR1 · create ──────────────────────────────────────────────────────


def test_create_mints_the_id_from_the_name() -> None:
    assert slug_member_id("SEO writer") == "seo-writer"
    assert slug_member_id("Diseñador  UI!") == "disenador-ui"
    assert slug_member_id("3rd reviewer").startswith("m-")
    assert slug_member_id("   ") == ""


def test_create_without_id_succeeds(tmp_path: Path) -> None:
    """The exact body the cockpit's New-member dialog posts."""
    d = _Daemon(tmp_path)
    code, member = d.team_create_http(
        {
            "name": "SEO writer",
            "emoji": "🔎",
            "client": "claude-code",
            "provider": "anthropic",
            "model": "sonnet",
            "effort": "default",
            "kind": "profile",
            "refs": [],
            "prompt": "Write for search.",
        }
    )
    assert code == 201, member
    assert member["frontmatter"]["id"] == "seo-writer"
    assert member["frontmatter"]["name"] == "SEO writer"
    assert member["body"].strip() == "Write for search."


def test_create_same_name_twice_gets_a_free_id(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    first = d.team_create_http({"name": "Developer", "model": "opus"})[1]
    second = d.team_create_http({"name": "Developer", "model": "opus"})[1]
    assert first["frontmatter"]["id"] == "developer"
    assert second["frontmatter"]["id"] == "developer-2"


def test_create_with_an_unusable_name_still_400s(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    code, body = d.team_create_http({"name": "   ", "model": "opus"})
    assert code == 400
    assert "id must match" in body["error"]


# ── TMR1 · duplicate ───────────────────────────────────────────────────


def test_duplicate_copies_the_card_but_not_the_dangerous_fields(
    tmp_path: Path,
) -> None:
    d = _Daemon(tmp_path)
    d.team_store.team_create(
        {
            "id": "architect-master",
            "name": "Architect Master",
            "kind": "singleton",
            "required": True,
            "exposure": "external",
            "client": "muse",
            "model": "muse-spark-1.3-contributor",
            "owns": "Holds the whole picture.",
            "delegates_to": ["developer"],
            "refs": [".meshkore/context/overview.md"],
            "body": "# Master\n\nStanding instructions.\n",
        },
        today="2026-09-21",
    )
    code, copy = d.team_duplicate_http("architect-master")
    assert code == 201
    fm = copy["frontmatter"]
    assert fm["id"] == "architect-master-copy"
    assert fm["name"] == "Architect Master (duplicate)"
    # Copied verbatim.
    assert fm["client"] == "muse"
    assert fm["model"] == "muse-spark-1.3-contributor"
    assert fm["delegates_to"] == ["developer"]
    assert fm["refs"] == [".meshkore/context/overview.md"]
    assert copy["body"].strip().endswith("Standing instructions.")
    # NOT copied: the twin would fight for the singleton slot, be
    # undeletable, and inherit an external surface nobody asked for.
    assert fm["kind"] == "profile"
    assert fm["required"] is False
    assert fm["exposure"] == "internal"
    assert any(e["type"] == "team.created" for e in d.hub.events)


def test_duplicate_twice_walks_the_suffix(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    d.team_store.team_create({"id": "dev", "model": "opus"}, today="2026-09-21")
    assert d.team_duplicate_http("dev")[1]["frontmatter"]["id"] == "dev-copy"
    assert d.team_duplicate_http("dev")[1]["frontmatter"]["id"] == "dev-copy-2"


def test_duplicate_unknown_member_is_404(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    assert d.team_duplicate_http("nope")[0] == 404


# ── TMR2 · delete closes the circle ────────────────────────────────────


def test_delete_strips_the_member_from_everyone_elses_delegates_to(
    tmp_path: Path,
) -> None:
    d = _Daemon(tmp_path)
    for mid, dt in (("deployer", []), ("developer", ["deployer", "tester"])):
        d.team_store.team_create(
            {"id": mid, "model": "opus", "delegates_to": dt}, today="2026-09-21"
        )
    code, body = d.team_delete_http("deployer")
    assert code == 200
    assert body["rewired_members"] == ["developer"]
    left = d.team_store.team_get("developer")["frontmatter"]["delegates_to"]
    assert left == ["tester"]
    assert any(
        e["type"] == "team.updated" and e["id"] == "developer" for e in d.hub.events
    )


def test_delete_unbinds_its_live_convs_but_keeps_their_engine(
    tmp_path: Path,
) -> None:
    d = _Daemon(tmp_path)
    d.team_store.team_create({"id": "seo", "model": "opus"}, today="2026-09-21")
    d._conv_meta_set("c1", "custom", None, member="seo", client="muse", model="opus")
    d._conv_meta_set("c2", "custom", None, member="other", model="sonnet")

    body = d.team_delete_http("seo")[1]
    assert body["unbound_convs"] == ["c1"]
    meta = _sidecar(d)
    assert "member" not in meta["c1"]
    # The conv keeps working: its dials are intact, it is simply no longer
    # an instance of anybody.
    assert meta["c1"]["client"] == "muse"
    assert meta["c1"]["model"] == "opus"
    assert meta["c2"]["member"] == "other"


def test_required_member_is_still_undeletable(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    d.team_store.team_create(
        {"id": "boss", "kind": "singleton", "required": True, "model": "opus"},
        today="2026-09-21",
    )
    assert d.team_delete_http("boss")[0] == 409


# ── TMR3 · a save says where it landed ─────────────────────────────────


def test_update_reports_which_instances_took_the_change(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, live={"busy-conv"})
    d.team_store.team_create(
        {"id": "dev", "model": "opus", "body": "old profile"}, today="2026-09-21"
    )
    for conv in ("idle-conv", "busy-conv", "archived-conv"):
        d._conv_meta_set(conv, "custom", None, member="dev", model="opus")

    code, member = d.team_update_http("dev", {"model": "sonnet"})
    assert code == 200
    applied = member["applied"]
    assert applied["convs"] == ["busy-conv", "idle-conv"]
    assert applied["busy"] == ["busy-conv"]
    assert applied["engine_changed"] is True
    assert applied["profile_changed"] is False


def test_update_flags_a_rewritten_profile(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    d.team_store.team_create(
        {"id": "dev", "model": "opus", "body": "old profile"}, today="2026-09-21"
    )
    member = d.team_update_http("dev", {"prompt": "new standing instructions"})[1]
    assert member["applied"]["profile_changed"] is True
    assert member["applied"]["engine_changed"] is False
