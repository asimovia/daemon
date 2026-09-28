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
import secrets
from typing import Any, Dict, List, Optional, Tuple

from fsatomic import atomic_write_json
from utils import _iso_now, _log

#: Hard cap. A queue longer than this is a mistake, not a plan.
ROADMAP_QUEUE_MAX = 100

#: RUN-1 — statuses `POST /roadmap/run` stages when the caller names no
#: scope and the queue is empty: what the operator has programmed.
RUNNABLE_STATUSES = ("active", "next")

#: RUN-1 — the Orchestrator's opening turn. Same words as the cockpit's
#: Run queue button (`architect/src/lib/architect-dispatch.ts`): the queue
#: itself lives in the briefing's `## Execution queue`, so the message is
#: only the operator saying "go".
ORCHESTRATOR_BOOTSTRAP = (
    "Run the queue.\n\n"
    "The staged initiatives and, per task, whether it is READY / WAITING / "
    "BLOCKED right now are in your `## Execution queue` section — rebuilt "
    "from server state for every turn, including this one. That section is "
    "the scope; nothing else is.\n\n"
    "Work it top-down: dispatch the first READY task, put the right team "
    "member on it (`## Your team`), apply each verdict, and RE-READ the "
    "queue section on every wake — a task finishing can make an earlier "
    "position ready, and going back to it is the point.\n\n"
    "If the order is wrong — shipping something before the thing being "
    "shipped works, a gate that says NO-GO — say it in ONE line and name the "
    "swap you would make. Don't silently reorder, and don't add or rewrite "
    "roadmap items: that is the Architect's job.\n\n"
    "Follow your SOP. The chain on every blocker: DECISION CATALOG → "
    "STUB-AND-FLAG → DECISION MATRIX → CONSULT-A001. Never halt mid-pass; "
    "the single voluntary halt is the end-of-pass summary.\n\n"
    "Start now. Your very first line MUST be `═══ VALIDATION GREEN ═══` or "
    "`═══ VALIDATION RED ═══`. Be terse."
)


def orchestrator_report_duty(request_id: str, parent_label: str) -> str:
    """BT-10 — the paragraph an agent-started pass gets on top of the
    bootstrap: who is waiting, and what to tell them when.

    acme, 2026-09-28: the Architect started a pass and its chat went quiet
    — the operator could not see from there whether the roadmap moved."""
    return (
        "\n\n## Who is waiting on this pass\n\n"
        f"`{parent_label}` started this pass and holds request `{request_id}` "
        "on it. It hears NOTHING from you unless you report — so report, at "
        "these moments only, as the LAST line of that turn's reply (one JSON "
        "object on one line, the same ⟦report⟧ marker as in `## Your team`):\n\n"
        "1. **Each time an initiative closes** (all its tasks done or blocked): "
        f'`⟦report⟧ {{"status":"progress","summary":"<one sentence: what closed, '
        f'what is next>","for":["{request_id}"]}}` — this wakes them WITHOUT '
        "closing the request; keep running the queue in the same turn.\n"
        "2. **At the end of the pass, or when you are blocked on something only "
        "the operator can decide**: the final report — "
        f'`⟦report⟧ {{"status":"done|blocked|partial","summary":"<one or two '
        f'sentences>","next":"<what remains or the decision needed>",'
        f'"for":["{request_id}"]}}`. That closes the request.\n\n'
        "Summaries only: what moved and what is next, never the per-task or "
        "per-child detail — that stays in this thread. A turn that ends while "
        "your workers run needs NO report; the daemon wakes you when they do."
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

    # ── RUN-1 · start the Orchestrator from anywhere ─────────────────────
    def _orchestrator_conv(self) -> Optional[str]:
        """The project's queue-running conv (non-archived), newest first."""
        best: Tuple[str, str] = ("", "")
        try:
            meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            meta = {}
        for conv, entry in meta.items():
            if not isinstance(entry, dict):
                continue
            if not (
                conv.startswith("roadmap-architect-")
                or entry.get("agent_type") == "roadmap-architect"
            ):
                continue
            try:
                if self.chat_archive.is_archived(conv):
                    continue
            except Exception:  # noqa: BLE001
                pass
            stamp = str(entry.get("last_activity_at") or conv)
            if not best[0] or stamp > best[1]:
                best = (conv, stamp)
        return best[0] or None

    def roadmap_run_http(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """`POST /roadmap/run` — stage the queue and start the Orchestrator.

        Operator, 2026-09-27 (acme): *"le he dicho que ejecute el proyecto de
        principio a fin y se para cada dos por tres"*. Continuous execution
        exists — the Orchestrator runs the queue and is woken by every
        report — but only the cockpit's Run queue button could start it, so
        an Architect told "don't stop" had no way to. Now any agent can.

        Body (all optional): `initiatives` (ordered ids; default: the current
        queue, else every active/next initiative in roadmap order) and
        `from_conv` (the Orchestrator inherits that conv's code client, so a
        project running on Muse does not start a pass on an account with no
        credit). Answers 202 with the conv, or 200 `already_running` when
        the Orchestrator is mid-turn (it re-reads the queue on its next wake).
        """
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
                snap = self.state_manager.state() or {}
            except Exception:  # noqa: BLE001
                snap = {}
            ids = [
                str(i.get("id"))
                for i in (snap.get("initiatives") or [])
                if str(i.get("status") or "").lower() in RUNNABLE_STATUSES
            ]
        if not ids:
            return 409, {
                "error": "nothing to run: no initiative is active or next",
                "hint": "mark the initiatives to execute as active/next, or pass `initiatives`",
            }
        code, queued = self.roadmap_queue_set_http({"initiatives": ids})
        if code != 200:
            return code, queued

        prev = self._orchestrator_conv()
        if prev and self._orchestrator_busy(prev):
            return 200, {
                "conv": prev,
                "initiatives": queued["initiatives"],
                "started": False,
                "already_running": True,
            }
        # BT-10 — every pass starts from an EMPTY conv. Reusing the idle one
        # made the new pass read the old pass's narration as its history and
        # resume a plan that was already over. The old conv is archived, not
        # deleted: its thread is still there to read.
        if prev:
            self._retire_orchestrator_conv(prev)
        conv = "roadmap-architect-" + secrets.token_hex(3)

        src = str(body.get("from_conv") or "").strip()
        all_meta = self._conv_meta_load() or {}
        parent_meta = all_meta.get(src) if src else None
        request_id = ""
        text = ORCHESTRATOR_BOOTSTRAP
        dispatch: Dict[str, Any] = {
            "conv": conv,
            "text": text,
            "agent_type": "roadmap-architect",
            "author": "architect",
        }
        if isinstance(parent_meta, dict):
            for key in ("client", "provider", "model"):
                if parent_meta.get(key):
                    dispatch[key] = parent_meta[key]
            if dispatch.get("client"):
                dispatch["pin_engine"] = True
            # BT-10 — the agent that started the pass is its PARENT, exactly
            # as if it had delegated it: an open request on the Orchestrator
            # conv hangs it under that agent in the rail and makes its
            # ⟦report⟧ wake it. Registered BEFORE the dispatch, so the very
            # first turn already sees the request it owes an answer to.
            request_id = f"rq-{secrets.token_hex(3)}"
            parent_member = str(parent_meta.get("member") or "").strip()
            request = {
                "id": request_id,
                "parent_conv": src,
                "parent_label": f"{parent_member}@{src}" if parent_member else src,
                "brief": (
                    "Run the execution queue to the end: "
                    + ", ".join(queued["initiatives"])
                )[:400],
                "initiative_id": None,
                "task_id": None,
                "initiatives": list(queued["initiatives"]),
                # Empty on purpose: the pass keeps the depth budget it had
                # as a root (its workers' own delegations would otherwise
                # hit `delegation.max_depth` one level earlier), and the
                # operator's agent stays reachable for a consult.
                "chain": [],
                "at": _iso_now(),
            }
            self._delegation_request_add(conv, request, spawned=True)
            dispatch["text"] = text + orchestrator_report_duty(
                request_id, request["parent_label"]
            )
        code, res = self.chat_dispatch(dispatch)
        if code >= 300:
            if request_id:
                # Never leave a request nobody was told about.
                self._delegation_requests_close(conv, [request_id])
            return code, {**res, "conv": conv}
        if request_id:
            # BT-16 — the pass shows up as a box in the starter's thread.
            emit = getattr(self, "_emit_delegate_event", None)
            if emit is not None:
                emit(
                    src,
                    "delegate.sent",
                    child_conv=conv,
                    member="orchestrator",
                    request_id=request_id,
                    initiative_id=None,
                    task_id=None,
                    brief=(
                        "Run the execution queue: " + ", ".join(queued["initiatives"])
                    )[:200],
                )
        _log(
            f"roadmap-run: orchestrator {conv} started on {len(ids)} initiative(s)"
            + (f" for {src} (request {request_id})" if request_id else "")
        )
        return 202, {
            "conv": conv,
            "initiatives": queued["initiatives"],
            "started": True,
            "already_running": False,
            **({"request_id": request_id, "parent_conv": src} if request_id else {}),
            **({"archived_previous": prev} if prev else {}),
        }

    def _orchestrator_busy(self, conv: str) -> bool:
        """Mid-pass, whether or not a turn is streaming right now.

        A pass is many turns: between them the Orchestrator is idle while
        its workers run, and the daemon wakes it on each report. That is
        still a running pass — starting a second one would archive the
        conv its workers are about to report to."""
        try:
            if self.chat_sessions.has(conv):
                return True
        except Exception:  # noqa: BLE001
            pass
        targets = getattr(self, "_open_request_targets", None)
        if targets is not None:
            try:
                if targets(conv):
                    return True
            except Exception:  # noqa: BLE001
                pass
        try:
            live = set(self.chat_sessions.list_active())
        except Exception:  # noqa: BLE001
            live = set()
        if not live:
            return False
        meta = self._conv_meta_load() or {}
        return any(
            str((meta.get(c) or {}).get("parent_conv") or "") == conv for c in live
        )

    def _retire_orchestrator_conv(self, conv: str) -> None:
        """Archive an idle Orchestrator before a new pass replaces it.

        Whatever it still owed its old parent is closed with it: that pass
        is over, and the new one carries its own request."""
        try:
            stale = self._delegation_requests_close(conv, None)
            if stale:
                _log(
                    f"roadmap-run: {conv} retired holding {len(stale)} unanswered "
                    "request(s) — closed"
                )
        except Exception as e:  # noqa: BLE001
            _log(f"roadmap-run: closing {conv}'s ledger failed: {e}")
        try:
            entry = self.chat_archive.archive(conv, by="auto-new-pass")
        except Exception as e:  # noqa: BLE001
            _log(f"roadmap-run: archiving {conv} failed: {e}")
            return
        hub = getattr(self, "hub", None)
        if hub is not None:
            try:
                hub.broadcast(
                    {
                        "type": "conv.archived",
                        "conv": conv,
                        "archived_at": entry.get("archived_at"),
                        "by": entry.get("by"),
                        "ts": entry.get("archived_at"),
                    }
                )
            except Exception as e:  # noqa: BLE001
                _log(f"roadmap-run: conv.archived broadcast failed: {e}")
