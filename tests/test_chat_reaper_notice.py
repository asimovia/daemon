"""test_chat_reaper_notice.py — ORC0: the reaper must not cry wolf.

REL1 (py-1.35.27) made every reaped session announce itself in the chat,
so a dead turn stops being invisible. But `reap_dead()` reports THREE
reasons and only one of them means "nobody answered":

  - `subprocess-exited`      → the process died without setting `done`:
                               there is no final, the operator is waiting
                               for something that will never come.
  - `done-set-but-slot-held` → `done` IS set, i.e. the runner finished and
                               emitted its final; the slot was merely
                               released a beat late.
  - `runner-missing`         → no runner attached to the slot at all.

Observed 2026-09-21 on the demo-clone orchestrator: it posted its reply at
15:10:46 and four seconds later the thread showed "The turn ended without
a reply", which is exactly the kind of false alarm that makes a real one
unreadable.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatreaper import ChatSessionReaper  # noqa: E402


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _Sessions:
    """Returns a scripted reap list; holds no live sessions afterwards."""

    def __init__(self, reaped: List[tuple]) -> None:
        self._reaped = reaped
        self._s: Dict[str, Any] = {}
        import threading

        self._lock = threading.Lock()

    def reap_dead(self) -> List[tuple]:
        return self._reaped


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = root / ".runtime"
        self.timeline_dir = root / "timeline"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.timeline_dir.mkdir(parents=True, exist_ok=True)


class _Daemon:
    def __init__(self, root: Path, reaped: List[tuple]) -> None:
        self.paths = _Paths(root)
        self.hub = _Hub()
        self.identity = "test-daemon"
        self.chat_sessions = _Sessions(reaped)
        self.activity: List[str] = []

    def _broadcast_conv_activity(self, conv: str, live_override: bool = True) -> None:
        self.activity.append(conv)

    def _flush_idle_chat_queues(self) -> None:  # phase 3 no-op
        pass


def _errors(hub: _Hub) -> List[Dict[str, Any]]:
    return [e for e in hub.events if e.get("type") == "chat.error"]


def test_a_turn_that_never_answered_is_announced(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, [("c1", "subprocess-exited")])
    ChatSessionReaper(d)._sweep("test")
    errs = _errors(d.hub)
    assert len(errs) == 1
    assert errs[0]["conv"] == "c1"
    assert "without a reply" in errs[0]["text"]


def test_a_late_released_slot_says_nothing(tmp_path: Path) -> None:
    """`done` was set — the final is already in the thread."""
    d = _Daemon(tmp_path, [("c1", "done-set-but-slot-held")])
    ChatSessionReaper(d)._sweep("test")
    assert _errors(d.hub) == []
    # The slot housekeeping still happens: the cockpit is told the conv
    # is no longer live.
    assert d.activity == ["c1"]


def test_a_missing_runner_says_nothing(tmp_path: Path) -> None:
    d = _Daemon(tmp_path, [("c1", "runner-missing")])
    ChatSessionReaper(d)._sweep("test")
    assert _errors(d.hub) == []
    assert d.activity == ["c1"]
