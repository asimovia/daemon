"""test_amend.py — BT-13: a change from the operator reaches work in flight.

acme, 2026-09-28: the Orchestrator handed #SEL1 to the developer as "20
clubs"; a minute later the operator told the Architect "LaLiga only, 42
clubs". Nothing could reach the developer. `POST /chat/amend` records the
change on the open request and delivers it to the child, which passes it
down; merged operator messages are labelled so none is buried.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat import ChatSessions  # noqa: E402
from paths import Paths  # noqa: E402
from prompts import BriefingPipeline  # noqa: E402
from test_session_lifecycle import _Fleet, _finish  # noqa: E402


def _delegate(f: _Fleet, parent: str, member: str, brief: str) -> Dict[str, Any]:
    code, r = f.chat_delegate({"parent_conv": parent, "member": member, "brief": brief})
    assert code == 202, r
    return r


def _amend(f: _Fleet, **body: Any):
    f.dispatched.clear()
    return f.chat_amend(body)


def test_amend_records_and_delivers_to_every_open_request(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    r1 = _delegate(f, "a", "developer", "load 20 Primera clubs")
    r2 = _delegate(f, "a", "deployer", "deploy the seed")
    code, res = _amend(f, parent_conv="a", text="LaLiga only: 42 clubs")
    assert code == 200
    assert sorted((x["conv"], x["request_id"]) for x in res["amended"]) == sorted(
        [(r1["conv"], r1["request_id"]), ("mb-deployer", r2["request_id"])]
    )
    (req,) = f._delegation_requests(r1["conv"])
    assert req["amendments"][0]["text"] == "LaLiga only: 42 clubs"
    assert req["amendments"][0]["at"]
    msg = next(d for d in f.dispatched if d["conv"] == r1["conv"])
    assert msg["text"].startswith(
        f"[amendment from `a01@a` · request `{r1['request_id']}`]\n\nLaLiga only: 42 clubs"
    )
    assert "amendment wins" in msg["text"] and "/chat/amend" in msg["text"]
    assert msg["author"] == "amend:a" and msg["member"] == "developer"


def test_amend_can_target_one_request(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    r1 = _delegate(f, "a", "developer", "one")
    _delegate(f, "a", "deployer", "two")
    code, res = _amend(f, parent_conv="a", text="x", request_id=r1["request_id"])
    assert code == 200 and [x["conv"] for x in res["amended"]] == [r1["conv"]]
    assert "amendments" not in f._delegation_requests("mb-deployer")[0]


def test_amend_errors(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    assert _amend(f, parent_conv="ghost", text="x")[0] == 404
    f._conv_meta_set("a", "custom", None, member="a01")
    code, res = _amend(f, parent_conv="a", text="x")
    assert code == 409 and res["error"] == "no-open-requests"
    assert _amend(f, parent_conv="a")[0] == 400


def test_amend_cascades_one_level_at_a_time(tmp_path: Path) -> None:
    """a01 amends the developer; the developer amends the deployer it had
    already handed the seed to — same endpoint at each level."""
    f = _Fleet(tmp_path)
    f._conv_meta_set("_onboarding_v1", "custom", None, member="a01")
    dev = _delegate(f, "_onboarding_v1", "developer", "#SEL1: 20 Primera clubs")
    dep = _delegate(f, dev["conv"], "deployer", "deploy the 20-club seed")
    code, res = _amend(f, parent_conv="_onboarding_v1", text="LaLiga only, 42 clubs")
    assert res["amended"] == [{"conv": dev["conv"], "request_id": dev["request_id"]}]
    code, res = _amend(f, parent_conv=dev["conv"], text="deploy the 42-club seed")
    assert res["amended"] == [{"conv": "mb-deployer", "request_id": dep["request_id"]}]


def test_an_amendment_queued_for_a_request_that_closes_is_never_delivered(
    tmp_path: Path,
) -> None:
    """acme 20:45 — two amendments queued behind mb-developer's running turn
    were delivered AFTER that turn closed the request: an "echo" turn that
    also reported (bogus) to the Orchestrator."""
    f = _Fleet(tmp_path)
    f.chat_sessions = ChatSessions()
    f._conv_meta_set("a", "custom", None, member="a01")
    r = _delegate(f, "a", "deployer", "ship ONB1")
    f.chat_sessions._s["mb-deployer"] = {
        "runner": object(),
        "pending": [],
        "cancelled": False,
    }
    f.chat_sessions.queue(
        "mb-deployer",
        f"[amendment from `a01@a` · request `{r['request_id']}`]\n\nfullscreen",
        author="amend:a",
    )
    f.chat_sessions.queue("mb-deployer", "operator: also check logs", author="operator")
    _finish(f, "mb-deployer", {"outcome": "success", "for": [r["request_id"]]})
    (left,) = f.chat_sessions._s["mb-deployer"]["pending"]
    assert left == "operator: also check logs"


def test_the_batch_view_shows_amendments(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    f._conv_meta_set("b", "custom", None, member="a01")
    _delegate(f, "a", "deployer", "load 20 clubs")
    _amend(f, parent_conv="a", text="42 LaLiga clubs")
    _delegate(f, "b", "deployer", "something else")
    batch = f.dispatched[-1]["text"]
    assert (
        "load 20 clubs" in batch and "AMENDED" in batch and "42 LaLiga clubs" in batch
    )


def _briefing(
    root: Path, conv: str, meta_all: Dict[str, Any], **kw: Any
) -> BriefingPipeline:
    paths = Paths(root)
    paths.runtime.mkdir(parents=True, exist_ok=True)
    (paths.runtime / "conv_meta.json").write_text(json.dumps(meta_all))
    b = BriefingPipeline(
        paths=paths,
        cluster=None,
        identity="me",
        conv=conv,
        user_text="go",
        daemon_port=5573,
    )
    for k, v in kw.items():
        setattr(b, k, v)
    return b


REQ = {
    "id": "rq-abc",
    "parent_conv": "_onboarding_v1",
    "parent_label": "a01@_onboarding_v1",
    "brief": "Run the execution queue to the end: sel",
    "initiatives": ["sel"],
    "chain": [],
    "at": "2026-09-28T14:10:00Z",
    "amendments": [{"at": "2026-09-28T14:18:00Z", "text": "LaLiga only, 42 clubs"}],
}


def test_the_architect_sees_its_in_flight_work_and_the_check_rule(
    tmp_path: Path,
) -> None:
    meta = {
        "_onboarding_v1": {"member": "a01"},
        "roadmap-architect-9e7": {
            "agent_type": "roadmap-architect",
            "open_requests": [REQ],
        },
    }
    text = _briefing(tmp_path, "_onboarding_v1", meta)._section_in_flight()
    assert "`rq-abc` → `roadmap-architect-9e7`" in text
    assert "LaLiga only, 42 clubs" in text
    assert "Message 1/N" in text and "`amend` that request FIRST" in text
    assert "update the task file" in text


def test_a_conv_with_nothing_in_flight_gets_no_section(tmp_path: Path) -> None:
    b = _briefing(tmp_path, "_onboarding_v1", {"_onboarding_v1": {"member": "a01"}})
    assert b._section_in_flight() == ""


def test_the_member_briefing_lists_its_requests_with_amendments(tmp_path: Path) -> None:
    req = dict(REQ, parent_conv="a", parent_label="a01@a", brief="load 20 clubs")
    meta = {"mb-developer": {"member": "developer", "open_requests": [req]}}
    duties = _briefing(tmp_path, "mb-developer", meta)._child_duties()
    assert "### Requests you are holding" in duties
    assert (
        "load 20 clubs" in duties
        and "AMENDED" in duties
        and "overrides the brief" in duties
    )


def test_merged_messages_are_labelled_one_by_one() -> None:
    cs = ChatSessions()

    class _R:
        pass

    cs._s["c"] = {"runner": _R(), "pending": [], "cancelled": False}
    cs.queue("c", "limit it to LaLiga, 42 clubs", author="operator")
    assert cs._s["c"]["pending"] == ["limit it to LaLiga, 42 clubs"]
    cs.queue("c", "and add the crests", author="operator")
    cs.queue("c", "[delegate-wake] …", author="delegate-wake")
    (merged,) = cs._s["c"]["pending"]
    assert "3 messages arrived" in merged and "Each one is a requirement" in merged
    assert (
        "### Message 1/3 — from the operator\n\nlimit it to LaLiga, 42 clubs" in merged
    )
    assert "### Message 2/3 — from the operator\n\nand add the crests" in merged
    assert "### Message 3/3 — from a wake from the daemon" in merged
    snap = cs.turn_snapshot("c")
    assert len(snap["queue"]) == 1  # the cockpit still sees one queued turn


def test_cockpit_messages_are_labelled_as_the_operator() -> None:
    """OPLBL — the cockpit sends author "architect" (the Architect IDE):
    that is the operator, not an agent named `architect`."""
    out = ChatSessions._render_merged([("architect", "uno"), ("delegate-wake", "dos")])
    assert "Message 1/2 — from the operator" in out
    assert "Message 2/2 — from a wake from the daemon" in out
    assert "`architect`" not in out
