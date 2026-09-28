"""test_followup_and_events.py — BT-14, BT-15, BT-16 (base-team).

BT-14: the self-update gates (version-watcher, /self-update, shutdown drain)
see live turns in EVERY project, not only the home one.

BT-15: a follow-up turn (the message that arrived mid-turn) runs in its OWN
project on its own pinned engine, the reaper does not kill the handover, and
if it dies anyway the messages are named in the thread. Plus the flat-bundle
alias bug behind `name '_atomic_write_json' is not defined`.

BT-16: the parent's thread records `delegate.sent / progress / report /
amended`, and live progress carries `current_action` {tool, target, since}.
"""

from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chatspawn  # noqa: E402
from anchorprogress import AnchorProgressMixin  # noqa: E402
from chat import ChatSessions  # noqa: E402
from chatread import ChatReadMixin  # noqa: E402
from chatreaper import ChatSessionReaper  # noqa: E402
from chatspawn import ChatSpawnMixin  # noqa: E402
from clidrivers.base import ToolInput, ToolResult, ToolUse  # noqa: E402
from clidrivers.claudecode import ClaudeCodeDriver  # noqa: E402
from convmeta import ConvMetaMixin  # noqa: E402
from lifecycle import LifecycleMixin  # noqa: E402
from paths import Paths  # noqa: E402
from runnerloop import RunnerLoopMixin  # noqa: E402
from selfupdate import VersionWatcher  # noqa: E402
from selfupdatesvc import SelfUpdateMixin  # noqa: E402
from test_session_lifecycle import _Fleet  # noqa: E402

DAEMON_DIR = Path(__file__).resolve().parents[1]


# ── helpers ──────────────────────────────────────────────────────────────


class _Runner:
    """Just enough of a ChatRunner for ChatSessions."""

    def __init__(self, prompt: str = "", proc_exit: Optional[int] = None) -> None:
        self.done = threading.Event()
        self.prompt = prompt
        self.stream_id = f"s_{id(self)}"
        self.proc = SimpleNamespace(poll=lambda: proc_exit)


def _ctx(pid: str, live: List[str]) -> SimpleNamespace:
    cs = ChatSessions()
    for conv in live:
        cs._s[conv] = {"runner": _Runner(), "pending": [], "cancelled": False}
    return SimpleNamespace(cluster=SimpleNamespace(id=pid), chat_sessions=cs)


class _Registry:
    def __init__(self, ctxs: List[SimpleNamespace]) -> None:
        self.ctxs = ctxs

    def built_contexts(self) -> List[SimpleNamespace]:
        return list(self.ctxs)


# ── BT-14 ────────────────────────────────────────────────────────────────


class _Machine(LifecycleMixin, SelfUpdateMixin):
    def __init__(self, ctxs: List[SimpleNamespace]) -> None:
        self._registry = _Registry(ctxs)
        self._ctx = ctxs[0]
        self.chat_sessions = ctxs[0].chat_sessions  # the HOME project only
        self.cluster = SimpleNamespace(data={})
        self.hub = SimpleNamespace(events=[], broadcast=lambda ev: None)


def test_live_sessions_span_every_project() -> None:
    m = _Machine([_ctx("home", []), _ctx("acme", ["_onboarding_v1"])])
    assert m.chat_sessions.list_active() == []  # what the old gates saw
    assert m._live_sessions_all_projects() == ["acme:_onboarding_v1"]


def test_self_update_refuses_while_another_project_is_mid_turn() -> None:
    m = _Machine([_ctx("home", []), _ctx("acme", ["_onboarding_v1"])])
    code, body = m.self_update({})
    assert code == 409 and body["convs"] == ["acme:_onboarding_v1"]


def test_version_watcher_defers_on_another_projects_turn() -> None:
    m = _Machine([_ctx("home", []), _ctx("acme", ["_onboarding_v1"])])
    called: List[Any] = []
    m.self_update = lambda body: called.append(body) or (200, {})  # type: ignore[assignment]
    w = VersionWatcher(m)
    w._fetch_remote_version = lambda: "py-99.0.0"  # type: ignore[assignment]
    w._check_once()
    assert called == []


# ── BT-15 · the handover ─────────────────────────────────────────────────


def test_the_reaper_leaves_a_handover_alone_and_the_follow_up_keeps_its_slot() -> None:
    cs = ChatSessions()
    first = _Runner("first")
    seen: Dict[str, Any] = {}
    started = threading.Event()

    def on_chain(conv: str, merged: str) -> None:
        # The old runner's `done` is set and its slot is still held: this
        # is exactly the window the 17:36:07 reap landed in.
        seen["reaped_during_handover"] = cs.reap_dead()
        seen["merged"] = merged
        cs.start(conv, _Runner(merged), on_chain=lambda c, p: None)
        started.set()

    cs.start("c", first, on_chain=on_chain)
    cs.queue("c", "trabaja la estética", author="operator")
    first.done.set()
    assert started.wait(2)
    assert seen["reaped_during_handover"] == []
    assert seen["merged"] == "trabaja la estética"
    assert cs.has("c") and cs._s["c"]["runner"].prompt == "trabaja la estética"


def test_a_stuck_handover_is_still_reaped_eventually() -> None:
    cs = ChatSessions()
    cs.CHAIN_GRACE_SECS = 0.0
    r = _Runner()
    r.done.set()
    cs._s["c"] = {"runner": r, "pending": [], "cancelled": False, "chaining_since": 0.0}
    assert cs.reap_dead() == [("c", "done-set-but-slot-held")]


def test_the_reaper_never_pops_a_slot_that_changed_hands() -> None:
    cs = ChatSessions()
    old = _Runner()
    sess = {"runner": old, "pending": [], "cancelled": False}
    cs._s["c"] = sess
    cs._s["c"] = {"runner": _Runner(), "pending": [], "cancelled": False}
    assert cs._pop_if_same("c", sess) is False and cs.has("c")


def test_a_follow_up_that_cannot_start_names_its_messages() -> None:
    cs = ChatSessions()
    first = _Runner()
    failed: Dict[str, Any] = {}
    done = threading.Event()

    def boom(conv: str, merged: str) -> None:
        raise RuntimeError("no such client")

    def on_err(conv: str, msgs: List[Any], why: str) -> None:
        failed.update(conv=conv, msgs=msgs, why=why)
        done.set()

    cs.start("c", first, on_chain=boom, on_chain_error=on_err)
    cs.queue("c", "one", author="operator")
    cs.queue("c", "two", author="operator")
    first.done.set()
    assert done.wait(2)
    assert [t for _, t in failed["msgs"]] == ["one", "two"]
    assert "no such client" in failed["why"]
    assert not cs.has("c")


def test_a_message_queued_during_the_handover_is_carried_over() -> None:
    cs = ChatSessions()
    old = _Runner()
    cs._s["c"] = {
        "runner": old,
        "pending": ["late"],
        "pending_msgs": [("operator", "late")],
        "cancelled": False,
        "chaining_since": 1.0,
    }
    cs.start("c", _Runner(), on_chain=lambda c, p: None)
    assert cs._s["c"]["pending"] == ["late"]


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


def test_a_reaped_turn_names_what_it_was_answering_and_what_was_queued(
    tmp_path: Path,
) -> None:
    paths = Paths(tmp_path)
    paths.runtime.mkdir(parents=True, exist_ok=True)
    cs = ChatSessions()
    cs._s["c"] = {
        "runner": _Runner("make it LaLiga only", proc_exit=1),
        "pending": ["x"],
        "pending_msgs": [("operator", "and add the crests")],
        "cancelled": False,
    }
    hub = _Hub()
    daemon = SimpleNamespace(
        chat_sessions=cs,
        hub=hub,
        paths=paths,
        identity="daemon",
        _broadcast_conv_activity=lambda *a, **k: None,
        _flush_idle_chat_queues=lambda: 0,
        _sweep_idle_delegated_sessions=lambda: 0,
    )
    ChatSessionReaper(daemon)._sweep("tick")
    errors = [e for e in hub.events if e.get("type") == "chat.error"]
    texts = " | ".join(e["text"] for e in errors)
    assert "make it LaLiga only" in texts
    assert any(e["reason"] == "follow-up-lost" for e in errors)
    assert "and add the crests" in texts


# ── BT-15 · the follow-up runs in its own project, on its own engine ─────


class _FakeRunner:
    made: List[Dict[str, Any]] = []

    def __init__(self, **kw: Any) -> None:
        self.kw = kw
        self.done = threading.Event()
        self.stream_id = f"s_{len(_FakeRunner.made)}"
        self.prompt = kw.get("prompt")
        self.proc = SimpleNamespace(poll=lambda: None)
        _FakeRunner.made.append(kw)

    def spawn(self) -> None:
        pass


class _TwoProjects(ChatSpawnMixin, ConvMetaMixin):
    """A daemon serving two projects: `self.*` resolves per thread binding,
    exactly like Daemon._resolve_ctx."""

    def __init__(self, root: Path) -> None:
        self._local = threading.local()
        self._ctxs = {}
        for pid in ("home", "acme"):
            p = Paths(root / pid)
            p.runtime.mkdir(parents=True, exist_ok=True)
            self._ctxs[pid] = SimpleNamespace(paths=p, chat_sessions=ChatSessions())
        self.hub = _Hub()
        self.cluster = SimpleNamespace(data={}, id="x")
        self.identity = "me"
        self.team_store = SimpleNamespace(team_get=lambda m: {})

    # per-project resolution
    def _pid(self) -> str:
        return getattr(self._local, "pid", None) or "home"

    @property
    def paths(self) -> Paths:
        return self._ctxs[self._pid()].paths

    @property
    def chat_sessions(self) -> ChatSessions:
        return self._ctxs[self._pid()].chat_sessions

    @property
    def _conv_meta_cache(self):  # no cross-project cache in the fake
        return None

    @_conv_meta_cache.setter
    def _conv_meta_cache(self, _v: Any) -> None:
        pass

    def _set_req_project(self, pid: Optional[str]) -> None:
        self._local.pid = pid

    def _clear_req_project(self) -> None:
        self._local.pid = None

    def _current_project_id(self) -> str:
        return self._pid()

    def _broadcast_conv_activity(self, *a: Any, **k: Any) -> None:
        pass


def test_the_follow_up_resolves_its_own_projects_pinned_engine(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(chatspawn, "ChatRunner", _FakeRunner)
    _FakeRunner.made = []
    d = _TwoProjects(tmp_path)
    # home's _onboarding_v1 runs claude-code; acme's is pinned to muse.
    d._conv_meta_set("_onboarding_v1", "custom", "A001", client="claude-code")
    d._set_req_project("acme")
    d._conv_meta_set("_onboarding_v1", "custom", "A001", client="muse")
    first = d._spawn_chat_turn("_onboarding_v1", "hola")
    d._clear_req_project()  # the HTTP request is over; the thread is not bound
    acme = d._ctxs["acme"].chat_sessions
    acme.queue("_onboarding_v1", "trabaja la estética", author="operator")
    first.done.set()
    for _ in range(200):
        if len(_FakeRunner.made) == 2:
            break
        threading.Event().wait(0.01)
    follow = _FakeRunner.made[1]
    assert follow["prompt"] == "trabaja la estética"
    assert follow["client"] == "muse"
    assert follow["paths"].root == d._ctxs["acme"].paths.root
    assert acme.has("_onboarding_v1")
    assert acme._s["_onboarding_v1"]["runner"].prompt == "trabaja la estética"
    assert not d._ctxs["home"].chat_sessions.has("_onboarding_v1")


# ── BT-15 · the flat bundle ──────────────────────────────────────────────


def test_no_aliased_sibling_import_survives_the_bundle() -> None:
    """The bundle strips sibling imports, so `from fsatomic import x as _y`
    leaves `_y` undefined in production. Import the real name instead."""
    import bundle

    siblings = {bundle._mod_name(m) for m in bundle.MODULES}
    pat = re.compile(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\s+.*\bas\b")
    offenders = []
    for f in sorted(DAEMON_DIR.glob("*.py")) + sorted(DAEMON_DIR.glob("*/*.py")):
        if "tests" in f.parts or f.name == "bundle.py":
            continue
        for n, line in enumerate(f.read_text().splitlines(), 1):
            m = pat.match(line.split("#", 1)[0])
            if m and m.group(1).split(".")[0].lstrip(".") in siblings:
                offenders.append(f"{f.name}:{n}: {line.strip()}")
    assert offenders == []


# ── BT-16 · the parent's thread ──────────────────────────────────────────


def _timeline(f: _Fleet) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in sorted(f.paths.timeline_dir.glob("*.jsonl")):
        out += [json.loads(line) for line in p.read_text().splitlines() if line]
    return out


def _of(f: _Fleet, ev_type: str) -> List[Dict[str, Any]]:
    return [e for e in _timeline(f) if e.get("type") == ev_type]


def test_delegate_sent_report_and_amended_land_in_the_parent(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set(
        "a", "custom", None, member="a01", initiative_id="sel", task_id="SEL1"
    )
    code, r = f.chat_delegate(
        {
            "parent_conv": "a",
            "member": "developer",
            "brief": "Load 20 clubs\nmore detail",
        }
    )
    assert code == 202
    (sent,) = _of(f, "delegate.sent")
    assert sent == {
        **sent,
        "conv": "a",
        "child_conv": r["conv"],
        "member": "developer",
        "request_id": r["request_id"],
        "initiative_id": "sel",
        "task_id": "SEL1",
        "brief": "Load 20 clubs",
    }
    assert sent["ts"] and sent in f.hub.events  # same shape on the WS

    f.chat_amend({"parent_conv": "a", "text": "LaLiga only, 42 clubs"})
    (am,) = _of(f, "delegate.amended")
    assert am["conv"] == "a" and am["child_conv"] == r["conv"]
    assert am["request_id"] == r["request_id"] and am["text"] == "LaLiga only, 42 clubs"

    f._maybe_wake_parent_architect(
        child_conv=r["conv"],
        child_agent_id=None,
        child_final_text="Loaded the 42 clubs. Seed is in db/seed.sql.",
        child_exit=0,
        child_report={"outcome": "success", "commit": "abc1234"},
    )
    (rep,) = _of(f, "delegate.report")
    assert rep["conv"] == "a" and rep["child_conv"] == r["conv"]
    assert rep["member"] == "developer" and rep["request_id"] == r["request_id"]
    assert rep["request_ids"] == [r["request_id"]]
    assert rep["status"] == "success" and rep["commit"] == "abc1234"
    assert rep["summary"] == "Loaded the 42 clubs."


def test_a_multi_task_brief_reports_progress_mid_turn(tmp_path: Path) -> None:
    """BT-19 — a brief naming several tasks tells the member to report each
    one as it closes, over HTTP (a ⟦report⟧ is only read at turn end); the
    parent is woken and the request stays open."""
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    code, r = f.chat_delegate(
        {
            "parent_conv": "a",
            "member": "developer",
            "brief": "Do #ONB1, #OBJ1 and #DASH3.",
        }
    )
    assert "names 3 tasks" in f.dispatched[-1]["text"]
    assert "/chat/progress" in f.dispatched[-1]["text"]
    f.dispatched.clear()
    code, res = f.chat_progress(
        {
            "conv": r["conv"],
            "for": [r["request_id"]],
            "summary": "ONB1 done: the cover works.",
        }
    )
    assert code == 200 and res["request_ids"] == [r["request_id"]]
    (prog,) = _of(f, "delegate.progress")
    assert prog["conv"] == "a" and prog["summary"] == "ONB1 done: the cover works."
    (wake,) = [d for d in f.dispatched if d.get("author") == "delegate-wake"]
    assert wake["conv"] == "a" and "progress update" in wake["text"]
    assert len(f._delegation_requests(r["conv"])) == 1  # still open
    assert f.chat_progress({"conv": "nobody", "summary": "x"})[0] == 409


def test_a_single_task_brief_carries_no_progress_duty(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    f.chat_delegate({"parent_conv": "a", "member": "developer", "brief": "Do #ONB1."})
    assert "/chat/progress" not in f.dispatched[-1]["text"]


def test_a_child_without_report_is_reported_as_failed(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    f.chat_delegate({"parent_conv": "a", "member": "deployer", "brief": "ship"})
    f._maybe_wake_parent_architect(
        child_conv="mb-deployer",
        child_agent_id=None,
        child_final_text="I could not reach the host.",
        child_exit=0,
        child_report=None,
    )
    (rep,) = _of(f, "delegate.report")
    assert rep["status"] == "failed" and rep["no_report"] is True
    assert rep["summary"] == "I could not reach the host."


class _Reader(ChatReadMixin):
    def __init__(self, paths: Paths) -> None:
        self.paths = paths


def test_a_refresh_returns_the_delegation_boxes(tmp_path: Path) -> None:
    f = _Fleet(tmp_path)
    f._conv_meta_set("a", "custom", None, member="a01")
    f.chat_delegate({"parent_conv": "a", "member": "deployer", "brief": "ship"})
    msgs = _Reader(f.paths).chat_conv_messages("a")["messages"]
    assert [m["type"] for m in msgs] == ["delegate.sent"]


# ── BT-16 · current_action ───────────────────────────────────────────────


class _Loop(RunnerLoopMixin):
    def __init__(self) -> None:
        self._open_tool = None
        self._open_tool_target = None
        self._open_tool_since = None
        self._last_action_target = None


def test_action_target_picks_the_thing_the_tool_works_on() -> None:
    t = RunnerLoopMixin._action_target
    assert t({"file_path": "/src/app.tsx", "old_string": "x"}) == "/src/app.tsx"
    assert t({"command": "npm run build && npm test"}) == "npm run build && npm test"
    long_cmd = "curl -s " + "x" * 200
    assert len(t({"command": long_cmd})) == 80
    assert t({}) is None and t(None) is None


def test_a_described_command_reads_as_its_description() -> None:
    t = RunnerLoopMixin._action_target
    got = t(
        {"command": "bash /private/tmp/x/run.sh", "description": "Build the catalog"}
    )
    assert got == "Build the catalog"
    assert t({"command": "ls", "description": "  "}) == "ls"


class _FrameHub:
    def __init__(self) -> None:
        self.frames: list = []

    def broadcast(self, ev: dict) -> dict:
        self.frames.append(ev)
        return ev


def test_every_tool_call_is_counted_and_told_to_the_cockpit_now() -> None:
    import time as _t

    loop = _Loop()
    loop.conv, loop.hub, loop._started_at = "mb-developer-1", _FrameHub(), _t.time() - 5
    loop._open_tool_at = _t.monotonic()
    for tool in ["Read", "Read", "Bash"]:
        loop._open_tool = tool
        loop._note_action(tool, new=True)
        loop._note_action(tool, new=False)
    assert loop.action_counts() == {"Read": 2, "Bash": 1}
    last = loop.hub.frames[-1]
    assert last["type"] == "conv.progress" and last["conv"] == "mb-developer-1"
    assert last["action_counts"] == {"Read": 2, "Bash": 1}
    assert last["elapsed_secs"] >= 5 and len(loop.hub.frames) == 6


def test_current_action_uses_the_last_known_command_for_muse() -> None:
    loop = _Loop()
    assert loop.current_action() is None
    loop._last_action_target = RunnerLoopMixin._action_target(
        {"command": "npm run build", "exit_code": 0}
    )
    loop._open_tool = "muse · thinking"
    loop._open_tool_since = "2026-09-28T17:30:00Z"
    assert loop.current_action() == {
        "tool": "muse · thinking",
        "target": "npm run build",
        "since": "2026-09-28T17:30:00Z",
    }


def test_claude_code_full_message_yields_the_tool_arguments() -> None:
    line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "reading"},
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "input": {"file_path": "/a.py"},
                    },
                ]
            },
        }
    )
    evs = ClaudeCodeDriver().parse_stream_line(line)
    assert evs == [ToolInput(name="Read", input={"file_path": "/a.py"})]
    assert not any(isinstance(e, (ToolUse, ToolResult)) for e in evs)


def test_waiting_on_a_delegation_is_a_current_action() -> None:
    meta = {
        "a": {"member": "a01"},
        "mb-developer": {
            "member": "developer",
            "open_requests": [
                {
                    "id": "rq-1",
                    "parent_conv": "a",
                    "task_id": "SEL1",
                    "at": "2026-09-28T14:16:34Z",
                }
            ],
        },
    }
    act = AnchorProgressMixin._waiting_action("a", meta)
    assert act == {
        "tool": "waiting",
        "target": "developer · SEL1",
        "since": "2026-09-28T14:16:34Z",
        "child_conv": "mb-developer",
        "request_id": "rq-1",
    }
    assert AnchorProgressMixin._waiting_action("mb-developer", meta) is None
