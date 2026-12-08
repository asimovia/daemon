"""test_team_engine_sync.py — ATM14g (agent-team), edition 43.

Editing a team member's engine (CLI client / LLM / effort) is a state change
that must land on the agents ALREADY OPEN under that profile, and stay landed.
The roster is the store's `members` table, edited through the project tool
(`set <member> model=…`) by the cockpit, an agent CLI or a checkout; the
daemon learns of it from the store watcher.

These tests pin the daemon-side contract:

1. a member engine change is stamped onto every live conv bound to that member
   (on disk → survives restart; broadcast → reaches every open tab; already in
   the sidecar → in force on the very next turn, chained turns included),
2. archived convs and convs bound to OTHER members are left alone,
3. a change that does not move the engine does NOT release a conv the
   operator retuned by hand,
4. the coordinator conv is bound + engine-stamped for EVERY project, not just
   the boot one, and
5. the coordinator conv never loses the singleton race against a duplicate.
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import STANDARD_TOOL, store_call  # noqa: E402
from convmeta import ConvMetaMixin  # noqa: E402
from storesvc import store_init  # noqa: E402
from team import TeamStore  # noqa: E402
from teamsvc import COORDINATOR_CONV, TeamMixin  # noqa: E402

pytestmark = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.meshkore = root / ".meshkore"
        self.runtime = self.meshkore / ".runtime"
        self.credentials = self.meshkore / "credentials"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.credentials.mkdir(parents=True, exist_ok=True)


class _Archive:
    def __init__(self, archived: Optional[set] = None) -> None:
        self._archived = archived or set()

    def is_archived(self, conv: str) -> bool:
        return conv in self._archived


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _Watcher:
    def __init__(self) -> None:
        self.listeners: List[Callable[[], None]] = []

    def changed(self) -> None:
        for fn in self.listeners:
            fn()


class _Daemon(TeamMixin, ConvMetaMixin):
    """The two mixins under test, wired to a tmp project store — the same way
    the real Daemon combines them (every `self.*` resolves on one instance)."""

    def __init__(self, root: Path, archived: Optional[set] = None) -> None:
        tool = root / ".meshkore" / "tool" / "meshkore.py"
        if not tool.exists():
            tool.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(STANDARD_TOOL, tool)
            store_init(root, "engine-sync")
        self.paths = _Paths(root)
        self.hub = _Hub()
        self.chat_archive = _Archive(archived)
        self.team_store = TeamStore(self.paths)
        self.store_watcher = _Watcher()
        self._req_local = threading.local()
        self.borrowed: List[Optional[str]] = []

    # DC-4 stand-ins (the real ones live on Daemon, not on a mixin).
    def _set_req_project(self, project_id: Optional[str]) -> None:
        self.borrowed.append(project_id)
        self._req_local.project_id = project_id


def _member(d: _Daemon, mid: str, **fields: Any) -> None:
    store_call(
        d.paths.root,
        "new",
        "members",
        f"id={mid}",
        f"title={mid}",
        *[f"{k}={v}" for k, v in fields.items()],
        "body=hi",
    )


def _edit(d: _Daemon, mid: str, **fields: Any) -> None:
    """A roster edit through the tool, then the watcher's change signal."""
    store_call(d.paths.root, "set", mid, *[f"{k}={v}" for k, v in fields.items()])
    d.store_watcher.changed()


def _sidecar(d: _Daemon) -> Dict[str, Dict[str, Any]]:
    return json.loads((d.paths.runtime / "conv_meta.json").read_text())


# ── 1/2/3: member engine → bound convs ────────────────────────────────


def test_engine_change_lands_on_every_bound_live_conv(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, archived={"old-conv"})
    _member(d, "dev", client="claude-code", model="opus", effort="default")
    _member(d, "other", client="claude-code", model="sonnet")
    for conv in ("c1", "c2", "old-conv"):
        d._conv_meta_set(conv, "custom", None, member="dev", model="opus")
    d._conv_meta_set("c3", "custom", None, member="other", model="sonnet")
    d._team_watch_engines(None)

    _edit(d, "dev", client="muse", model="muse-spark-1.3-contributor")

    meta = _sidecar(d)
    for conv in ("c1", "c2"):
        assert meta[conv]["client"] == "muse"
        assert meta[conv]["model"] == "muse-spark-1.3-contributor"
        assert meta[conv]["provider"] == "anthropic"
        # 'default' effort is stored as ABSENT, the sentinel the spawn path
        # already reads as "no --effort flag".
        assert "effort" not in meta[conv]
    # Archived instance and another member's conv are untouched.
    assert meta["old-conv"]["model"] == "opus"
    assert meta["c3"]["model"] == "sonnet"


def test_engine_change_is_broadcast_per_conv(tmp_path: Path) -> None:
    """Every open cockpit tab learns about it without re-fetching: the sidecar
    write emits conv.meta_updated."""
    d = _Daemon(tmp_path)
    _member(d, "dev", client="claude-code", model="opus")
    d._conv_meta_set("c1", "custom", None, member="dev", model="opus")
    d._team_watch_engines(None)
    d.hub.events.clear()

    _edit(d, "dev", model="sonnet")

    updated = [e for e in d.hub.events if e.get("type") == "conv.meta_updated"]
    assert [e["conv"] for e in updated] == ["c1"]
    assert updated[0]["model"] == "sonnet"


def test_prompt_only_edit_leaves_a_hand_retuned_conv_alone(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    _member(d, "dev", client="claude-code", model="opus")
    d._conv_meta_set("c1", "custom", None, member="dev", model="haiku")
    d._team_watch_engines(None)

    _edit(d, "dev", title="Developer")

    assert _sidecar(d)["c1"]["model"] == "haiku"


def test_unchanged_engine_changes_nothing(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    _member(d, "dev", client="claude-code", model="opus")
    d._conv_meta_set("c1", "custom", None, member="dev", model="haiku")
    d._team_watch_engines(None)
    d.hub.events.clear()

    _edit(d, "dev", model="opus")

    assert _sidecar(d)["c1"]["model"] == "haiku"
    assert d.hub.events == []


def test_member_engine_normalises_like_the_dispatch_path(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    assert d._member_engine(
        {"client": "MUSE", "model": "auto", "effort": "Default"}
    ) == {
        "client": "muse",
        "provider": "anthropic",
        "model": "",
        "effort": "",
    }
    assert d._member_engine({"provider": "zai", "effort": "HIGH"})["provider"] == "zai"
    assert d._member_engine({"effort": "HIGH"})["effort"] == "high"


# ── 4: the coordinator conv, in every project ─────────────────────────


def test_backfill_binds_and_stamps_the_coordinator_conv(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    _member(
        d,
        "architect-master",
        kind="singleton",
        client="muse",
        model="muse-spark-1.3-contributor",
    )
    d._conv_meta_set(COORDINATOR_CONV, "custom", "A001")

    d._team_backfill_onboarding()

    entry = _sidecar(d)[COORDINATOR_CONV]
    assert entry["member"] == "architect-master"
    # The engine goes in too: /chat/snapshot is what the chat header reads, and
    # a bound-but-blank sidecar is exactly the "header says Auto while the card
    # says muse" the operator reported.
    assert entry["client"] == "muse"
    assert entry["model"] == "muse-spark-1.3-contributor"


def test_backfill_never_mints_a_coordinator_conv(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    _member(d, "architect-master", kind="singleton", client="muse")

    d._team_backfill_onboarding()

    assert not (d.paths.runtime / "conv_meta.json").exists()


def test_backfill_for_borrows_and_restores_the_project(tmp_path: Path) -> None:
    """DC-4 resolves every store through a request threadlocal, so acting on a
    project other than the caller's means borrowing it — and giving it back,
    or the request that triggered the lazy build would continue on the wrong
    project."""
    d = _Daemon(tmp_path)
    d._set_req_project("caller-project")
    d.borrowed.clear()

    d._team_backfill_for("other-project")

    assert d.borrowed == ["other-project", "caller-project"]
    assert d._req_local.project_id == "caller-project"


# ── 5: singleton race ─────────────────────────────────────────────────


def test_coordinator_conv_always_wins_the_singleton_race(tmp_path: Path) -> None:
    d = _Daemon(tmp_path)
    _member(d, "architect-master", kind="singleton", client="muse")
    d._conv_meta_set("architect-master", "custom", None, member="architect-master")
    d._conv_meta_set(COORDINATOR_CONV, "custom", "A001", member="architect-master")

    # The master chat dispatches fine even though a duplicate instance exists…
    assert (
        d._singleton_live_conv("architect-master", exclude_conv=COORDINATOR_CONV)
        is None
    )
    # …and the duplicate is the one that gets told about the collision.
    assert (
        d._singleton_live_conv("architect-master", exclude_conv="architect-master")
        == COORDINATOR_CONV
    )
