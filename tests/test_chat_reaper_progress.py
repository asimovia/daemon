"""test_chat_reaper_progress.py — LT-1/LT-2: a turn lives while it works.

Before this, `ChatSessionReaper` cancelled every turn whose WALL-CLOCK
runtime passed 30 minutes. No liveness check ran at all, so the sweep
could not tell a deadlock from an agent supervising an 11-hour training
job — and on demo-clone it killed the latter twelve times in three days.
The sharpest case, conv `general-09222211`: a `tool.result` landed at
00:00:35.077Z and the reaper cancelled it at 00:00:36.904Z for being
"alive but going nowhere".

These tests pin the replacement: progress decides, duration does not.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatreaper import ChatSessionReaper, _parse_ps_time  # noqa: E402


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _Runner:
    """Just the attributes the sweep reads off a real ChatRunner."""

    def __init__(
        self,
        *,
        runtime_secs: float,
        idle_secs: float,
        pid: int = 424242,
        tool: Optional[str] = None,
    ) -> None:
        self.pid = pid
        self._started_at = time.time() - runtime_secs
        self._last_progress_at = time.monotonic() - idle_secs
        self._open_tool = tool
        self._open_tool_at = time.monotonic() - idle_secs if tool else None
        self.tool_calls_count = 7
        self.deltas_seen = 120
        self._reaped_reason: Optional[str] = None
        self.cancelled = False


class _Sessions:
    def __init__(self, live: Dict[str, _Runner]) -> None:
        self._s: Dict[str, Dict[str, Any]] = {
            conv: {"runner": r, "pending": []} for conv, r in live.items()
        }
        self._lock = threading.Lock()
        self.cancelled: List[str] = []

    def reap_dead(self) -> List[tuple]:
        return []

    def cancel(self, conv: str) -> None:
        self.cancelled.append(conv)
        self._s.pop(conv, None)


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = root / ".runtime"
        self.timeline_dir = root / "timeline"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.timeline_dir.mkdir(parents=True, exist_ok=True)


class _Daemon:
    def __init__(self, root: Path, live: Dict[str, _Runner]) -> None:
        self.paths = _Paths(root)
        self.hub = _Hub()
        self.identity = "test-daemon"
        self.chat_sessions = _Sessions(live)

    def _broadcast_conv_activity(self, conv: str, live_override: bool = True) -> None:
        pass

    def _flush_idle_chat_queues(self) -> None:
        pass


def _reaper(d: _Daemon, cpu: Dict[int, float]) -> ChatSessionReaper:
    r = ChatSessionReaper(d)
    r._cpu_seen = {}
    r._cpu_moved_at = {}
    # Freeze the CPU probe: these tests are about the DECISION, not ps.
    import chatreaper

    chatreaper._cpu_secs_by_pgroup = lambda: dict(cpu)  # type: ignore[assignment]
    return r


def _key(d: _Daemon, conv: str) -> str:
    """The reaper namespaces its CPU bookkeeping by project — one instance
    sweeps every project in turn, so a bare conv id is not unique."""
    return f"{d.paths.root}\x00{conv}"


def _errors(d: _Daemon) -> List[Dict[str, Any]]:
    return [e for e in d.hub.events if e.get("type") == "chat.error"]


def _progress(d: _Daemon) -> List[Dict[str, Any]]:
    return [e for e in d.hub.events if e.get("type") == "conv.progress"]


# ── the regression this initiative exists for ───────────────────────


def test_a_streaming_turn_survives_far_past_the_old_30_minute_wall(
    tmp_path: Path,
) -> None:
    """Four hours in, output 2 s ago. The old sweep killed this at 30:00."""
    d = _Daemon(tmp_path, {"c1": _Runner(runtime_secs=4 * 3600, idle_secs=2)})
    _reaper(d, {424242: 900.0})._sweep("test")
    assert d.chat_sessions.cancelled == []
    assert _errors(d) == []


def test_a_turn_silent_inside_one_long_tool_survives_while_it_burns_cpu(
    tmp_path: Path,
) -> None:
    """A `Bash` running a training script emits NOTHING until it returns.

    Stream silence alone can therefore never mean "stuck" — the process
    group burning CPU is the only evidence there is, and it is enough.
    """
    d = _Daemon(
        tmp_path,
        {"c1": _Runner(runtime_secs=9000, idle_secs=3600, tool="Bash")},
    )
    r = _reaper(d, {424242: 100.0})
    r._sweep("first")  # seeds the CPU baseline
    import chatreaper

    chatreaper._cpu_secs_by_pgroup = lambda: {424242: 700.0}  # burned 10 min
    r._sweep("second")
    assert d.chat_sessions.cancelled == []
    assert _errors(d) == []


def test_a_turn_silent_on_both_signals_is_reaped_as_stuck(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, {"c1": _Runner(runtime_secs=3600, idle_secs=3600)})
    r = _reaper(d, {424242: 100.0})
    r._sweep("first")
    r._cpu_moved_at[_key(d, "c1")] = time.monotonic() - 3600  # CPU flat for an hour
    r._sweep("second")
    assert d.chat_sessions.cancelled == ["c1"]
    errs = _errors(d)
    assert len(errs) == 1
    assert errs[0]["reason"] == "stuck"
    assert "produced no output" in errs[0]["text"]
    assert "burned no CPU" in errs[0]["text"]
    # The message must not imply that taking long is itself the offence:
    # that is the belief the old one taught the operator.
    assert "never cancelled for taking" in errs[0]["text"]


def test_the_reaped_runner_is_marked_so_it_does_not_report_twice(
    tmp_path: Path,
) -> None:
    """Cancel = SIGTERM = exit 143, which the runner's own finalize path
    would otherwise announce as a second, unrelated-looking failure 0.35 s
    after the reaper's."""
    runner = _Runner(runtime_secs=3600, idle_secs=3600)
    d = _Daemon(tmp_path, {"c1": runner})
    r = _reaper(d, {424242: 100.0})
    r._sweep("first")
    r._cpu_moved_at[_key(d, "c1")] = time.monotonic() - 3600
    r._sweep("second")
    assert runner._reaped_reason == "stuck"


def test_a_missing_cpu_reading_never_votes_to_reap(tmp_path: Path) -> None:
    """`ps` failing, or the group already gone, must not look like death:
    Phase 1 owns "the process exited"."""
    d = _Daemon(tmp_path, {"c1": _Runner(runtime_secs=4 * 3600, idle_secs=4 * 3600)})
    r = _reaper(d, {})  # no reading for this pgid at all
    r._sweep("first")
    r._sweep("second")
    assert d.chat_sessions.cancelled == []


def test_the_absolute_ceiling_still_exists(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, {"c1": _Runner(runtime_secs=25 * 3600, idle_secs=1)})
    _reaper(d, {424242: 9999.0})._sweep("test")
    assert d.chat_sessions.cancelled == ["c1"]
    errs = _errors(d)
    assert errs[0]["reason"] == "absolute-max"
    # It must point at the right tool rather than just scold.
    assert "run it as a job" in errs[0]["text"]


# ── LT-6 · the budget depends on what the turn is in the middle of ──


def test_a_silent_tool_call_gets_a_long_budget(tmp_path: Path) -> None:
    """A `Bash` waiting on a slow upload or a remote build emits nothing
    and may burn no local CPU, and is doing exactly what it was asked.
    Twenty minutes of that used to be a kill; now it is not even close."""
    d = _Daemon(
        tmp_path,
        {"c1": _Runner(runtime_secs=3600, idle_secs=25 * 60, tool="Bash")},
    )
    r = _reaper(d, {424242: 100.0})
    r._sweep("first")
    r._cpu_moved_at[_key(d, "c1")] = time.monotonic() - 25 * 60
    r._sweep("second")
    assert d.chat_sessions.cancelled == []


def test_the_same_silence_with_no_tool_open_is_reaped(tmp_path: Path) -> None:
    """Between steps the turn is waiting on a model round-trip — minutes at
    the outside. Longer total silence is a hung call, and reaping it gives
    the operator a resend instead of a spinner that never resolves."""
    d = _Daemon(tmp_path, {"c1": _Runner(runtime_secs=3600, idle_secs=25 * 60)})
    r = _reaper(d, {424242: 100.0})
    r._sweep("first")
    r._cpu_moved_at[_key(d, "c1")] = time.monotonic() - 25 * 60
    r._sweep("second")
    assert d.chat_sessions.cancelled == ["c1"]
    assert "waiting on the model" in _errors(d)[0]["text"]


def test_a_tool_call_burning_cpu_is_never_reaped_on_either_budget(
    tmp_path: Path,
) -> None:
    """CPU anywhere in the process group means working, whatever the
    stream says. This is the training-job case LT-1 exists for."""
    d = _Daemon(
        tmp_path,
        {"c1": _Runner(runtime_secs=6 * 3600, idle_secs=5 * 3600, tool="Bash")},
    )
    r = _reaper(d, {424242: 100.0})
    r._sweep("first")
    import chatreaper

    chatreaper._cpu_secs_by_pgroup = lambda: {424242: 9000.0}
    r._sweep("second")
    assert d.chat_sessions.cancelled == []


def test_the_message_names_the_tool_it_hung_in(tmp_path: Path) -> None:
    d = _Daemon(
        tmp_path,
        {"c1": _Runner(runtime_secs=4 * 3600, idle_secs=3 * 3600, tool="WebFetch")},
    )
    r = _reaper(d, {424242: 100.0})
    r._sweep("first")
    r._cpu_moved_at[_key(d, "c1")] = time.monotonic() - 3 * 3600
    r._sweep("second")
    assert "inside a `WebFetch` call" in _errors(d)[0]["text"]


# ── LT-2: the operator can see what the turn is doing ───────────────


def test_progress_names_the_tool_the_turn_is_blocked_in(tmp_path: Path) -> None:
    d = _Daemon(
        tmp_path,
        {"c1": _Runner(runtime_secs=2800, idle_secs=1500, tool="Bash")},
    )
    _reaper(d, {424242: 100.0})._sweep("test")
    (ev,) = _progress(d)
    assert ev["phase"] == "tool"
    assert ev["tool"] == "Bash"
    assert ev["tool_secs"] >= 1499
    assert ev["elapsed_secs"] >= 2799
    assert ev["tool_calls"] == 7


def test_progress_is_broadcast_only_never_persisted(tmp_path: Path) -> None:
    """A 4-hour turn would write ~480 timeline events saying nothing."""
    d = _Daemon(tmp_path, {"c1": _Runner(runtime_secs=60, idle_secs=1)})
    _reaper(d, {424242: 10.0})._sweep("test")
    assert len(_progress(d)) == 1
    written = list((tmp_path / "timeline").glob("*.jsonl"))
    assert written == []


def test_progress_distinguishes_streaming_from_waiting(tmp_path: Path) -> None:
    d = _Daemon(
        tmp_path,
        {
            "hot": _Runner(runtime_secs=60, idle_secs=1, pid=1),
            "cold": _Runner(runtime_secs=60, idle_secs=90, pid=2),
        },
    )
    _reaper(d, {1: 5.0, 2: 5.0})._sweep("test")
    by_conv = {e["conv"]: e for e in _progress(d)}
    assert by_conv["hot"]["phase"] == "streaming"
    assert by_conv["cold"]["phase"] == "waiting"


# ── LT-5 · reap_dead tells the two cases apart ─────────────────────


def test_reap_dead_distinguishes_answered_from_silent(tmp_path: Path) -> None:
    """The distinction the notice depends on, checked against the real
    `ChatSessions.reap_dead` rather than a scripted list."""
    import sys as _sys
    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    from chat import ChatSessions

    class _Proc:
        def poll(self):
            return 0  # exited

    class _R:
        def __init__(self, answered: bool) -> None:
            self.proc = _Proc()
            self.done = threading.Event()  # never set: still in the tail
            self.final_emitted = answered

    s = ChatSessions()
    s._s["answered"] = {"runner": _R(True), "pending": []}
    s._s["silent"] = {"runner": _R(False), "pending": []}

    by_conv = dict(s.reap_dead())

    assert by_conv["answered"] == "subprocess-exited-after-final"
    assert by_conv["silent"] == "subprocess-exited"
    # Both slots are freed either way — a held slot silently queues every
    # later dispatch, which is the failure reap_dead exists to prevent.
    assert s._s == {}


# ── the ps parser ───────────────────────────────────────────────────


def test_ps_time_formats() -> None:
    assert _parse_ps_time("0:42.70") == 42.7
    assert _parse_ps_time("146:19.96") == 146 * 60 + 19.96
    assert _parse_ps_time("2:03:04") == 2 * 3600 + 3 * 60 + 4
    assert _parse_ps_time("1-02:00:00") == 86400 + 2 * 3600
    assert _parse_ps_time("") is None
    assert _parse_ps_time("nonsense") is None


def test_one_projects_sweep_does_not_wipe_anothers_cpu_history(
    tmp_path: Path,
) -> None:
    """ONE reaper instance sweeps EVERY project in turn (ProjectSweeper).

    Keyed by conv alone, project A's prune evicted project B's entries on
    every tick; B re-seeded as "CPU just moved" on its own sweep, so its
    idle_cpu never grew past zero and a genuinely hung turn there would
    have lived forever. Conv ids are only unique within a project.
    """
    a = _Daemon(tmp_path / "a", {"c1": _Runner(runtime_secs=3600, idle_secs=3600)})
    b = _Daemon(
        tmp_path / "b", {"c1": _Runner(runtime_secs=3600, idle_secs=3600, pid=99)}
    )
    reaper = ChatSessionReaper(a)
    reaper._cpu_seen = {}
    reaper._cpu_moved_at = {}
    import chatreaper

    chatreaper._cpu_secs_by_pgroup = lambda: {424242: 100.0, 99: 100.0}

    # Alternate projects the way the real sweeper loop does.
    for _ in range(3):
        reaper.daemon = a
        reaper._sweep("tick")
        reaper.daemon = b
        reaper._sweep("tick")

    # Both projects kept their own baseline.
    assert _key(a, "c1") in reaper._cpu_seen
    assert _key(b, "c1") in reaper._cpu_seen

    # And a flat-CPU turn in the SECOND project still gets reaped.
    reaper._cpu_moved_at[_key(b, "c1")] = time.monotonic() - 3600
    reaper.daemon = b
    reaper._sweep("tick")
    assert b.chat_sessions.cancelled == ["c1"]
