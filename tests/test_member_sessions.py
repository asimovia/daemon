"""test_member_sessions.py — HD-12: a team member is one session, not one per errand.

Before this, every `/chat/delegate` minted `dg-<member>-<hex>`. Five agents
that each needed a deploy produced five deployer convs, which meant five
deploys of the same tree at the same time and a rail nobody could read.

A real team does the opposite: you hand the work to the deployer — the one
that already exists, busy or not — and it decides that three frontend
changes are one deploy. These tests are that behaviour: the routing, the
ledger of who is waiting, and the fan-out of one report to all of them.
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


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = root / ".runtime"
        self.runtime.mkdir(parents=True, exist_ok=True)


class _Archive:
    def __init__(self) -> None:
        self.archived: set = set()

    def is_archived(self, conv: str) -> bool:
        return conv in self.archived


class _Team:
    def __init__(self, members: List[str]) -> None:
        self.members = set(members)

    def exists(self, member: str) -> bool:
        return member in self.members


class _Fleet(CoordinationMixin, WakeMixin, ConvMetaMixin):
    def __init__(
        self, root: Path, cluster_data: Optional[Dict[str, Any]] = None
    ) -> None:
        self.paths = _Paths(root)
        self.cluster = SimpleNamespace(data=cluster_data or {}, id="test")
        self.hub = None
        self.chat_archive = _Archive()
        self.team_store = _Team(["deployer", "tester", "api-developer", "developer"])
        self.dispatched: List[Dict[str, Any]] = []
        self.dispatch_code = 202

    def chat_dispatch(self, body: Dict[str, Any]):
        self.dispatched.append(body)
        if self.dispatch_code >= 400:
            return self.dispatch_code, {"error": "boom"}
        # A real dispatch writes the sidecar; mirror the part we rely on.
        self._conv_meta_set(body["conv"], "custom", None, member=body.get("member"))
        return 202, {"conv": body["conv"]}

    def _broadcast_conv_activity(self, conv: str, **_: Any) -> None:
        pass

    # The wake path reads these off the parent's sidecar.
    def _classify_subagent_final(self, preview: str, exit_code: Optional[int]) -> str:
        return "success"


def _agent(f: _Fleet, conv: str, member: str = "developer", **kw: Any) -> str:
    f._conv_meta_set(conv, "custom", None, member=member, **kw)
    return conv


def _delegate(f: _Fleet, parent: str, member: str, brief: str = "do the thing"):
    return f.chat_delegate({"parent_conv": parent, "member": member, "brief": brief})


# ── routing ────────────────────────────────────────────────────────────


def test_two_agents_delegating_reach_the_same_session(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _agent(f, "a", "developer")
    _agent(f, "b", "ui-developer")

    _, r1 = _delegate(f, "a", "deployer", "deploy the api")
    _, r2 = _delegate(f, "b", "deployer", "deploy the frontend")

    assert r1["conv"] == r2["conv"] == "mb-deployer"
    assert r1["reused"] is False and r2["reused"] is True
    assert r1["request_id"] != r2["request_id"]
    assert r2["open_requests"] == 2


def test_the_second_brief_shows_the_batch_to_the_member(tmp_path: Path) -> None:
    """A session that cannot see the other briefs cannot merge them, which
    is the entire reason for sharing the session."""
    f = _Fleet(tmp_path)
    _agent(f, "a")
    _agent(f, "b")
    _delegate(f, "a", "deployer", "deploy the api")
    _, r2 = _delegate(f, "b", "deployer", "deploy the frontend")

    second = f.dispatched[-1]["text"]
    assert "already holding 1 other open request" in second
    assert "deploy the api" in second
    assert r2["request_id"] in second


def test_an_archived_session_is_not_reused(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _agent(f, "a")
    _, r1 = _delegate(f, "a", "deployer")
    f.chat_archive.archived.add(r1["conv"])
    f._delegation_requests_close(r1["conv"], None)

    _, r2 = _delegate(f, "a", "deployer")
    assert r2["reused"] is False
    # …and it must NOT be the archived conv id: dispatching there would
    # resurrect a thread the operator closed.
    assert r2["conv"] != r1["conv"]
    assert r2["conv"].startswith("mb-deployer-")


def test_a_refused_dispatch_leaves_no_ghost_request(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _agent(f, "a")
    f.dispatch_code = 503
    code, _ = _delegate(f, "a", "deployer")
    assert code == 503
    assert f._delegation_requests("mb-deployer") == []


# ── the ledger ─────────────────────────────────────────────────────────


def test_the_ledger_records_who_is_waiting_and_for_what(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _agent(f, "a", "developer", initiative_id="inv", task_id="T1")
    _delegate(f, "a", "deployer", "ship it")

    (req,) = f._delegation_requests("mb-deployer")
    assert req["parent_conv"] == "a"
    assert req["parent_label"] == "developer@a"
    assert req["task_id"] == "T1" and req["initiative_id"] == "inv"
    assert req["chain"] == ["a"]


def test_the_ledger_is_capped_and_drops_the_oldest(tmp_path: Path) -> None:
    f = _Fleet(tmp_path, {"architect": {"wave_cap": 99}})
    for i in range(f.MAX_OPEN_REQUESTS + 2):
        _agent(f, f"p{i}")
        _delegate(f, f"p{i}", "deployer", f"brief {i}")
    reqs = f._delegation_requests("mb-deployer")
    assert len(reqs) == f.MAX_OPEN_REQUESTS
    assert reqs[-1]["brief"] == f"brief {f.MAX_OPEN_REQUESTS + 1}"


# ── one report, many parents ───────────────────────────────────────────


def _finish(f: _Fleet, conv: str, report: Optional[Dict[str, Any]]) -> None:
    f.dispatched.clear()
    f._maybe_wake_parent_architect(
        child_conv=conv,
        child_agent_id=None,
        child_final_text="done",
        child_exit=0,
        child_report=report,
    )


def _woken(f: _Fleet) -> List[str]:
    return [d["conv"] for d in f.dispatched if d.get("author") == "delegate-wake"]


def test_one_report_wakes_every_agent_that_was_waiting(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _agent(f, "a")
    _agent(f, "b")
    _delegate(f, "a", "deployer", "deploy the api")
    _delegate(f, "b", "deployer", "deploy the frontend")

    _finish(f, "mb-deployer", {"outcome": "success", "commit": "abc123"})

    assert sorted(_woken(f)) == ["a", "b"]
    assert f._delegation_requests("mb-deployer") == []


def test_a_report_can_close_a_subset_and_leave_the_rest_open(tmp_path: Path) -> None:
    """The deployer that shipped the two frontend briefs together is not
    saying anything about the API one still sitting in its batch."""
    f = _Fleet(tmp_path)
    _agent(f, "a")
    _agent(f, "b")
    _, r1 = _delegate(f, "a", "deployer", "deploy the frontend")
    _, r2 = _delegate(f, "b", "deployer", "deploy the api")

    _finish(f, "mb-deployer", {"outcome": "success", "for": [r1["request_id"]]})

    assert _woken(f) == ["a"]
    (left,) = f._delegation_requests("mb-deployer")
    assert left["id"] == r2["request_id"]


def test_the_wake_names_the_request_it_answers(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _agent(f, "a")
    _, r = _delegate(f, "a", "deployer")
    _finish(f, "mb-deployer", {"outcome": "success"})
    assert r["request_id"] in f.dispatched[-1]["text"]


def test_a_report_naming_unknown_ids_still_frees_everyone(tmp_path: Path) -> None:
    """A typo in `for` must not strand agents waiting forever."""
    f = _Fleet(tmp_path)
    _agent(f, "a")
    _delegate(f, "a", "deployer")
    _finish(f, "mb-deployer", {"outcome": "success", "for": ["rq-nope"]})
    assert _woken(f) == ["a"]
    assert f._delegation_requests("mb-deployer") == []


def test_a_conv_with_no_ledger_still_uses_the_legacy_parent(tmp_path: Path) -> None:
    """Convs created before HD-12 have parent_conv and no ledger."""
    f = _Fleet(tmp_path)
    _agent(f, "a")
    f._conv_meta_set("dg-old", "custom", None, parent_conv="a", depth=1)
    _finish(f, "dg-old", {"outcome": "success"})
    assert _woken(f) == ["a"]


# ── guards, on the request's lineage ───────────────────────────────────


def test_delegating_back_up_your_own_chain_is_refused(tmp_path: Path) -> None:
    """The operator's own `deployer` tab IS the deployer (a single-session
    member) — so a developer asked by that tab cannot hand a deploy back to
    it. Both would sit waiting for the other."""
    f = _Fleet(tmp_path)
    _agent(f, "a", "deployer")
    _, dev = _delegate(f, "a", "developer", "fix it")  # a → mb-developer-<hex>

    code, body = _delegate(f, dev["conv"], "deployer", "deploy it")

    assert code == 409 and body["error"] == "delegation-cycle"
    assert body["conv"] == "a"
    assert body["chain"] == ["a", dev["conv"]]


def test_per_brief_members_work_in_parallel_sessions(tmp_path: Path) -> None:
    """BT-19 — acme ran 13 tasks in series through ONE developer session.
    A per-brief member (the default) opens a session per brief; the fan-out
    cap bounds how many."""
    f = _Fleet(tmp_path, {"architect": {"wave_cap": 2}})
    _agent(f, "a", "a01")
    _, r1 = _delegate(f, "a", "developer", "ONB1")
    _, r2 = _delegate(f, "a", "developer", "DASH3")
    assert r1["conv"] != r2["conv"]
    assert r1["conv"].startswith("mb-developer-") and r2["conv"].startswith(
        "mb-developer-"
    )
    assert r1["reused"] is False and r2["reused"] is False
    code, body = _delegate(f, "a", "developer", "MRK2")
    assert code == 429 and body["error"] == "delegation-fan-out"


def test_the_card_decides_the_session_mode() -> None:
    from team import member_sessions_mode

    assert member_sessions_mode("deployer", {}) == "single"
    assert member_sessions_mode("git-manager", {}) == "single"
    assert member_sessions_mode("developer", {}) == "per-brief"
    assert member_sessions_mode("developer", {"sessions": "single"}) == "single"
    assert member_sessions_mode("deployer", {"sessions": "per-brief"}) == "per-brief"


def test_a_member_with_no_session_yet_is_a_fine_target(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    _agent(f, "a", "developer")
    _delegate(f, "a", "deployer", "deploy")
    code, r = _delegate(f, "mb-deployer", "tester", "verify the deploy")
    assert code == 202 and r["conv"].startswith("mb-tester") and r["depth"] == 2


def test_depth_is_the_length_of_the_request_chain(tmp_path: Path) -> None:
    f = _Fleet(tmp_path, {"delegation": {"max_depth": 2}})
    _agent(f, "a")
    code, r1 = _delegate(f, "a", "deployer")
    assert code == 202 and r1["depth"] == 1
    code, body = _delegate(f, "mb-deployer", "tester")
    assert code == 409 and body["error"] == "delegation-max-depth"


def test_fan_out_counts_sessions_not_briefs(tmp_path: Path) -> None:
    """Two briefs to the SAME member are one collaboration, not two."""
    f = _Fleet(tmp_path, {"architect": {"wave_cap": 1}})
    _agent(f, "a")
    assert _delegate(f, "a", "deployer", "one")[0] == 202
    assert _delegate(f, "a", "deployer", "two")[0] == 202
    code, body = _delegate(f, "a", "tester", "and verify")
    assert code == 429 and body["error"] == "delegation-fan-out"
