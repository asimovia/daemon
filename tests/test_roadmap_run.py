"""test_roadmap_run.py — RUN-1: any agent can hand the plan to the Orchestrator.

acme, 2026-09-27: the operator told the Architect "run it end to end, don't
stop"; it did one long turn and waited, because only the cockpit's Run queue
button could start the queue runner. `POST /roadmap/run` stages the queue and
starts (or leaves running) the Orchestrator; the operator's own agent is told
how in its briefing, and nobody else is.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from convmeta import ConvMetaMixin  # noqa: E402
from paths import Paths  # noqa: E402
from prompts import BriefingPipeline  # noqa: E402
from roadmapqueue import ORCHESTRATOR_BOOTSTRAP, RoadmapQueueMixin  # noqa: E402


class _Hub:
    def broadcast(self, _ev: Dict[str, Any]) -> None:
        pass


class _State:
    def __init__(self, inits: List[Dict[str, Any]]) -> None:
        self.inits = inits

    def state(self) -> Dict[str, Any]:
        return {"initiatives": self.inits}


class _Sessions:
    def __init__(self) -> None:
        self.live: set = set()

    def has(self, conv: str) -> bool:
        return conv in self.live


class _Archive:
    def __init__(self) -> None:
        self.archived: Dict[str, str] = {}

    def is_archived(self, conv: str) -> bool:
        return conv in self.archived

    def archive(self, conv: str, by: str = "") -> Dict[str, Any]:
        self.archived[conv] = by
        return {"conv": conv, "by": by, "archived_at": "2026-09-28T00:00:00Z"}


class _Svc(ConvMetaMixin, RoadmapQueueMixin):
    def __init__(self, root: Path, inits: List[Dict[str, Any]]) -> None:
        self.paths = Paths(root)
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.hub = _Hub()
        self.state_manager = _State(inits)
        self.chat_sessions = _Sessions()
        self.chat_archive = _Archive()
        self.dispatched: List[Dict[str, Any]] = []

    def chat_dispatch(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        self.dispatched.append(body)
        self._conv_meta_set(body["conv"], "roadmap-architect", None)
        return 202, {"conv": body["conv"]}


INITS = [
    {"id": "i1", "status": "active"},
    {"id": "i2", "status": "backlog"},
    {"id": "i3", "status": "next"},
    {"id": "i4", "status": "done"},
]


def test_run_stages_what_is_programmed_and_starts_the_orchestrator(
    tmp_path: Path,
) -> None:
    svc = _Svc(tmp_path, INITS)
    svc._conv_meta_set(
        "_onboarding_v1", "custom", "A001", client="muse", model="muse-spark-1.3"
    )
    code, res = svc.roadmap_run_http({"from_conv": "_onboarding_v1"})
    assert code == 202 and res["started"] is True
    assert res["initiatives"] == ["i1", "i3"]  # active + next, roadmap order
    body = svc.dispatched[-1]
    assert body["conv"].startswith("roadmap-architect-")
    assert body["agent_type"] == "roadmap-architect"
    assert body["text"].startswith(ORCHESTRATOR_BOOTSTRAP)
    # It runs on the caller's engine, pinned.
    assert body["client"] == "muse" and body["model"] == "muse-spark-1.3"
    assert body["pin_engine"] is True


def test_a_running_orchestrator_is_not_started_twice(tmp_path: Path) -> None:
    svc = _Svc(tmp_path, INITS)
    _, first = svc.roadmap_run_http({})
    svc.chat_sessions.live.add(first["conv"])
    code, res = svc.roadmap_run_http({"initiatives": ["i3"]})
    assert code == 200 and res["already_running"] is True
    assert res["conv"] == first["conv"]
    assert len(svc.dispatched) == 1
    # …but the queue it will re-read on its next wake did change.
    assert svc.roadmap_queue_ids() == ["i3"]


def test_an_idle_orchestrator_is_retired_and_a_fresh_conv_starts(
    tmp_path: Path,
) -> None:
    """BT-10 — a new pass never inherits the previous pass's context."""
    svc = _Svc(tmp_path, INITS)
    _, first = svc.roadmap_run_http({})
    _, again = svc.roadmap_run_http({})
    assert again["started"] is True
    assert again["conv"] != first["conv"]
    assert again["archived_previous"] == first["conv"]
    assert svc.chat_archive.archived[first["conv"]] == "auto-new-pass"


def test_nothing_programmed_is_a_409_not_an_empty_pass(tmp_path: Path) -> None:
    svc = _Svc(tmp_path, [{"id": "x", "status": "backlog"}])
    code, res = svc.roadmap_run_http({})
    assert code == 409 and "active or next" in res["error"]
    assert svc.dispatched == []


def _brief(tmp_path: Path, conv: str, meta: Dict[str, Any]) -> BriefingPipeline:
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


def test_only_the_operators_agent_is_told_how_to_start_a_pass(tmp_path: Path) -> None:
    master = _brief(
        tmp_path, "_onboarding_v1", {"member": "a01"}
    )._section_run_to_completion()
    assert "/roadmap/run" in master and '"from_conv":"_onboarding_v1"' in master

    worker = _brief(
        tmp_path,
        "work-x",
        {"member": "a01", "depth": 1, "parent_conv": "roadmap-architect-abc"},
    )._section_run_to_completion()
    assert worker == ""

    orch = _brief(
        tmp_path, "roadmap-architect-abc", {"agent_type": "roadmap-architect"}
    )
    orch.agent_type = "roadmap-architect"
    assert orch._section_run_to_completion() == ""
