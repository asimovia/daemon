"""test_reader_head_flush.py — DM-CLI-10 regression.

Codex emits its whole reply as ONE TextDelta (no token streaming).
When that single delta contains no newline, the LAL2 anchor-head
buffer holds it forever waiting for a first line that never comes —
and the turn finalised with EMPTY text even though the reply arrived
intact (exit=0, no error, daemon-only because standalone parser
tests never exercise the reader loop's buffering).

The finalize path must flush an unresolved head buffer once the
stream is over (no more fragments can arrive). A turn with genuinely
no text must still finalise empty.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daemon as d  # type: ignore[import-not-found]  # noqa: E402


class _FakeHub:
    def broadcast(self, *_a: Any, **_k: Any) -> None:
        pass


class _FakeProc:
    """A child that already produced its stdout lines, then exited 0."""

    def __init__(self, lines: list[bytes], code: int = 0) -> None:
        self.stdout = lines
        self._code = code

    def wait(self, timeout: Any = None) -> int:
        return self._code

    def poll(self) -> int:
        return self._code


def _runner(**kw: Any) -> Any:
    return d.ChatRunner(
        paths=d.Paths(Path("/tmp")),
        cluster=object.__new__(d.Cluster),  # unused by the path under test
        hub=_FakeHub(),
        identity="i",
        conv="c",
        prompt="p",
        daemon=None,
        **kw,
    )


# Codex's exact wire shapes for a short text reply (observed live,
# codex-cli 0.154.0): one agent_message delta with NO trailing
# newline, then turn.completed carrying usage but no text.
CODEX_SHORT_REPLY = [
    b'{"type":"thread.started","thread_id":"thread_1"}\n',
    b'{"type":"turn.started"}\n',
    b'{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"CODEX_DAEMON_OK_1"}}\n',
    b'{"type":"turn.completed","usage":{"input_tokens":18293,"cached_input_tokens":6912,"output_tokens":9}}\n',
]


def test_single_delta_no_newline_finalises_with_text(monkeypatch: Any) -> None:
    r = _runner(client="codex")
    r.proc = _FakeProc(CODEX_SHORT_REPLY, code=0)
    finals: list[str] = []
    monkeypatch.setattr(r, "_emit_final", finals.append)
    r._reader_loop()
    assert finals == ["CODEX_DAEMON_OK_1"]


def test_empty_turn_stays_empty(monkeypatch: Any) -> None:
    r = _runner(client="codex")
    r.proc = _FakeProc(
        [
            b'{"type":"thread.started","thread_id":"thread_1"}\n',
            b'{"type":"turn.started"}\n',
            b'{"type":"turn.completed"}\n',
        ],
        code=0,
    )
    finals: list[str] = []
    monkeypatch.setattr(r, "_emit_final", finals.append)
    r._reader_loop()
    assert finals == [""]
