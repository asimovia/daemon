"""Chat coordinator state — ChatSessions + ChatSessionReaper.

The two classes that own the per-conv slot lifecycle:

* ``ChatSessions``       — conv → active runner + pending buffer.
* ``ChatSessionReaper``  — background sweeper that pops slots whose
                            subprocess has exited without setting
                            ``done`` (defence against the failure mode
                            that pinned the IKA master conv live for
                            2.5 days, 2026-06-10).

These are the lock-heavy pieces. ``ChatSessions._lock`` is the only
lock these classes acquire; the broadcast hub is hit via
``self.daemon._broadcast_conv_activity(...)`` and must NOT be called
while the lock is held (would nest into Hub's lock; the 2026-06-10
incident was exactly this kind of nested-lock hazard waiting to bite).

ChatRunner (the claude-code subprocess driver, ~800 LOC) stays in
daemon.py for now — it has many module-level helper dependencies
that warrant a deliberate later extraction. Reduces DM5 risk to
near-zero while still isolating the lock-prone code.

Bundler note: local ``_log`` / ``_debug_emit`` stubs at the top are
shadowed in ``dist/daemon.py`` by daemon.py's real definitions
(daemon.py is appended last so its module-level names win)."""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from utils import _log  # DM7 — real helpers, no more shadow stubs


class ChatSessions:
    """conv → active runner + pending buffer. Same mid-turn-merge
    protocol as Node's chatSessions: a second prompt while running
    gets concatenated and runs as the next turn automatically."""

    def __init__(self) -> None:
        self._s: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        # CU1 (py-1.13.3) — cumulative usage per conv. Populated by
        # ChatRunner via `record_usage()` after each `result` event.
        # Survives the runner slot's lifetime (which only spans ONE
        # turn) so chained turns + cockpit reconnects see the full
        # consumption history. In-memory only; daemon restart resets.
        # Persisting belongs to the broader `usage-ledger` initiative.
        self._usage_total: Dict[str, Dict[str, Any]] = {}
        # D-TURNSNAP-01 (py-1.17.0) — last finalized turn's stream_id per
        # conv. Set when a runner's `done` fires (in start._wait). Lets the
        # cockpit drop a stale "live" seed whose stream_id ≤ the last final
        # (the eternal-loader fix's daemon half). In-memory; reset on restart.
        self._last_final: Dict[str, str] = {}

    # CU1 — accumulate usage by conv (called per-turn-final).
    def record_usage(
        self,
        conv: str,
        turn_usage: Dict[str, int],
        turn_cost_usd: Optional[float],
    ) -> Dict[str, Any]:
        """Add this turn's tokens / cost to the conv's running total
        and return the cumulative dict shaped as:
            {input_tokens, output_tokens, cache_read_input_tokens,
             cache_creation_input_tokens, cost_usd, turns}"""
        with self._lock:
            tot = self._usage_total.get(conv) or {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cost_usd": 0.0,
                "turns": 0,
            }
            for k in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            ):
                tot[k] = int(tot.get(k, 0)) + int(turn_usage.get(k, 0) or 0)
            if turn_cost_usd is not None:
                tot["cost_usd"] = float(tot.get("cost_usd", 0.0)) + float(turn_cost_usd)
            tot["turns"] = int(tot.get("turns", 0)) + 1
            self._usage_total[conv] = tot
            # Return a defensive copy so callers can broadcast it
            # without holding the lock.
            return dict(tot)

    def usage_total(self, conv: str) -> Optional[Dict[str, Any]]:
        """Read-only accessor for the cumulative usage dict. Returns
        None when the conv has no recorded turns yet (cockpit hides
        the chip)."""
        with self._lock:
            tot = self._usage_total.get(conv)
            return dict(tot) if tot else None

    def has(self, conv: str) -> bool:
        with self._lock:
            return conv in self._s

    def list_active(self) -> List[str]:
        """All conv ids with a turn in flight. Used by /self-update to
        refuse mid-stream so claude-code processes aren't orphaned."""
        with self._lock:
            return list(self._s.keys())

    def turn_snapshot(self, conv: str) -> Optional[Dict[str, Any]]:
        """SRL2 (py-1.13.1) — for a live conv, return the data a
        cockpit needs to rehydrate mid-turn after a browser refresh:

            {
              "current_turn": {
                "started_at": "<iso ts when runner spawned>",
                "stream_id":  "<runner.stream_id>",
                "partial_text": "<runner._cumulative_text, capped 16 KB>",
                "tool_calls_count": <int>,
                "deltas_seen": <int>,
              },
              "queue": [{"text", "id", "queued_at"}, …],
            }

        Returns ``None`` if the conv has no live session. Single dict
        lookup + a partial_text slice; safe to call on every
        chat_convs() build."""
        with self._lock:
            sess = self._s.get(conv)
            last_final = self._last_final.get(conv)
            if not sess:
                # No live session. Still surface last_final_stream_id so a
                # reconnecting cockpit can drop a stale seed (D-TURNSNAP-01).
                if last_final:
                    return {
                        "current_turn": None,
                        "queue": [],
                        "last_final_stream_id": last_final,
                    }
                return None
            runner = sess.get("runner")
            pending = sess.get("pending") or []
            queued_at = sess.get("queued_at") or ""
        current_turn = None
        # D-TURNSNAP-01 — only report a turn as LIVE when the runner is
        # genuinely still running. A finished runner lingers in `_s` until
        # `start._wait` pops it; reporting its current_turn made the cockpit
        # seed a `streaming:true` bubble that no future event would clear →
        # the eternal "Recapping progress…" loader. `runner.done` is the
        # authoritative "this turn ended" signal.
        done = getattr(runner, "done", None)
        runner_live = runner is not None and not (done is not None and done.is_set())
        if runner_live:
            current_turn = {
                "started_at": getattr(runner, "started_at", None),
                "stream_id": getattr(runner, "stream_id", None),
                "partial_text": (getattr(runner, "_cumulative_text", "") or "")[:16000],
                "tool_calls_count": int(getattr(runner, "tool_calls_count", 0) or 0),
                "deltas_seen": int(getattr(runner, "deltas_seen", 0) or 0),
            }
            # LT-2 — the same live numbers the reaper broadcasts as
            # `conv.progress`, so a cockpit that just connected (or came
            # back from a reload) can say what the turn is doing without
            # waiting up to 30 s for the next tick.
            mono = time.monotonic()
            last_progress = getattr(runner, "_last_progress_at", None)
            open_tool = getattr(runner, "_open_tool", None)
            open_tool_at = getattr(runner, "_open_tool_at", None)
            # `_started_at` is WALL clock (time.time, set at spawn);
            # `_last_progress_at` is MONOTONIC. Different bases on purpose
            # — elapsed is a fact about the world, idle is a measurement
            # that must not move when the clock does — so never subtract
            # one from the other.
            started_wall = getattr(runner, "_started_at", None)
            current_turn["idle_secs"] = (
                int(mono - last_progress) if last_progress else None
            )
            current_turn["elapsed_secs"] = (
                int(time.time() - started_wall) if started_wall else None
            )
            current_turn["tool"] = open_tool
            # BT-16 — same shape as `conv.progress.current_action`.
            act = getattr(runner, "current_action", None)
            try:
                current_turn["current_action"] = act() if callable(act) else None
            except Exception:  # noqa: BLE001
                current_turn["current_action"] = None
            # BT-20 — the one-line summary a reconnecting cockpit shows.
            cnt = getattr(runner, "action_counts", None)
            try:
                current_turn["action_counts"] = cnt() if callable(cnt) else {}
            except Exception:  # noqa: BLE001
                current_turn["action_counts"] = {}
            current_turn["tool_secs"] = (
                int(mono - open_tool_at) if open_tool and open_tool_at else None
            )
        queue: List[Dict[str, Any]] = [
            {"text": t, "id": f"q_{i}", "queued_at": queued_at}
            for i, t in enumerate(pending)
        ]
        return {
            "current_turn": current_turn,
            "queue": queue,
            "last_final_stream_id": last_final,
        }

    def has_pending(self, conv: str) -> bool:
        """BT-11 — is a follow-up already merged in for this conv's next
        turn? A session with one is not done, whatever its ledger says."""
        with self._lock:
            sess = self._s.get(conv)
            return bool(sess and sess.get("pending"))

    #: BT-13 — authors that are the daemon or another agent, not a person.
    _AGENT_AUTHOR_PREFIXES = (
        "architect-wake",
        "delegate-wake",
        "delegate:",
        "amend:",
        "architect-",
        "cron:",
        "team:",
    )

    @classmethod
    def _merged_label(cls, author: str) -> str:
        a = (author or "").strip()
        if a.startswith("amend:"):
            return f"an amendment from `{a[len('amend:') :]}`"
        if a.startswith("delegate:"):
            return f"a brief from `{a[len('delegate:') :]}`"
        if a in ("architect-wake", "delegate-wake"):
            return "a wake from the daemon"
        # OPLBL — "architect" is the Architect IDE, i.e. the operator typing
        # in the cockpit — not an agent. Labelling it `architect` made the
        # coordinator read the operator's requirements as another agent's.
        if any(a.startswith(p) for p in cls._AGENT_AUTHOR_PREFIXES):
            return f"`{a}`"
        return "the operator"

    @classmethod
    def _render_merged(cls, msgs: List[Tuple[str, str]]) -> str:
        """BT-13 — one continuation turn, every queued message kept whole
        and labelled. acme 2026-09-28: two operator messages merged into one
        turn with a bare blank line between them, and the agent answered
        the second while the first (a scope change) was lost."""
        if len(msgs) == 1:
            return msgs[0][1]
        n = len(msgs)
        parts = [
            f"{n} messages arrived while you were working. Each one is a "
            "requirement — read ALL of them; a later one replaces an earlier "
            "one only where it says so."
        ]
        for i, (author, text) in enumerate(msgs, 1):
            parts.append(
                f"### Message {i}/{n} — from {cls._merged_label(author)}\n\n{text}"
            )
        return "\n\n".join(parts)

    def drop_pending(self, conv: str, predicate: Any) -> int:
        """BT-19 — remove queued follow-up messages `predicate(author,
        text)` selects, re-rendering what is left. Used when the request
        an amendment was for has just closed: delivering it afterwards
        started a whole "this batch is an echo" turn (acme 20:45)."""
        with self._lock:
            sess = self._s.get(conv)
            if not sess:
                return 0
            msgs = list(sess.get("pending_msgs") or [])
            kept = [m for m in msgs if not predicate(m[0], m[1])]
            dropped = len(msgs) - len(kept)
            if dropped:
                sess["pending_msgs"] = kept
                sess["pending"] = [self._render_merged(kept)] if kept else []
            return dropped

    def queue(self, conv: str, text: str, author: str = "") -> int:
        with self._lock:
            sess = self._s.get(conv)
            if not sess:
                return 0
            # py-1.12.20 — merge-on-arrival: the pending turn stays ONE
            # text (the cockpit collapses the QUEUED bubbles into a single
            # growing bubble). BT-13 — but each message inside it is kept
            # whole and labelled (`Message i/N — from …`), so none is
            # buried under the next one.
            msgs = sess.setdefault("pending_msgs", [])
            msgs.append((author or "", text))
            sess["pending"] = [self._render_merged(msgs)]
            return 1

    #: BT-15 — how long a slot may sit between "turn done, follow-up
    #: pending" and the follow-up's `start()` before the reaper treats it
    #: as stuck. Spawning takes well under a second; this is a backstop.
    CHAIN_GRACE_SECS = 120.0

    def start(
        self, conv: str, runner: Any, on_chain, on_idle=None, on_chain_error=None
    ) -> None:
        with self._lock:
            prev = self._s.get(conv)
            slot: Dict[str, Any] = {"runner": runner, "pending": [], "cancelled": False}
            # BT-15 — a message that arrived while the previous turn was
            # handing over to this one was queued on the OLD slot; carry it
            # over instead of dropping it with the dict.
            if prev and prev.get("chaining_since") is not None and prev.get("pending"):
                slot["pending"] = list(prev["pending"])
                slot["pending_msgs"] = list(prev.get("pending_msgs") or [])
            self._s[conv] = slot

        def _wait():
            runner.done.wait()
            with self._lock:
                # D-TURNSNAP-01 — record the finalized turn's stream_id so
                # turn_snapshot can tell a reconnecting cockpit "this turn
                # already ended" and it won't seed an orphan live bubble.
                sid = getattr(runner, "stream_id", None)
                if sid:
                    self._last_final[conv] = sid
                sess = self._s.get(conv)
                if not sess or sess.get("runner") is not runner:
                    # The slot was reaped or already belongs to another
                    # turn — nothing of ours to hand over.
                    return
                cancelled = sess["cancelled"]
                pending = sess["pending"]
                msgs = list(sess.get("pending_msgs") or [])
                idle = cancelled or not pending
                if idle:
                    self._s.pop(conv, None)
                else:
                    sess["pending"] = []
                    sess["pending_msgs"] = []
                    # BT-15 — the slot is HANDING OVER, not stuck: `done` is
                    # set on the old runner until the follow-up's start()
                    # replaces it. The reaper used to pop it right here
                    # (`done-set-but-slot-held`) and the follow-up was lost.
                    sess["chaining_since"] = time.monotonic()
            # py-1.14.9 — Callbacks run OUTSIDE self._lock. Both re-enter
            # ChatSessions (on_idle → Daemon._maybe_flush_chat_queue →
            # chat_sessions.has()/start(); on_chain → _spawn_chat_turn →
            # start()) and hit the broadcast hub. self._lock is a plain
            # non-reentrant threading.Lock, so calling them while holding
            # it self-deadlocks the _wait thread — it then keeps the lock
            # forever and every list_active()/has()/reap_dead() (i.e.
            # /chat/snapshot) blocks. That is the recurring globex
            # ChatSessions-lock deadlock; py-1.14.6's has()-guard at the
            # top of _maybe_flush_chat_queue made on_idle hit it on EVERY
            # turn-completion. The slot is already popped (idle) / cleared
            # (chain) above, so the re-entrant calls see a clean state.
            if idle:
                # py-1.12.19 — disk-queue auto-flush hook. If a queued item
                # exists the Daemon spawns the next turn (start re-occupies
                # the slot cleanly); the has()-guard there absorbs any race
                # with a dispatch that landed between the pop and here.
                if on_idle is not None:
                    try:
                        on_idle(conv)
                    except Exception as e:
                        _log(f"on_idle hook failed for {conv}: {e}")
                return
            merged = (
                pending[0]
                if len(pending) == 1
                else "Several follow-up instructions while you were working:\n\n"
                + "\n\n".join(f"{i + 1}. {t}" for i, t in enumerate(pending))
            )
            try:
                on_chain(conv, merged)
            except Exception as e:  # noqa: BLE001
                # BT-15 — the follow-up never started. Free the slot (if it
                # is still the handover one) and SAY which messages did not
                # run, instead of letting them vanish.
                _log(f"follow-up turn for {conv} failed to start: {e}")
                with self._lock:
                    cur = self._s.get(conv)
                    if cur is not None and cur.get("runner") is runner:
                        self._s.pop(conv, None)
                if on_chain_error is not None:
                    try:
                        on_chain_error(conv, msgs or [("", merged)], str(e))
                    except Exception as e2:  # noqa: BLE001
                        _log(f"on_chain_error hook failed for {conv}: {e2}")

        threading.Thread(target=_wait, daemon=True).start()

    def _pop_if_same(self, conv: str, sess: Dict[str, Any]) -> bool:
        """BT-15 — pop `conv` only if its slot is still `sess`. The reaper
        reads a slot, releases the lock, then decides; a follow-up turn
        may have claimed the conv in between, and popping by key alone
        removed THAT turn's slot. What the popped slot was carrying (the
        turn's prompt, messages merged in for its next turn) is kept for
        `take_reaped_info` so the reaper can name it in the thread."""
        with self._lock:
            if self._s.get(conv) is not sess:
                return False
            self._s.pop(conv, None)
            runner = sess.get("runner")
            if not hasattr(self, "_reaped_info"):
                self._reaped_info = {}
            self._reaped_info[conv] = {
                "prompt": str(getattr(runner, "prompt", "") or ""),
                "pending_msgs": list(sess.get("pending_msgs") or [])
                or [("", t) for t in (sess.get("pending") or [])],
            }
            return True

    def take_reaped_info(self, conv: str) -> Dict[str, Any]:
        """BT-15 — what the last reaped slot of `conv` was carrying, once."""
        with self._lock:
            info = getattr(self, "_reaped_info", {}).pop(conv, None)
        return info or {"prompt": "", "pending_msgs": []}

    def cancel(self, conv: str) -> Tuple[bool, int]:
        with self._lock:
            sess = self._s.pop(conv, None)
        if not sess:
            return False, 0
        sess["cancelled"] = True
        dropped = len(sess["pending"])
        try:
            sess["runner"].cancel()
        except Exception:
            pass
        return True, dropped

    def reap_dead(self) -> List[Tuple[str, str]]:
        """Sweep every active session and force-clean any whose subprocess
        is dead but whose `done` event was never set. Returns a list of
        (conv, reason) tuples that were reaped — caller broadcasts.

        Defense-in-depth against the failure mode where ChatRunner's
        end-of-stream code (between proc.wait() and self.done.set()) raises
        an uncaught exception or otherwise skips the done.set(). Without
        this sweep the slot would stay forever — the conv would show
        `live: true`, every subsequent /chat/dispatch would silently
        queue, and the operator's chat would look dead. Field-reported
        2026-06-10 (IKA cluster: master conv stuck live for >2 days)."""
        reaped: List[Tuple[str, str]] = []
        with self._lock:
            convs = list(self._s.keys())
        for conv in convs:
            with self._lock:
                sess = self._s.get(conv)
                if sess is None:
                    continue
                runner = sess.get("runner")
                chaining_since = sess.get("chaining_since")
            if runner is None:
                if self._pop_if_same(conv, sess):
                    reaped.append((conv, "runner-missing"))
                continue
            proc = getattr(runner, "proc", None)
            done_set = (
                getattr(runner, "done", None) is not None and runner.done.is_set()
            )
            if done_set:
                # BT-15 — a slot handing over to its follow-up turn has
                # `done` set on the OLD runner by design; leave it alone
                # unless the handover itself is stuck.
                if (
                    chaining_since is not None
                    and time.monotonic() - chaining_since < self.CHAIN_GRACE_SECS
                ):
                    continue
                # done is set but slot wasn't popped — _wait raced or
                # threw. Pop it now so a future dispatch isn't blocked.
                if self._pop_if_same(conv, sess):
                    reaped.append((conv, "done-set-but-slot-held"))
                continue
            # LT-5 — did this turn already answer? `_emit_final` sets the
            # flag the moment the final is on the wire, which is SECONDS
            # before `done` (the tail still has usage, anchors, task
            # resolution and auto-archive to run, and the subprocess has
            # exited by then). Reported so the caller can pop the slot
            # without telling the operator nobody replied.
            answered = bool(getattr(runner, "final_emitted", False))
            # poll() returns None while the process is alive, the exit
            # code (incl. 0) once it has exited. Treat "exited without
            # done.set()" as a dead session.
            exited = False
            if proc is not None:
                try:
                    exited = proc.poll() is not None
                except Exception:
                    # Can't poll → treat as dead to be safe.
                    exited = True
            else:
                # No proc attached yet (spawn raced) → don't reap mid-spawn.
                continue
            if exited:
                if not self._pop_if_same(conv, sess):
                    continue
                try:
                    runner.done.set()
                except Exception:
                    pass
                # LT-5 — a turn that already emitted its final is reported
                # as `subprocess-exited-after-final`: same housekeeping,
                # different truth. Observed twice on demo-clone 2026-09-26 —
                # a 3,647-char reply followed 0.3 s later by "the turn
                # ended without a reply", and a real answer followed 2.2 s
                # later by the same. Both looked to the operator like the
                # agent had died mid-thought.
                reaped.append(
                    (
                        conv,
                        "subprocess-exited-after-final"
                        if answered
                        else "subprocess-exited",
                    )
                )
        return reaped
