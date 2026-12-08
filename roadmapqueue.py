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
from storesvc import store_rows
from utils import _iso_now, _log

#: Hard cap. A queue longer than this is a mistake, not a plan.
ROADMAP_QUEUE_MAX = 100

#: RUN-1 — statuses `POST /roadmap/run` stages when the caller names no
#: scope and the queue is empty: what the operator has programmed.
RUNNABLE_STATUSES = ("active", "next")

#: BT-19 — the turn `/roadmap/run` posts to the project's Architect. The
#: queue itself lives in its briefing's `## Execution queue`, so this is only
#: the operator saying "go" — the same words they can type.
RUN_QUEUE_TEXT = (
    "Run the queue.\n\n"
    "The staged initiatives and, per task, whether it is READY / WAITING / "
    "BLOCKED right now are in your `## Execution queue` section. Follow "
    "`## Running the queue`: delegate every READY task you can in parallel, "
    "chain on each report, re-read the queue on every wake, and stop only "
    "when nothing is ready or a decision is the operator's."
)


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
            done = {
                str(i["id"])
                for i in store_rows(self.paths.root, "initiatives", status="done")
            }
        except Exception:  # noqa: BLE001 — a queue read must never raise
            return ids
        # Unknown ids are kept: dropping one would silently unstage work.
        return [mid for mid in ids if mid not in done]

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

    # ── RUN-1 / BT-19 · run the queue: the Architect runs it ─────────────
    def _architect_conv(self) -> str:
        """The project's coordinator conv: `_onboarding_v1`, else the newest
        live conv bound to the Architect member with no parent of its own.

        BT-19 — there is ONE coordinator. The Orchestrator used to be a
        second one (`roadmap-architect-*`), and in acme it kept handing work
        to the same developer the Architect was briefing."""
        try:
            meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            meta = {}
        archive = getattr(self, "chat_archive", None)

        def archived(conv: str) -> bool:
            try:
                return bool(archive and archive.is_archived(conv))
            except Exception:  # noqa: BLE001
                return False

        if "_onboarding_v1" in meta and not archived("_onboarding_v1"):
            return "_onboarding_v1"
        from team import ARCHITECT_IDS

        best: Tuple[str, str] = ("", "")
        for conv, entry in meta.items():
            if not isinstance(entry, dict) or archived(conv):
                continue
            if str(entry.get("member") or "") not in ARCHITECT_IDS:
                continue
            if entry.get("parent_conv") or entry.get("open_requests"):
                continue
            stamp = str(entry.get("updated_at") or conv)
            if not best[0] or stamp > best[1]:
                best = (conv, stamp)
        return best[0] or "_onboarding_v1"

    def roadmap_run_http(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """`POST /roadmap/run` — stage the queue and hand it to the Architect.

        Body (all optional): `initiatives` (ordered ids; default: the current
        queue, else every active/next initiative in roadmap order) and
        `from_conv` (the caller). The run-the-queue turn goes to the
        project's Architect conv: a new turn when it is idle, merged into
        its next one when it is mid-turn. When the caller IS the Architect
        the queue is only staged — it runs it in the turn it is already in.

        BT-19 — no Orchestrator is started any more: one coordinator per
        project, delegating straight to the members."""
        if not isinstance(body, dict):
            body = {}
        raw = body.get("initiatives")
        if raw is not None and not isinstance(raw, list):
            return 400, {"error": "initiatives must be a list of initiative ids"}
        ids = [str(x) for x in (raw or []) if str(x).strip()]
        if not ids:
            ids = self.roadmap_queue_ids()
        if not ids:
            try:
                rows = store_rows(
                    self.paths.root, "initiatives", status=",".join(RUNNABLE_STATUSES)
                )
            except Exception:  # noqa: BLE001
                rows = []
            # active before next, then by id
            rows.sort(
                key=lambda i: (
                    RUNNABLE_STATUSES.index(i.get("status") or "next"),
                    str(i.get("id")),
                )
            )
            ids = [str(i.get("id")) for i in rows]
        if not ids:
            return 409, {
                "error": "nothing to run: no initiative is active or next",
                "hint": "mark the initiatives to execute as active/next, or pass `initiatives`",
            }
        code, queued = self.roadmap_queue_set_http({"initiatives": ids})
        if code != 200:
            return code, queued
        conv = self._architect_conv()
        src = str(body.get("from_conv") or "").strip()
        if src == conv:
            return 200, {
                "conv": conv,
                "initiatives": queued["initiatives"],
                "started": False,
                "hint": "staged — you are the Architect: run it in this turn",
            }
        code, res = self.chat_dispatch(
            {"conv": conv, "text": RUN_QUEUE_TEXT, "author": "architect"}
        )
        if code >= 300:
            return code, {**res, "conv": conv}
        _log(f"roadmap-run: {len(ids)} initiative(s) handed to the Architect ({conv})")
        return 202, {
            "conv": conv,
            "initiatives": queued["initiatives"],
            "started": True,
            "queued": bool(res.get("queued")),
        }
