"""roadmapqueue.py — the execution queue, owned by the daemon (ORC2).

Initiative `orchestrator-that-plans`. The queue is "what the operator
staged to run": an ordered list of initiative ids.

Until now it lived in the browser's `localStorage`, which made it
invisible to everything that matters. It could not be read by the
Orchestrator (an agent has no localStorage), it did not survive a
different tab or device, and it reached the agent ONLY as a numbered
list pasted into the bootstrap of the "Run queue" button. So the two
ways an operator asks for the same thing — pressing Run queue, or
typing "ejecuta la cola" into the Orchestrator — were not the same
request at all: the first carried the order, the second carried
nothing and the agent had to invent one. That is how a release got
packaged before the product worked (demo-clone, 2026-09-21).

Here the queue is server state: one file per project, read by the
briefing builder on every turn, written by whoever edits it, and
broadcast so every open cockpit follows. Both entry points now name
the same list.

Per-machine by design (`.runtime/`, gitignored): it is execution
intent, not roadmap content. The roadmap itself — initiatives and
tasks — stays in git.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from fsatomic import atomic_write_json
from utils import _iso_now, _log

#: Hard cap. A queue longer than this is a mistake, not a plan.
ROADMAP_QUEUE_MAX = 100


class RoadmapQueueStore:
    """`.meshkore/.runtime/roadmap-queue.json` — `{version, items[], updated_at}`.

    Pure per-project state: construct with a `Paths`, no threads, no
    locks beyond the atomic write. Unknown/duplicate ids are dropped on
    write; nothing here knows whether an initiative exists — validation
    against the roadmap is the caller's job (the store must still round
    -trip an id whose file is momentarily unreadable)."""

    def __init__(self, paths: Any) -> None:
        self.paths = paths
        self.path = paths.runtime / "roadmap-queue.json"

    def read(self) -> List[str]:
        try:
            if not self.path.exists():
                return []
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}") or {}
        except (OSError, ValueError):
            return []
        items = data.get("items")
        if not isinstance(items, list):
            return []
        out: List[str] = []
        for it in items:
            mid = ""
            if isinstance(it, str):
                mid = it.strip()
            elif isinstance(it, dict):
                mid = str(it.get("id") or "").strip()
            if mid and mid not in out:
                out.append(mid)
        return out[:ROADMAP_QUEUE_MAX]

    def write(self, ids: List[str]) -> List[str]:
        clean: List[str] = []
        for raw in ids or []:
            mid = str(raw or "").strip()
            if mid and mid not in clean:
                clean.append(mid)
        clean = clean[:ROADMAP_QUEUE_MAX]
        now = _iso_now()
        payload = {
            "version": 1,
            "items": [{"id": mid, "added_at": now} for mid in clean],
            "updated_at": now,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.path, payload, sort_keys=False)
        except OSError as e:
            _log(f"roadmap-queue: write failed: {e}")
        return clean


class RoadmapQueueMixin:
    """`GET/POST /roadmap/queue`, plus the reader the briefing uses."""

    def _roadmap_queue_store(self) -> RoadmapQueueStore:
        return RoadmapQueueStore(self.paths)

    def roadmap_queue_ids(self) -> List[str]:
        """The staged ids, pruned of anything already finished.

        Pruning here (rather than only in the cockpit) is what keeps the
        Orchestrator's briefing honest: an initiative that completed
        during the pass must stop being "queued" for the next turn, or
        the agent keeps being told to run work that is done."""
        ids = self._roadmap_queue_store().read()
        if not ids:
            return []
        try:
            snap = self.state_manager.state()
        except Exception:  # noqa: BLE001 — a queue read must never raise
            return ids
        by_id = {str(i.get("id")): i for i in (snap.get("initiatives") or [])}
        kept: List[str] = []
        for mid in ids:
            it = by_id.get(mid)
            # Unknown id: keep it. The snapshot may lag a just-created
            # initiative, and dropping it would silently unstage work.
            if it is None or str(it.get("status") or "") != "done":
                kept.append(mid)
        return kept

    def roadmap_queue_get_http(self) -> Tuple[int, Dict[str, Any]]:
        ids = self.roadmap_queue_ids()
        return 200, {"initiatives": ids, "count": len(ids)}

    def roadmap_queue_set_http(
        self, body: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        raw = body.get("initiatives")
        if raw is None:
            raw = body.get("ids")
        if not isinstance(raw, list):
            return 400, {"error": "initiatives must be a list of initiative ids"}
        if len(raw) > ROADMAP_QUEUE_MAX:
            return 400, {
                "error": f"queue is capped at {ROADMAP_QUEUE_MAX} initiatives",
                "sent": len(raw),
            }
        ids = self._roadmap_queue_store().write([str(x) for x in raw])
        try:
            if getattr(self, "hub", None) is not None:
                self.hub.broadcast(
                    {
                        "type": "roadmap.queue_updated",
                        "initiatives": ids,
                        "ts": _iso_now(),
                    }
                )
        except Exception as e:  # noqa: BLE001 — a broadcast failure is not fatal
            _log(f"roadmap-queue: broadcast failed: {e}")
        return 200, {"initiatives": ids, "count": len(ids)}
