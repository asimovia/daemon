"""chatreaper.py — ChatSessionReaper — stuck-live session sweeper.

Extracted from chat.py (daemon-architecture-v2 Phase 3d).

LT-1 (initiative `long-turns`, 2026-09-23) rewrote the hard-timeout
sweep. It used to cancel ANY turn whose wall-clock runtime passed 30
minutes, with no liveness check whatsoever — the docstring claimed "the
alive-pid check comes first", but that check belongs to Phase 1 and
never ran here. So a turn streaming a tool call every five seconds and
a turn deadlocked since minute two were killed identically, at 30:00.

The operator's demo-clone developer hit it twelve times in three days.
The clearest instance: conv `general-09222211` emitted a `tool.result`
at 00:00:35.077Z and was cancelled at 00:00:36.904Z as "alive but going
nowhere" — 1.8 seconds of "nowhere". The turn was supervising an
11-hour training job.

What replaces it: a turn is alive while it makes PROGRESS. Two
independent signals, either one enough:

  * stream events — any delta / tool.use / tool.result bumps
    `runner._last_progress_at`;
  * CPU — the child's whole process group burning cycles, which is the
    only evidence available while the turn is blocked inside ONE long
    tool call (a `Bash` running a training script emits tool.use and
    then nothing at all until it returns, sometimes hours later).

Only silence on BOTH means stuck, and how long "silent" is allowed to
last depends on what the turn is in the middle of (LT-6): inside a tool
call it is 45 minutes, because a `Bash` waiting on a slow upload or a
remote build is doing exactly what it was asked; between steps, waiting
on the model, it is 10 minutes, because that round-trip is minutes at
the outside and longer silence is a hung call rather than thinking.

Duration alone never reaps anything; `ABSOLUTE_MAX_SECS` is a 24-hour
backstop so nothing is literally immortal."""

from __future__ import annotations


import subprocess
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

from sweeper import ProjectSweeper
from utils import _append_timeline, _debug_emit, _iso_now, _log


def _cpu_secs_by_pgroup() -> Dict[int, float]:
    """{process-group id: total CPU seconds} for every process alive.

    One `ps` per tick (~5 ms), not one per session: the caller may be
    watching a dozen convs. Every runner is spawned with
    `start_new_session=True`, so its pid IS its process-group id and the
    group holds the whole tree the turn created — which is the point: the
    CLI can be idle while the python it launched pins a GPU.

    Returns an empty dict on any failure; the caller must treat "no CPU
    data" as "no opinion", never as "not running"."""
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pgid=,time="],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if out.returncode != 0:
            return {}
    except Exception:  # noqa: BLE001 — a probe must never break the sweep
        return {}
    acc: Dict[int, float] = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pgid = int(parts[0])
        except ValueError:
            continue
        secs = _parse_ps_time(parts[1])
        if secs is None:
            continue
        acc[pgid] = acc.get(pgid, 0.0) + secs
    return acc


def _parse_ps_time(raw: str) -> Optional[float]:
    """`ps` TIME → seconds. Accepts `MM:SS.CC`, `HH:MM:SS`, `D-HH:MM:SS`."""
    raw = (raw or "").strip()
    if not raw:
        return None
    days = 0.0
    if "-" in raw:
        head, _, raw = raw.partition("-")
        try:
            days = float(head)
        except ValueError:
            return None
    bits = raw.split(":")
    if len(bits) > 3:
        return None
    total = 0.0
    try:
        for b in bits:
            total = total * 60.0 + float(b)
    except ValueError:
        return None
    return total + days * 86400.0


if TYPE_CHECKING:
    pass


def _runner_action(runner: Any) -> Optional[Dict[str, Any]]:
    """BT-16 — the runner's current action, tolerant of test doubles."""
    fn = getattr(runner, "current_action", None)
    try:
        return fn() if callable(fn) else None
    except Exception:  # noqa: BLE001
        return None


def _runner_counts(runner: Any) -> Dict[str, int]:
    """BT-20 — the runner's tool calls by name, tolerant of test doubles."""
    fn = getattr(runner, "action_counts", None)
    try:
        out = fn() if callable(fn) else {}
        return out if isinstance(out, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _reaper_preview(text: str, cap: int) -> str:
    """One line, at most `cap` chars — for naming a message in a notice."""
    one = " ".join((text or "").split())
    return one if len(one) <= cap else one[: cap - 1] + "…"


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
    # LT-6 — how long a turn may show NO sign of life at all (no stream
    # event AND no CPU anywhere in its process group) before we call it
    # stuck. Two thresholds, because "silent" means different things
    # depending on what the turn is in the middle of. Operator, 2026-09-27:
    # "if agent is executing something, we shouldn't stop it, if not, we
    # can maybe end before, but I need to execute things and evaluate
    # them, independently on how long this does take."
    #
    # INSIDE A TOOL CALL — a `Bash` waiting on a slow upload, a remote
    # build, a network fetch, a database restore. It emits nothing and may
    # burn no CPU locally for a long time and still be doing exactly what
    # it was asked. Erring long here costs a stale spinner; erring short
    # costs the work.
    IDLE_IN_TOOL_SECS = 60 * 45  # 45 minutes
    #
    # NO TOOL OPEN — the turn is between steps, waiting on the model. That
    # round-trip is minutes at the outside, so total silence for much
    # longer is a hung call, not thinking. Shorter on purpose: this is the
    # case where reaping early gives the operator a resend instead of a
    # spinner that will never resolve.
    IDLE_WAITING_SECS = 60 * 10  # 10 minutes
    # Backstop so nothing is immortal if both probes somehow lie. Not a
    # work budget — a turn legitimately supervising a long job is
    # expected to live for hours.
    ABSOLUTE_MAX_SECS = 60 * 60 * 24  # 24 hours
    # Below this, a CPU delta is noise (the CLI's own poll loop), not work.
    CPU_MOVED_SECS = 1.0

    def on_start(self) -> None:
        # LT-1 — per-conv CPU bookkeeping: last observed total for the
        # process group, and when it last moved. Seeded lazily; pruned
        # each sweep so a finished conv leaves nothing behind.
        self._cpu_seen: Dict[str, float] = {}
        self._cpu_moved_at: Dict[str, float] = {}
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

    def _emit_conv_progress(
        self,
        conv: str,
        runner: object,
        *,
        runtime: float,
        idle_stream: float,
        mono: float,
    ) -> None:
        """LT-2 — one `conv.progress` per live turn per tick.

        Broadcast only, never persisted: this is "what is happening right
        now", and a 4-hour turn would otherwise write 480 timeline events
        saying nothing. A cockpit that reconnects gets the same numbers
        from `turn_snapshot`.

        It exists because the cockpit had no idea what a working agent was
        doing and filled the gap with a rotating list of invented verbs
        ("Reviewing the roadmap…", "Catching its breath…"). Those look like
        progress while telling the operator nothing — and read as a lie
        when the agent has in fact been inside one `Bash` call for forty
        minutes. `phase` + `tool` + `tool_secs` are the truth instead."""
        tool = getattr(runner, "_open_tool", None)
        tool_at = getattr(runner, "_open_tool_at", None)
        if tool:
            phase = "tool"
        elif idle_stream < 5.0:
            phase = "streaming"
        else:
            phase = "waiting"
        try:
            self.daemon.hub.broadcast(
                {
                    "type": "conv.progress",
                    "conv": conv,
                    "ts": _iso_now(),
                    "elapsed_secs": int(runtime),
                    "idle_secs": int(idle_stream),
                    "phase": phase,
                    "tool": tool,
                    "tool_secs": int(mono - tool_at) if tool and tool_at else None,
                    # BT-16 — {tool, target, since}: what the open tool call
                    # is working on (file / command head / URL, ≤80 chars).
                    "current_action": _runner_action(runner),
                    "action_counts": _runner_counts(runner),
                    "tool_calls": int(getattr(runner, "tool_calls_count", 0) or 0),
                    "deltas": int(getattr(runner, "deltas_seen", 0) or 0),
                }
            )
        except Exception as e:  # noqa: BLE001 — observability never reaps
            _log(f"chat-reaper: conv.progress emit failed for {conv}: {e}")

    def _sweep(self, source: str) -> None:
        # Lazy init — a test (or a subclass that overrides on_start) may
        # reach _sweep without the boot hook having run.
        if not hasattr(self, "_cpu_seen"):
            self._cpu_seen = {}
            self._cpu_moved_at = {}
        # Phase 1: subprocess-died-without-done sweep.
        reaped = self.daemon.chat_sessions.reap_dead()
        for conv, reason in reaped:
            _log(f"chat-reaper: reaped conv={conv} reason={reason} source={source}")
            # ORC0/LT-5 — only ONE of the FOUR reap reasons means the
            # operator got no answer.
            #
            # `done-set-but-slot-held` and `runner-missing` are the
            # opposite: the runner finished (that is what set `done`) and
            # the slot was released a beat late, so the final is already in
            # the thread. ORC0 silenced those on 2026-09-21 after the
            # demo-clone orchestrator was told "the turn ended without a
            # reply" four seconds after posting one.
            #
            # LT-5 — `subprocess-exited` had the SAME defect and ORC0 did
            # not catch it, because the check was "is `done` set" and
            # `done` is set at the very END of the reader loop: after the
            # final is broadcast there are still seconds of usage
            # accounting, anchor handling, task resolution and
            # auto-archive, and the subprocess has already exited
            # throughout. Two more false alarms on 2026-09-26 (0.3 s and
            # 2.2 s after real answers of 3,647 chars and a full report).
            # `reap_dead` now distinguishes the case by the runner's
            # `final_emitted` flag, so the notice fires only when the
            # process really did die with nothing said.
            #
            # In every suppressed case the slot is still popped and
            # conv.activity still goes false; the only thing suppressed is
            # the bubble.
            take = getattr(self.daemon.chat_sessions, "take_reaped_info", None)
            info = take(conv) if take is not None else {}
            if reason == "subprocess-exited":
                # BT-15 — name what the dead turn was answering: after a
                # merge that is several messages, and "resend the message"
                # does not tell the operator which ones.
                asked = _reaper_preview(str(info.get("prompt") or ""), 400)
                self._emit_chat_error(
                    conv,
                    reason=reason,
                    text=(
                        "The turn ended without a reply — the CLI process"
                        f" exited before answering ({reason})."
                        + (f" It was answering: «{asked}»." if asked else "")
                        + " Resend it to try again."
                    ),
                )
            pending = [m for m in (info.get("pending_msgs") or []) if m and m[1]]
            if pending:
                # BT-15 — messages merged in for the NEXT turn go down with
                # the slot. Say so, one by one, instead of losing them.
                listed = " · ".join(f"«{_reaper_preview(t, 200)}»" for _, t in pending)
                self._emit_chat_error(
                    conv,
                    reason="follow-up-lost",
                    text=(
                        f"{len(pending)} message(s) that arrived during that turn did"
                        f" not run: {listed}. Resend them."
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
        # Phase 2 (LT-1): STUCK sweep — silence, not duration.
        #
        # A turn is alive while it makes progress. Two signals, either
        # one sufficient: stream events (`runner._last_progress_at`,
        # bumped by the reader loop) and CPU burned anywhere in the
        # child's process group (the only evidence there IS while the
        # turn sits inside one long tool call). We reap only when BOTH
        # have been silent for the budget that fits what it is doing.
        #
        # This phase also emits `conv.progress` for every live turn, so
        # the cockpit can say what the agent is actually doing rather
        # than rotate decorative verbs at it.
        now = time.time()
        mono = time.monotonic()
        # ONE reaper instance sweeps EVERY project in turn (ProjectSweeper),
        # so the CPU bookkeeping has to be namespaced by project. Keyed by
        # conv alone, project A's prune below would evict project B's
        # entries every tick; B would then re-seed as "CPU just moved" on
        # its own sweep, its idle_cpu would never grow past zero, and a
        # genuinely hung turn would live forever. Conv ids are only unique
        # within a project.
        pkey = str(getattr(getattr(self.daemon, "paths", None), "root", ""))
        with self.daemon.chat_sessions._lock:
            entries = list(self.daemon.chat_sessions._s.items())
        cpu_by_pg = _cpu_secs_by_pgroup() if entries else {}
        live_convs = set()
        for conv, sess in entries:
            runner = sess.get("runner")
            if runner is None:
                continue
            started_at = getattr(runner, "_started_at", None)
            if started_at is None:
                continue
            key = f"{pkey}\x00{conv}"
            live_convs.add(key)
            runtime = now - started_at
            # Stream silence. Runners from before LT-1 (mid-upgrade) have
            # no stamp; fall back to spawn time so they behave as before.
            last_progress = getattr(runner, "_last_progress_at", None)
            idle_stream = mono - last_progress if last_progress else runtime

            # CPU movement for the whole process group. `pid` is the group
            # leader (spawned with start_new_session=True).
            pid = getattr(runner, "pid", None)
            cpu_now = cpu_by_pg.get(pid) if pid else None
            if cpu_now is None:
                # No reading: either ps failed or the group is gone. Say
                # nothing rather than vote "dead" — Phase 1 owns "the
                # process exited", and a failed probe must not reap.
                idle_cpu = self._cpu_moved_at.get(key)
                idle_cpu = mono - idle_cpu if idle_cpu else 0.0
            else:
                prev = self._cpu_seen.get(key)
                if prev is None or cpu_now > prev + self.CPU_MOVED_SECS:
                    self._cpu_moved_at[key] = mono
                self._cpu_seen[key] = cpu_now
                idle_cpu = mono - self._cpu_moved_at.get(key, mono)

            self._emit_conv_progress(
                conv,
                runner,
                runtime=runtime,
                idle_stream=idle_stream,
                mono=mono,
            )

            # LT-6 — the budget depends on what the turn is in the middle
            # of. Both signals must be silent for it either way: CPU
            # anywhere in the process group still means "working", whatever
            # phase the stream says it is in.
            in_tool = bool(getattr(runner, "_open_tool", None))
            budget = self.IDLE_IN_TOOL_SECS if in_tool else self.IDLE_WAITING_SECS
            stuck = idle_stream >= budget and idle_cpu >= budget
            over_cap = runtime >= self.ABSOLUTE_MAX_SECS
            if not stuck and not over_cap:
                continue

            mins = int(idle_stream) // 60
            if over_cap and not stuck:
                reason = "absolute-max"
                text = (
                    f"The turn was cancelled after {int(runtime) // 3600} hours."
                    " That is the daemon's absolute ceiling for a single turn,"
                    " not a work budget — the turn was still showing signs of"
                    " life. If the work really needs longer, run it as a job"
                    " (POST /jobs) and let a turn supervise it."
                )
            else:
                reason = "stuck"
                where = (
                    f"inside a `{getattr(runner, '_open_tool', None)}` call"
                    if in_tool
                    else "waiting on the model"
                )
                text = (
                    f"The turn was cancelled: {where}, it produced no output"
                    f" and burned no CPU for {mins} minutes, so the process"
                    " was hung rather than busy. A turn that keeps working is"
                    " never cancelled for taking long. Resend to try again."
                )
            _log(
                f"chat-reaper: {reason} conv={conv} runtime={int(runtime)}s "
                f"idle_stream={int(idle_stream)}s idle_cpu={int(idle_cpu)}s "
                f"— cancelling"
            )
            _debug_emit(
                "chat-session.reaped",
                msg=f"{reason} {conv} after {int(idle_stream)}s idle",
                lvl="warn",
                conv=conv,
                data={
                    "reason": reason,
                    "source": source,
                    "runtime_secs": int(runtime),
                    "idle_stream_secs": int(idle_stream),
                    "idle_cpu_secs": int(idle_cpu),
                    "budget_secs": int(budget),
                    "in_tool": in_tool,
                    # BT-16 — {tool, target, since}: what the open tool call
                    # is working on (file / command head / URL, ≤80 chars).
                    "current_action": _runner_action(runner),
                    "tool_calls": int(getattr(runner, "tool_calls_count", 0) or 0),
                },
            )
            self._emit_chat_error(conv, reason=reason, text=text)
            # LT-1 — tell the runner it was us, so its own finalize path
            # does not post a second "exited with code 143" on top.
            try:
                runner._reaped_reason = reason
            except Exception:  # noqa: BLE001 — never break the sweep
                pass
            try:
                self.daemon.chat_sessions.cancel(conv)
            except Exception as e:
                _log(f"chat-reaper: cancel failed for {conv}: {e}")
            try:
                self.daemon._broadcast_conv_activity(conv, live_override=False)
            except Exception as e:
                _log(f"chat-reaper: stuck broadcast failed for {conv}: {e}")
        # Drop bookkeeping for convs of THIS project that are no longer
        # live. Other projects' keys are left alone — see `pkey` above.
        stale = [
            k
            for k in self._cpu_seen
            if k.startswith(f"{pkey}\x00") and k not in live_convs
        ]
        for gone in stale:
            self._cpu_seen.pop(gone, None)
            self._cpu_moved_at.pop(gone, None)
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
        # BT-11 — delegated sessions (`mb-*`, an agent-started Orchestrator)
        # that are idle and hold no open request leave the rail. The runner
        # closes them at turn end; this catches what predates that rule or
        # was stranded by a restart (the boot sweep) and anything a race
        # left behind. Runs after the queue flush so a session that just got
        # a queued turn is live again and is skipped.
        try:
            sweep = getattr(self.daemon, "_sweep_idle_delegated_sessions", None)
            closed = sweep() if sweep is not None else 0
            if closed:
                _log(
                    f"chat-reaper: closed {closed} idle member session(s) source={source}"
                )
        except Exception as e:
            _log(f"chat-reaper: member-session sweep failed ({e})")
