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

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from convmeta import ConvMetaMixin  # noqa: E402
from coordination import CoordinationMixin  # noqa: E402
from coordwake import WakeMixin  # noqa: E402
from paths import Paths  # noqa: E402
from roadmapqueue import ORCHESTRATOR_BOOTSTRAP, RoadmapQueueMixin  # noqa: E402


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


class _State:
    def state(self) -> Dict[str, Any]:
        return {
            "initiatives": [
                {"id": "i1", "status": "active"},
                {"id": "i2", "status": "next"},
            ]
        }


class _Team:
    def exists(self, member: str) -> bool:
        return member in {"deployer", "developer", "a01"}


class _Fleet(CoordinationMixin, WakeMixin, ConvMetaMixin, RoadmapQueueMixin):
    def __init__(self, root: Path) -> None:
        self.paths = Paths(root)
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.cluster = SimpleNamespace(data={}, id="test")
        self.hub = _Hub()
        self.chat_archive = _Archive()
        self.chat_sessions = _Sessions()
        self.state_manager = _State()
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


def _start_pass(f: _Fleet) -> Dict[str, Any]:
    _architect(f)
    code, res = f.roadmap_run_http({"from_conv": "_onboarding_v1"})
    assert code == 202, res
    return res


# ── BT-10 · the Orchestrator is the Architect's child ───────────────────


def test_run_registers_a_request_before_the_first_turn(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    res = _start_pass(f)
    conv, rid = res["conv"], res["request_id"]
    assert rid.startswith("rq-") and res["parent_conv"] == "_onboarding_v1"
    # Already in the ledger when the first turn was dispatched.
    (req,) = f.ledger_at_dispatch[conv]
    assert req["id"] == rid
    assert req["parent_conv"] == "_onboarding_v1"
    assert req["parent_label"] == "a01@_onboarding_v1"
    assert req["initiatives"] == ["i1", "i2"]
    assert "i1" in req["brief"] and req["at"]
    # The bootstrap names the request and the report duty.
    text = f.dispatched[-1]["text"]
    assert text.startswith(ORCHESTRATOR_BOOTSTRAP)
    assert rid in text and '"status":"progress"' in text
    # …and the rail sees it as the Architect's child.
    assert f._open_request_targets("_onboarding_v1") == [conv]


def test_a_refused_start_leaves_no_ghost_request(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _architect(f)
    f.dispatch_code = 503
    code, res = f.roadmap_run_http({"from_conv": "_onboarding_v1"})
    assert code == 503
    assert f._delegation_requests(res["conv"]) == []


def test_without_from_conv_there_is_no_parent(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    code, res = f.roadmap_run_http({})
    assert code == 202 and "request_id" not in res
    assert f.dispatched[-1]["text"] == ORCHESTRATOR_BOOTSTRAP


def test_an_orchestrator_waiting_on_workers_is_still_running(tmp_path: Path) -> None:
    """Between turns the pass is idle but not over — a second run must not
    archive the conv its workers are about to report to."""
    f = _Fleet(tmp_path)
    res = _start_pass(f)
    f._conv_meta_set("work-a", "custom", None, parent_conv=res["conv"])
    f.chat_sessions.live.add("work-a")
    code, again = f.roadmap_run_http({"from_conv": "_onboarding_v1"})
    assert code == 200 and again["already_running"] is True
    assert again["conv"] == res["conv"]
    assert res["conv"] not in f.chat_archive.archived


def test_a_new_pass_archives_the_idle_one_and_closes_its_ledger(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    first = _start_pass(f)
    second = _start_pass(f)
    assert second["conv"] != first["conv"]
    assert f.chat_archive.archived[first["conv"]] == "auto-new-pass"
    assert f._delegation_requests(first["conv"]) == []
    assert any(
        e.get("type") == "conv.archived" and e.get("conv") == first["conv"]
        for e in f.hub.events
    )


def test_progress_wakes_the_parent_without_closing(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    res = _start_pass(f)
    _finish(
        f,
        res["conv"],
        {
            "status": "progress",
            "summary": "i1 closed; i2 next",
            "for": [res["request_id"]],
        },
    )
    (wake,) = _woken(f)
    assert wake["conv"] == "_onboarding_v1"
    assert "progress update" in wake["text"]
    assert "i1 closed; i2 next" in wake["text"]
    assert "no-report" not in wake["text"] and "failed" not in wake["text"]
    assert [r["id"] for r in f._delegation_requests(res["conv"])] == [res["request_id"]]
    # Still holding its request → it does not close itself.
    assert f._close_session_if_done(res["conv"]) is False


def test_a_turn_without_report_holds_the_orchestrators_request(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    res = _start_pass(f)
    _finish(f, res["conv"], None)
    assert _woken(f) == []
    assert len(f._delegation_requests(res["conv"])) == 1


def test_the_final_report_wakes_the_architect_and_closes_the_pass(
    tmp_path: Path,
) -> None:
    f = _Fleet(tmp_path)
    res = _start_pass(f)
    _finish(
        f,
        res["conv"],
        {"status": "done", "summary": "all shipped", "for": [res["request_id"]]},
    )
    (wake,) = _woken(f)
    assert wake["conv"] == "_onboarding_v1" and "success" in wake["text"]
    assert f._delegation_requests(res["conv"]) == []
    assert f._close_session_if_done(res["conv"]) is True
    assert f.chat_archive.archived[res["conv"]] == "auto-member-idle"


def test_an_operator_started_orchestrator_is_never_auto_closed(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _, res = f.roadmap_run_http({})
    assert f._close_session_if_done(res["conv"]) is False
    assert f._sweep_idle_delegated_sessions() == 0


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
    _delegate(f, "a", "developer")
    _delegate(f, "mb-developer", "deployer")
    _finish(f, "mb-developer", None)
    assert _woken(f) == []
    assert len(f._delegation_requests("mb-developer")) == 1


def test_operator_convs_are_never_closed(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    # The operator's own developer tab receives a brief (it IS the member).
    f._conv_meta_set("my-dev-tab", "custom", None, member="developer")
    f._conv_meta_set("a", "custom", None, member="a01")
    r = _delegate(f, "a", "developer")
    assert r["conv"] == "my-dev-tab"
    _finish(f, "my-dev-tab", {"outcome": "success"})
    assert f._close_session_if_done("my-dev-tab") is False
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


def test_the_architect_relays_reports_instead_of_promising_a_notice(
    tmp_path: Path,
) -> None:
    text = _briefing(
        tmp_path, "_onboarding_v1", {"member": "a01"}
    )._section_run_to_completion()
    assert "never tell the operator" in text
    assert "ONE sentence" in text and "progress update" in text


def test_a_delegated_orchestrator_gets_the_pass_report_duty(tmp_path: Path) -> None:
    b = _briefing(
        tmp_path,
        "roadmap-architect-abc",
        {
            "agent_type": "roadmap-architect",
            "open_requests": [
                {"id": "rq-1", "parent_conv": "_onboarding_v1", "chain": []}
            ],
        },
    )
    b.agent_type = "roadmap-architect"
    duties = b._child_duties()
    assert '"progress"' in duties and "per-child" in duties
    assert "Omit it and the daemon assumes" not in duties
