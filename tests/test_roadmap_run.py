"""test_roadmap_run.py — RUN-1: any agent can hand the plan to the Orchestrator.

acme, 2026-09-27: the operator told the Architect "run it end to end, don't
stop"; it did one long turn and waited, because only the cockpit's Run queue
button could start the queue runner. `POST /roadmap/run` stages the queue and
starts (or leaves running) the Orchestrator; the operator's own agent is told
how in its briefing, and nobody else is.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from convmeta import ConvMetaMixin  # noqa: E402
from conftest import STANDARD_TOOL, store_call  # noqa: E402
from paths import Paths  # noqa: E402
from prompts import BriefingPipeline  # noqa: E402
from roadmapqueue import RUN_QUEUE_TEXT, RoadmapQueueMixin  # noqa: E402
from storesvc import store_init  # noqa: E402


class _Hub:
    def broadcast(self, _ev: Dict[str, Any]) -> None:
        pass


def _seed(root: Path, inits: List[Dict[str, Any]]) -> None:
    """The roadmap in project.db, written through the project tool."""
    tool = root / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(root, "run")
    for i in inits:
        store_call(
            root,
            "new",
            "initiatives",
            f"id={i['id']}",
            f"title={i['id']}",
            f"status={i['status']}",
        )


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
        _seed(root, inits)
        self.paths = Paths(root)
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.hub = _Hub()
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


def test_run_stages_what_is_programmed_and_hands_it_to_the_architect(
    tmp_path: Path,
) -> None:
    svc = _Svc(tmp_path, INITS)
    svc._conv_meta_set("_onboarding_v1", "custom", "A001", member="a01")
    code, res = svc.roadmap_run_http({})
    assert code == 202 and res["started"] is True
    assert res["initiatives"] == ["i1", "i3"]  # active + next, roadmap order
    body = svc.dispatched[-1]
    assert body["conv"] == "_onboarding_v1" and body["text"] == RUN_QUEUE_TEXT
    assert "agent_type" not in body


def test_a_busy_architect_gets_the_run_merged_not_a_second_coordinator(
    tmp_path: Path,
) -> None:
    svc = _Svc(tmp_path, INITS)
    svc._conv_meta_set("_onboarding_v1", "custom", "A001", member="a01")
    svc.roadmap_run_http({})
    svc.roadmap_run_http({"initiatives": ["i3"]})
    assert [b["conv"] for b in svc.dispatched] == ["_onboarding_v1", "_onboarding_v1"]
    assert svc.roadmap_queue_ids() == ["i3"]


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


def test_only_the_operators_agent_is_told_how_to_run_the_queue(tmp_path: Path) -> None:
    master = _brief(
        tmp_path, "_onboarding_v1", {"member": "a01"}
    )._section_run_to_completion()
    assert "## Running the queue" in master and "/roadmap/queue" in master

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
