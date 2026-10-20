"""HOTFIX py-1.42.2 — the reader loop survives turns that call tools.

py-1.42.0 shipped `_note_action` with a new signature and one call site
still passing the old arguments. The first tool call of EVERY turn raised
TypeError inside the reader thread; nobody drained the child's stdout, the
pipe filled and the agent blocked with zero CPU until the reaper killed it
45 minutes later (acme, 2026-09-29: seven Architect turns in a row). The
unit tests called `_note_action` directly and never ran a tool event
through the real loop — these do, with real CLI output.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daemon as d  # type: ignore[import-not-found]  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class _Hub:
    def __init__(self) -> None:
        self.events: list = []

    def broadcast(self, ev: Any, *_a: Any, **_k: Any) -> Any:
        self.events.append(ev)
        return ev


class _Proc:
    def __init__(self, lines: list[bytes]) -> None:
        self.stdout = lines

    def wait(self, timeout: Any = None) -> int:
        return 0

    def poll(self) -> int:
        return 0


def _run(client: str, lines: list[bytes], monkeypatch: Any, tmp_path: Path) -> Any:
    r = d.ChatRunner(
        paths=d.Paths(tmp_path),
        cluster=object.__new__(d.Cluster),
        hub=_Hub(),
        identity="i",
        conv="c",
        prompt="p",
        daemon=None,
        client=client,
    )
    r.proc = _Proc(lines)
    r._started_at = time.time()
    finals: list[str] = []
    monkeypatch.setattr(r, "_emit_final", finals.append)
    r._reader_loop()
    return r, finals


def test_a_muse_turn_with_tool_calls_finishes(monkeypatch: Any, tmp_path: Path) -> None:
    lines = (FIXTURES / "muse-1.1.1-tool.jsonl").read_bytes().splitlines(keepends=True)
    r, finals = _run("muse", lines, monkeypatch, tmp_path)
    assert len(finals) == 1
    assert (
        r.tool_calls_count >= 1
        and sum(r.action_counts().values()) == r.tool_calls_count
    )
    assert any(e.get("type") == "conv.progress" for e in r.hub.events)


CLAUDE_TOOL_TURN = [
    json.dumps(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "content_block": {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "Bash",
                    "input": {},
                },
            },
        }
    ).encode()
    + b"\n",
    json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {"command": "ls", "description": "List files"},
                    }
                ]
            },
        }
    ).encode()
    + b"\n",
    json.dumps(
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "a"}
                ]
            },
        }
    ).encode()
    + b"\n",
    json.dumps({"type": "result", "subtype": "success", "result": "listed"}).encode()
    + b"\n",
]


def test_a_claude_code_turn_with_a_tool_call_finishes(
    monkeypatch: Any, tmp_path: Path
) -> None:
    r, finals = _run("claude-code", CLAUDE_TOOL_TURN, monkeypatch, tmp_path)
    assert finals and finals[-1] == "listed"
    assert r.action_counts() == {"Bash": 1}


def test_a_failing_event_handler_never_stops_the_loop(
    monkeypatch: Any, tmp_path: Path
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise TypeError("bad call")

    monkeypatch.setattr(d.ChatRunner, "_note_action", boom)
    r, finals = _run("claude-code", CLAUDE_TOOL_TURN, monkeypatch, tmp_path)
    assert finals and finals[-1] == "listed"


def _text(t: str) -> bytes:
    return (
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": t},
                },
            }
        ).encode()
        + b"\n"
    )


def test_text_before_a_tool_call_is_flushed_before_the_tool_runs(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """LIVE2 — the 0.2 s throttle dropped the tail of a burst; the cockpit
    showed `…re-despliegue.⟦anchor` cut for the minutes a tool ran (acme,
    2026-10-14). The whole text must be out before the tool starts."""
    lines = [_text("Starting the sweep.\n"), _text(" Back soon.")] + CLAUDE_TOOL_TURN
    r, _ = _run("claude-code", lines, monkeypatch, tmp_path)
    deltas = [
        e["text"] for e in r.hub.events if e.get("type") == "chat.assistant.delta"
    ]
    assert deltas and deltas[-1].endswith("Back soon.")


def test_a_final_records_the_engine_that_produced_it(tmp_path: Path) -> None:
    """ENG1 — "who did I pay for this?" needs an answer per turn."""
    r = d.ChatRunner(
        paths=d.Paths(tmp_path),
        cluster=object.__new__(d.Cluster),
        hub=_Hub(),
        identity="i",
        conv="c",
        prompt="p",
        daemon=None,
        client="muse",
        model="opus",
    )
    r._emit_final("done")
    final = [e for e in r.hub.events if e.get("type") == "chat.assistant.final"][-1]
    assert (final["client"], final["model"]) == ("muse", "opus")
