"""test_roadmap_queue.py — ORC1/ORC2 (orchestrator-that-plans).

The queue is what the operator staged and the Orchestrator executes. Two
things have to hold or the pass drifts:

1. it is SERVER state — the same list whether it arrives from the Run
   queue button, from another tab, or from the operator typing "run the
   queue" at the agent (2026-09-21: it lived in one browser's
   localStorage, so the sentence and the button were different requests);
2. the briefing states READINESS, not history — which task is
   dispatchable RIGHT NOW given what has finished. That is what lets the
   Orchestrator go BACK to an earlier initiative when a wake clears its
   upstream, instead of walking forward off the end of the list.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import STANDARD_TOOL, store_call  # noqa: E402
from prompts import BriefingPipeline  # noqa: E402
from roadmapqueue import RoadmapQueueMixin, RoadmapQueueStore  # noqa: E402
from storesvc import store_init  # noqa: E402

pytestmark = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.meshkore = root / ".meshkore"
        self.runtime = self.meshkore / ".runtime"
        self.runtime.mkdir(parents=True, exist_ok=True)


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


def _store(root: Path, snap: Dict[str, Any]) -> None:
    """The roadmap in project.db, written through the project tool."""
    tool = root / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(root, "queue")
    for i in snap["initiatives"]:
        store_call(
            root,
            "new",
            "initiatives",
            f"id={i['id']}",
            f"title={i['title']}",
            f"status={i['status']}",
        )
    for t in snap["roadmap"]["tasks"]:
        store_call(
            root,
            "new",
            "tasks",
            f"id={t['id']}",
            f"title={t['title']}",
            f"status={t['status']}",
            "module=general",
            f"initiative={t['initiative']}",
            f"depends_on={json.dumps(t['depends_on'])}",
        )


class _Daemon(RoadmapQueueMixin):
    def __init__(self, root: Path, snap: Dict[str, Any]) -> None:
        _store(root, snap)
        self.paths = _Paths(root)
        self.hub = _Hub()


def _task(tid: str, init: str, status: str, deps: List[str] | None = None):
    return {
        "id": tid,
        "title": tid,
        "status": status,
        "initiative": init,
        "depends_on": deps or [],
    }


def _snap() -> Dict[str, Any]:
    """Shaped like the demo-clone roadmap the day the order inverted:
    the product initiative is parked behind an upstream that the release
    initiative does not declare, so nothing stops the release running
    first."""
    return {
        "initiatives": [
            {"id": "data-training", "title": "Data training", "status": "active"},
            {"id": "oss-release", "title": "Public release", "status": "active"},
        ],
        "roadmap": {
            "tasks": [
                _task("T-halt-contam", "data-training", "active"),
                _task("T-gen-schemas", "data-training", "next", ["T-halt-contam"]),
                _task("T-massive-huff", "data-training", "done"),
                _task("T-gen-loop", "data-training", "blocked"),
                _task("T-repo-clean", "oss-release", "next"),
            ]
        },
    }


# ── ORC2 · the store + the endpoints ──────────────────────────────────


def test_queue_round_trips_and_dedupes(tmp_path: Path) -> None:
    store = RoadmapQueueStore(_Paths(tmp_path))
    assert store.read() == []
    assert store.write(["b", "a", "b", "  ", "c"]) == ["b", "a", "c"]
    assert store.read() == ["b", "a", "c"]


def test_setting_the_queue_broadcasts(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, _snap())
    code, body = d.roadmap_queue_set_http({"initiatives": ["data-training"]})
    assert code == 200
    assert body["initiatives"] == ["data-training"]
    assert d.hub.events[0]["type"] == "roadmap.queue_updated"
    assert d.roadmap_queue_get_http()[1]["count"] == 1


def test_a_finished_initiative_leaves_the_queue(tmp_path: Path) -> None:
    snap = _snap()
    snap["initiatives"][0]["status"] = "done"
    d = _Daemon(tmp_path, snap)
    d.roadmap_queue_set_http({"initiatives": ["data-training", "oss-release"]})
    # The file still holds both; the reader prunes what is finished, so the
    # briefing never tells the agent to run work that is done.
    assert d.roadmap_queue_ids() == ["oss-release"]


def test_a_non_list_body_is_refused(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, _snap())
    assert d.roadmap_queue_set_http({"initiatives": "data-training"})[0] == 400
    assert d.roadmap_queue_set_http("nope")[0] == 400  # type: ignore[arg-type]


# ── ORC1 · readiness in the briefing ──────────────────────────────────


def _pipeline(root: Path, daemon: Any) -> BriefingPipeline:
    class _Cluster:
        id = "test"
        data: Dict[str, Any] = {}

    bp = BriefingPipeline.__new__(BriefingPipeline)
    bp.agent_type = "roadmap-architect"
    bp.paths = _Paths(root)
    bp.cluster = _Cluster()
    bp.daemon = daemon
    bp.conv = "roadmap-architect-1"
    return bp


def test_readiness_is_a_function_of_state() -> None:
    by_id = {"T-halt-contam": "active", "T-massive-huff": "done"}
    ready = BriefingPipeline._task_readiness
    assert ready(_task("a", "i", "next"), by_id) == ("ready", [])
    assert ready(_task("a", "i", "done"), by_id) == ("resolved", [])
    assert ready(_task("a", "i", "cancelled"), by_id) == ("resolved", [])
    assert ready(_task("a", "i", "blocked"), by_id) == ("blocked", [])
    # An upstream that is not done keeps it waiting …
    assert ready(_task("a", "i", "next", ["T-halt-contam"]), by_id) == (
        "waiting",
        ["T-halt-contam"],
    )
    # … and the moment that upstream is done, the SAME task is ready. This
    # is the whole fix: nobody has to remember it changed.
    assert ready(_task("a", "i", "next", ["T-massive-huff"]), by_id) == ("ready", [])


def test_queue_section_states_what_is_dispatchable(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, _snap())
    d.roadmap_queue_set_http({"initiatives": ["data-training", "oss-release"]})
    out = _pipeline(tmp_path, d)._section_execution_queue()
    assert "Execution queue" in out
    assert "1. `data-training`" in out and "2. `oss-release`" in out
    assert "READY NOW → `T-halt-contam`" in out
    assert "`T-gen-schemas` (needs `T-halt-contam`)" in out
    assert "BLOCKED   → `T-gen-loop`" in out
    # Two ready: T-halt-contam (data-training) and T-repo-clean (release).
    assert "**2 task(s) are dispatchable**" in out
    # The ordering rule the agent broke on 2026-09-21 is stated explicitly.
    assert "first `READY NOW` entry" in out
    assert "A blocked initiative is not a closed" in out


def test_an_empty_queue_says_so_instead_of_inviting_a_free_run(
    tmp_path: Path,
) -> None:
    d = _Daemon(tmp_path, _snap())
    out = _pipeline(tmp_path, d)._section_execution_queue()
    assert "The queue is empty" in out
    assert "Do not invent" in out


def test_only_the_orchestrator_gets_the_queue(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, _snap())
    d.roadmap_queue_set_http({"initiatives": ["data-training"]})
    bp = _pipeline(tmp_path, d)
    bp.agent_type = "custom"
    assert bp._section_execution_queue() == ""
    assert bp._section_orchestrator_team() == ""


def test_the_architect_gets_the_queue_when_one_is_staged(tmp_path: Path) -> None:
    """BT-19 — the Architect runs the queue now, so it sees it."""
    d = _Daemon(tmp_path, _snap())
    bp = _pipeline(tmp_path, d)
    bp.agent_type = "custom"
    bp.conv = "_onboarding_v1"
    assert bp._section_execution_queue() == ""  # nothing staged: no noise
    d.roadmap_queue_set_http({"initiatives": ["data-training"]})
    out = bp._section_execution_queue()
    assert "READY NOW → `T-halt-contam`" in out
    assert "put it on the roadmap first" in out
