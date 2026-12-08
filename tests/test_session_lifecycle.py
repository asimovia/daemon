"""test_session_lifecycle.py — BT-10 / BT-11 (base-team).

BT-10: an Orchestrator started by an agent (`POST /roadmap/run` with
`from_conv`) is that agent's CHILD — it holds an open request, hangs under it
in the rail, reports `progress` per initiative without closing the request,
and its final report wakes the agent that started it. Every pass starts in an
empty conv.

BT-11: a delegated session (member `mb-*`, or that Orchestrator) closes once
it has answered its last request; the next brief opens a fresh one. The
operator's own convs never close themselves.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import STANDARD_TOOL, store_call  # noqa: E402
from convmeta import ConvMetaMixin  # noqa: E402
from coordination import CoordinationMixin  # noqa: E402
from coordwake import WakeMixin  # noqa: E402
from paths import Paths  # noqa: E402
from roadmapqueue import RUN_QUEUE_TEXT, RoadmapQueueMixin  # noqa: E402
from storesvc import store_init  # noqa: E402


class _Archive:
    def __init__(self) -> None:
        self.archived: Dict[str, str] = {}

    def is_archived(self, conv: str) -> bool:
        return conv in self.archived

    def archive(self, conv: str, by: str = "") -> Dict[str, Any]:
        self.archived[conv] = by
        return {"conv": conv, "by": by, "archived_at": "2026-09-28T00:00:00Z"}


class _Sessions:
    def __init__(self) -> None:
        self.live: set = set()
        self.pending: set = set()

    def has(self, conv: str) -> bool:
        return conv in self.live

    def list_active(self) -> List[str]:
        return sorted(self.live)

    def has_pending(self, conv: str) -> bool:
        return conv in self.pending


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


def _seed(root: Path) -> None:
    """Two programmed initiatives in project.db, written through the project tool."""
    tool = root / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(root, "test")
    for iid, status in (("i1", "active"), ("i2", "next")):
        store_call(
            root, "new", "initiatives", f"id={iid}", f"title={iid}", f"status={status}"
        )


class _Team:
    def exists(self, member: str) -> bool:
        return member in {"deployer", "developer", "a01"}


class _Fleet(CoordinationMixin, WakeMixin, ConvMetaMixin, RoadmapQueueMixin):
    def __init__(self, root: Path) -> None:
        _seed(root)
        self.paths = Paths(root)
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.cluster = SimpleNamespace(data={}, id="test")
        self.hub = _Hub()
        self.chat_archive = _Archive()
        self.chat_sessions = _Sessions()
        self.team_store = _Team()
        self.dispatched: List[Dict[str, Any]] = []
        self.ledger_at_dispatch: Dict[str, List[Dict[str, Any]]] = {}
        self.dispatch_code = 202

    def chat_dispatch(self, body: Dict[str, Any]):
        self.ledger_at_dispatch[body["conv"]] = self._delegation_requests(body["conv"])
        self.dispatched.append(body)
        if self.dispatch_code >= 400:
            return self.dispatch_code, {"error": "boom"}
        self._conv_meta_set(
            body["conv"],
            body.get("agent_type") or "custom",
            None,
            member=body.get("member"),
        )
        return 202, {"conv": body["conv"]}

    def _broadcast_conv_activity(self, conv: str, **_: Any) -> None:
        pass

    def _classify_subagent_final(self, preview: str, exit_code: Optional[int]) -> str:
        return "success"


def _finish(f: _Fleet, conv: str, report: Optional[Dict[str, Any]]) -> None:
    f.dispatched.clear()
    f._maybe_wake_parent_architect(
        child_conv=conv,
        child_agent_id=None,
        child_final_text="turn text",
        child_exit=0,
        child_report=report,
    )


def _woken(f: _Fleet) -> List[Dict[str, Any]]:
    return [d for d in f.dispatched if d.get("author") == "delegate-wake"]


def _architect(f: _Fleet) -> None:
    f._conv_meta_set("_onboarding_v1", "custom", "A001", member="a01", client="muse")


# ── BT-19 · one coordinator ─────────────────────────────────────────────


def test_run_hands_the_queue_to_the_architect(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _architect(f)
    code, res = f.roadmap_run_http({})
    assert code == 202 and res["conv"] == "_onboarding_v1"
    assert res["initiatives"] == ["i1", "i2"]
    body = f.dispatched[-1]
    assert body["conv"] == "_onboarding_v1" and body["text"] == RUN_QUEUE_TEXT
    assert not any(c.startswith("roadmap-architect-") for c in f._conv_meta_load())


def test_the_architect_calling_run_only_stages(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _architect(f)
    code, res = f.roadmap_run_http({"from_conv": "_onboarding_v1"})
    assert code == 200 and res["started"] is False
    assert f.dispatched == []
    assert f.roadmap_queue_ids() == ["i1", "i2"]


def test_idle_orchestrators_retire_and_their_workers_pass_to_the_architect(
    tmp_path: Path,
) -> None:
    f = _Fleet(tmp_path)
    _architect(f)
    orch = "roadmap-architect-9e756b"
    f._conv_meta_set(orch, "roadmap-architect", None)
    f._delegation_request_add(
        orch, {"id": "rq-old", "parent_conv": "_onboarding_v1", "chain": []}
    )
    r = _delegate(f, orch, "deployer")
    f.dispatched.clear()
    f._sweep_idle_delegated_sessions()
    assert f.chat_archive.archived[orch] == "auto-one-coordinator"
    assert f._delegation_requests(orch) == []
    (req,) = f._delegation_requests(r["conv"])
    assert req["parent_conv"] == "_onboarding_v1"
    assert req["inherited_from"] == orch and req["chain"] == []
    (wake,) = f.dispatched
    assert wake["conv"] == "_onboarding_v1" and "[inherited work]" in wake["text"]
    assert r["request_id"] in wake["text"]
    # Its report now wakes the Architect.
    _finish(f, r["conv"], {"outcome": "success"})
    assert [w["conv"] for w in _woken(f)] == ["_onboarding_v1"]


def test_a_live_orchestrator_finishes_before_it_retires(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _architect(f)
    f._conv_meta_set("roadmap-architect-x", "roadmap-architect", None)
    f.chat_sessions.live.add("roadmap-architect-x")
    f._sweep_idle_delegated_sessions()
    assert f.chat_archive.archived == {}


# ── BT-11 · member sessions close when done ─────────────────────────────


def _delegate(f: _Fleet, parent: str, member: str = "deployer") -> Dict[str, Any]:
    code, r = f.chat_delegate(
        {"parent_conv": parent, "member": member, "brief": "ship"}
    )
    assert code == 202, r
    return r


def test_a_session_closes_after_its_last_request_and_the_next_is_fresh(
    tmp_path: Path,
) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="developer")
    r1 = _delegate(f, "a")
    assert r1["conv"] == "mb-deployer"
    _finish(f, "mb-deployer", {"outcome": "success"})
    assert [w["conv"] for w in _woken(f)] == ["a"]  # the wake went out first
    assert f._close_session_if_done("mb-deployer") is True
    assert f.chat_archive.archived["mb-deployer"] == "auto-member-idle"
    assert f._member_session_conv("deployer") is None
    r2 = _delegate(f, "a")
    assert r2["reused"] is False
    assert r2["conv"].startswith("mb-deployer-")


def test_a_session_with_briefs_left_stays_open(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="developer")
    f._conv_meta_set("b", "custom", None, member="developer")
    r1 = _delegate(f, "a")
    _delegate(f, "b")
    _finish(f, "mb-deployer", {"outcome": "success", "for": [r1["request_id"]]})
    assert f._close_session_if_done("mb-deployer") is False


def test_a_session_with_a_merged_follow_up_stays_open(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="developer")
    _delegate(f, "a")
    _finish(f, "mb-deployer", {"outcome": "success"})
    f.chat_sessions.pending.add("mb-deployer")
    assert f._close_session_if_done("mb-deployer") is False


def test_a_member_waiting_on_its_own_child_holds_its_request(tmp_path: Path) -> None:
    """developer delegates to deployer and ends its turn to wait: that turn
    answered nothing, so its own parent must not be told `no-report`."""
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    dev = _delegate(f, "a", "developer")["conv"]
    _delegate(f, dev, "deployer")
    _finish(f, dev, None)
    assert _woken(f) == []
    assert len(f._delegation_requests(dev)) == 1


def test_operator_convs_are_never_closed(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    # The operator's own deployer tab receives a brief (single-session
    # members route into the session they already have).
    f._conv_meta_set("my-deploy-tab", "custom", None, member="deployer")
    f._conv_meta_set("a", "custom", None, member="a01")
    r = _delegate(f, "a", "deployer")
    assert r["conv"] == "my-deploy-tab"
    _finish(f, "my-deploy-tab", {"outcome": "success"})
    assert f._close_session_if_done("my-deploy-tab") is False
    assert f._close_session_if_done("_onboarding_v1") is False
    f._conv_meta_set("_onboarding_v1", "custom", None, member="a01")
    assert f._sweep_idle_delegated_sessions() == 0
    assert f.chat_archive.archived == {}


def test_the_sweep_closes_idle_sessions_only(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("mb-deployer", "custom", None, member="deployer")  # idle, legacy
    f._conv_meta_set("mb-tester", "custom", None, member="tester")  # mid-turn
    f.chat_sessions.live.add("mb-tester")
    f._conv_meta_set("a", "custom", None, member="a01")
    _delegate(f, "a", "developer")  # holds a request
    assert f._sweep_idle_delegated_sessions() == 1
    assert list(f.chat_archive.archived) == ["mb-deployer"]


def test_a_brief_racing_the_close_moves_to_a_fresh_session(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="developer")
    _delegate(f, "a")
    _finish(f, "mb-deployer", {"outcome": "success"})
    # The lookup still sees the old session (the close lands right after it).
    real = f._close_session_if_done
    f._member_session_conv = lambda member: (real("mb-deployer"), "mb-deployer")[1]  # type: ignore[assignment]
    r = _delegate(f, "a")
    assert f.chat_archive.is_archived("mb-deployer")
    assert r["conv"].startswith("mb-deployer-") and r["reused"] is False
    assert f._delegation_requests("mb-deployer") == []
    assert len(f._delegation_requests(r["conv"])) == 1
    assert f.dispatched[-1]["conv"] == r["conv"]


# ── the words the agents are given ──────────────────────────────────────


def _briefing(tmp_path: Path, conv: str, meta: Dict[str, Any]):
    import json

    from prompts import BriefingPipeline

    paths = Paths(tmp_path)
    paths.runtime.mkdir(parents=True, exist_ok=True)
    (paths.runtime / "conv_meta.json").write_text(json.dumps({conv: meta}))
    return BriefingPipeline(
        paths=paths,
        cluster=None,
        identity="me",
        conv=conv,
        user_text="go",
        daemon_port=5573,
    )


def test_the_architect_runs_the_queue_itself(tmp_path: Path) -> None:
    text = _briefing(
        tmp_path, "_onboarding_v1", {"member": "a01"}
    )._section_run_to_completion()
    assert "## Running the queue" in text and "only coordinator" in text
    assert "in parallel" in text and "Orchestrator" not in text


def test_a_worker_is_not_told_to_run_the_queue(tmp_path: Path) -> None:
    b = _briefing(
        tmp_path,
        "mb-developer-1a2b",
        {"member": "developer", "open_requests": [{"id": "rq-1", "parent_conv": "a"}]},
    )
    assert b._section_run_to_completion() == ""


def test_a_success_report_without_a_sha_is_not_a_no_commit_failure(
    tmp_path: Path,
) -> None:
    """BT-3 says commits are git-manager's job, so `commit: null` with
    status success is normal — acme 20:45 counted it as fail #1."""
    f = _Fleet(tmp_path)
    f._classify_subagent_final = lambda preview, exit_code: "no-commit"  # type: ignore[method-assign]
    f._roadmap_pass_complete = lambda: False  # type: ignore[attr-defined]
    f._bump_task_failure = lambda task_id: 1  # type: ignore[attr-defined]
    f._conv_meta_set("roadmap-architect-1", "roadmap-architect", None)
    f._conv_meta_set(
        "w", "custom", None, parent_conv="roadmap-architect-1", task_id="MRK2"
    )
    f._maybe_wake_parent_architect(
        child_conv="w",
        child_agent_id=None,
        child_final_text="done, left in the tree for git-manager",
        child_exit=0,
        child_report={"status": "success", "commit": None},
    )
    (wake,) = [d for d in f.dispatched if d.get("author") == "architect-wake"]
    assert "VERDICT: ✓ success" in wake["text"] and "no-commit" not in wake["text"]


def test_the_architect_conv_is_the_coordinator(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    assert f._architect_conv() == "_onboarding_v1"  # default, even before it exists
    f._conv_meta_set("arch-2", "custom", None, member="a01")
    assert f._architect_conv() == "arch-2"
    _architect(f)
    assert f._architect_conv() == "_onboarding_v1"
