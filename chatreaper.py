"""chatreaper.py — ChatSessionReaper — stuck-live session sweeper.

Extracted from chat.py (daemon-architecture-v2 Phase 3d). Verbatim move;
imported back where used."""

from __future__ import annotations


import time
from typing import TYPE_CHECKING

from sweeper import ProjectSweeper
from utils import _append_timeline, _debug_emit, _log

if TYPE_CHECKING:
    pass


class ChatSessionReaper(ProjectSweeper):
    """Sweeps sessions whose turn died, and — REL1 — SAYS SO IN THE CHAT.

    Operator report 2026-09-21: "le he dicho arranca y no contesta, no
    tenemos fiabilidad". A reaped turn used to be invisible to the person
    who was waiting for it: a line in the daemon log, a `conv.activity`
    with live=false, and a thread that simply never answered. Every
    reason we reap for is now also a `chat.error` event — persisted to
    the timeline like any other chat event (so it survives a reload) and
    broadcast, so the cockpit prints it in the thread where the operator
    is actually looking."""

    NAME = "chat-reaper"
    TICK_SECS = 30
    # Grace before we declare a session stuck even if the subprocess
    # is still alive. Protects against a legitimately long-running
    # subagent. Tuned to "no claude turn should ever take this long";
    # if a real turn does, the reaper won't kill it — alive-pid check
    # comes first.
    HARD_TIMEOUT_SECS = 60 * 30  # 30 minutes

    def on_start(self) -> None:
        # Initial sweep — covers the boot path where a previous kill -9
        # left state inconsistent (shouldn't happen with in-memory
        # ChatSessions, but defense in depth).
        try:
            self._sweep("boot")
        except Exception as e:
            _log(f"chat-reaper: boot sweep failed ({e})")

    def tick(self) -> None:
        # ProjectSweeper has already bound this project on this thread, so
        # self.daemon.chat_sessions / _flush_idle_chat_queues /
        # _broadcast_conv_activity resolve to it (FC-2: without the binding a
        # stuck session in a non-default project is never reaped and its queue
        # never idle-flushed, so the conv looks dead forever).
        self._sweep("tick")

    def _emit_chat_error(self, conv: str, *, reason: str, text: str) -> None:
        """One `chat.error` into the conv, persisted + broadcast.

        Deliberately its own event type, not a `chat.assistant.final`:
        the briefing's history section only reads user/assistant events,
        so a failure notice never becomes something the next turn has to
        read as if the agent had said it."""
        try:
            self.daemon.hub.broadcast(
                _append_timeline(
                    self.daemon.paths,
                    {
                        "type": "chat.error",
                        "conv": conv,
                        "author": getattr(self.daemon, "identity", "daemon"),
                        "reason": reason,
                        "text": text,
                    },
                )
            )
        except Exception as e:  # noqa: BLE001 — never break the sweep
            _log(f"chat-reaper: chat.error emit failed for {conv}: {e}")

    def _sweep(self, source: str) -> None:
        # Phase 1: subprocess-died-without-done sweep.
        reaped = self.daemon.chat_sessions.reap_dead()
        for conv, reason in reaped:
            _log(f"chat-reaper: reaped conv={conv} reason={reason} source={source}")
            # ORC0 — only ONE of the three reap reasons means the operator
            # got no answer. `done-set-but-slot-held` and `runner-missing`
            # are the opposite: the runner finished (that is what set
            # `done`) and the slot was simply released a beat late, so the
            # final is already in the thread. Telling the operator "the
            # turn ended without a reply" underneath a turn that answered
            # is REL1 crying wolf — observed 2026-09-21 on the demo-clone
            # orchestrator, 4 seconds after it posted its reply. The slot
            # still gets popped and conv.activity still goes false; the
            # only thing suppressed is the bubble.
            if reason == "subprocess-exited":
                self._emit_chat_error(
                    conv,
                    reason=reason,
                    text=(
                        "The turn ended without a reply — the CLI process"
                        f" exited before answering ({reason}). Nothing was lost"
                        " on the daemon side: resend the message to try again."
                    ),
                )
            _debug_emit(
                "chat-session.reaped",
                msg=f"reaped {conv} ({reason})",
                lvl="warn",
                conv=conv,
                data={"reason": reason, "source": source},
            )
            # Tell every connected cockpit the conv is no longer live.
            # Uses the same broadcast helper as the normal final path.
            try:
                self.daemon._broadcast_conv_activity(conv, live_override=False)
            except Exception as e:
                _log(f"chat-reaper: conv.activity broadcast failed for {conv}: {e}")
        # Phase 2: hard-timeout sweep — if a session has been running
        # for HARD_TIMEOUT_SECS straight without exiting, treat it as
        # stuck. The subprocess is still alive but going nowhere; this
        # catches deadlocks in claude-code that wouldn't trip the
        # "subprocess exited" check.
        now = time.time()
        with self.daemon.chat_sessions._lock:
            entries = list(self.daemon.chat_sessions._s.items())
        for conv, sess in entries:
            runner = sess.get("runner")
            if runner is None:
                continue
            started_at = getattr(runner, "_started_at", None)
            if started_at is None:
                continue
            if now - started_at < self.HARD_TIMEOUT_SECS:
                continue
            _log(
                f"chat-reaper: hard-timeout conv={conv} "
                f"runtime={int(now - started_at)}s — cancelling"
            )
            _debug_emit(
                "chat-session.reaped",
                msg=f"hard-timeout {conv} after {int(now - started_at)}s",
                lvl="warn",
                conv=conv,
                data={
                    "reason": "hard-timeout",
                    "source": source,
                    "runtime_secs": int(now - started_at),
                },
            )
            self._emit_chat_error(
                conv,
                reason="hard-timeout",
                text=(
                    "The turn was cancelled after"
                    f" {int(now - started_at) // 60} minutes without"
                    " finishing — the process was alive but going nowhere."
                    " Resend, or split the work into smaller turns."
                ),
            )
            try:
                self.daemon.chat_sessions.cancel(conv)
            except Exception as e:
                _log(f"chat-reaper: cancel failed for {conv}: {e}")
            try:
                self.daemon._broadcast_conv_activity(conv, live_override=False)
            except Exception as e:
                _log(f"chat-reaper: hard-timeout broadcast failed for {conv}: {e}")
        # Phase 3 (py-1.14.6) — idle chat-queue flush. The disk queue
        # (ChatQueueManager) is normally drained by the on_idle hook on
        # turn-COMPLETION. But a conv can hold queued items while idle
        # with no on_idle ever firing — daemon restart / self-update
        # re-exec (in-memory ChatSessions + its _wait thread gone), a
        # session reaped in Phase 1 above (pops the slot without firing
        # on_idle), or an enqueue into an already-idle conv. Those queues
        # sit forever ("N WAITING · runs after the current turn" with no
        # current turn). Flushing a head re-registers on_idle, so the
        # chain resumes. Runs on the boot sweep (resumes queues stranded
        # by the update) and every tick (safety net). Operator field
        # report 2026-06-13 (IKA cluster): queue stuck at 2 WAITING after
        # the daemon was updated mid-session.
        try:
            flushed = self.daemon._flush_idle_chat_queues()
            if flushed:
                _log(f"chat-reaper: flushed {flushed} idle queue(s) source={source}")
        except Exception as e:
            _log(f"chat-reaper: idle-queue flush failed ({e})")
