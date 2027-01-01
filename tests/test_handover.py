"""Handover of a service to an agent (MSV-10): one holder, the daemon keeps its
hands off, and giving it back starts it again."""

from __future__ import annotations

import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import handover  # noqa: E402
import panel  # noqa: E402
import svccli  # noqa: E402
from localapp import LocalAppKey  # noqa: E402
from services import ServiceManager  # noqa: E402

from conftest import Daemon, _free_port  # noqa: E402
from test_jobs import _wait  # noqa: E402
from test_panel import box  # noqa: E402, F401
from test_services import _define, _ended, mgr  # noqa: E402, F401

ME = {"agent": "Claude Code", "session": "s-1", "project": "alpha", "reason": "try x"}
OTHER = {"agent": "Codex", "session": "s-2", "project": "beta"}
KEY = "machine/svc"


@pytest.fixture(autouse=True)
def sessions(tmp_path: Path, monkeypatch) -> Path:
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr(handover, "_CLAUDE_SESSIONS", d)
    return d


def _take(m: ServiceManager, who: dict[str, Any] = ME, **more: Any) -> dict[str, Any]:
    code, r = m.take(KEY, {**who, **more})
    assert code == 200, r
    return r


def _listen(port: int) -> subprocess.Popen:
    p = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert _wait(lambda: handover.port_holders(port) == [p.pid])
    return p


def test_taken_it_stops_and_does_not_come_back(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    r = _take(mgr)
    assert r["stopped"] and r["service"]["status"] == "stopped"
    assert r["service"]["always_on"], "paused, not lost"
    for i in range(5):
        mgr.tick(time.monotonic() + 1000 * i)
    assert mgr.get(KEY)["status"] == "stopped"
    h = mgr.get(KEY)["handover"]
    assert (h["agent"], h["project"], h["reason"]) == ("Claude Code", "alpha", "try x")
    assert "session" not in h and "pid" not in h


def test_a_kept_copy_that_dies_is_left_dead(mgr) -> None:  # noqa: F811
    pid = _define(mgr, id="svc", command="sleep 60", always_on=True)["pid"]
    assert not _take(mgr, keep=True)["stopped"]
    assert mgr.get(KEY)["pid"] == pid
    os.killpg(pid, signal.SIGKILL)
    _ended(mgr, KEY)
    mgr.tick(time.monotonic() + 1000)
    assert mgr.get(KEY)["status"] != "running"
    assert mgr.release(KEY, ME)[1]["started"]


def test_released_it_runs_again_and_is_supervised(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    _take(mgr)
    code, r = mgr.release(KEY, ME)
    assert code == 200 and r["started"] and r["service"]["handover"] is None
    os.killpg(r["service"]["pid"], signal.SIGKILL)
    _ended(mgr, KEY)
    mgr.tick()
    mgr.tick(time.monotonic() + 1000)
    assert mgr.get(KEY)["status"] == "running"


def test_what_was_stopped_stays_stopped(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    mgr.control(KEY, "stop")
    _take(mgr)
    code, r = mgr.release(KEY, ME)
    assert code == 200 and not r["started"]
    mgr.tick(time.monotonic() + 1000)
    assert mgr.get(KEY)["status"] == "stopped"


def test_a_job_without_always_on_runs_again_too(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60")
    mgr.control(KEY, "start")
    _take(mgr)
    assert mgr.release(KEY, ME)[1]["started"]


def test_one_holder(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    first = _take(mgr)["service"]["handover"]
    code, r = mgr.take(KEY, OTHER)
    assert code == 409 and r["handover"]["agent"] == "Claude Code"
    assert mgr.release(KEY, OTHER)[0] == 409
    again = _take(mgr, reason="still")["service"]["handover"]
    assert (again["id"], again["since"]) == (first["id"], first["since"])
    assert mgr.release(KEY, ME)[1]["started"], "the second take kept what it was"


def test_a_race_has_one_winner(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    out: list[int] = []
    ts = [
        threading.Thread(
            target=lambda i=i: out.append(mgr.take(KEY, {"session": f"r{i}"})[0])
        )
        for i in range(6)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == [200] + [409] * 5


def test_nothing_else_drives_it_meanwhile(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    _take(mgr)
    for code, r in [
        *(mgr.control(KEY, a) for a in ("start", "stop", "restart")),
        mgr.set_always_on(KEY, False),
        mgr.delete(KEY),
        mgr.define({"id": "svc", "command": "sleep 1", "replace": True}),
        mgr.replace(KEY),
    ]:
        assert code == 409 and "Claude Code" in r["error"]


def test_the_operator_ends_this_one_and_not_a_later_one(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    old = _take(mgr)["service"]["handover"]["id"]
    assert mgr.cancel(KEY, old)[1]["started"]
    _take(mgr, OTHER)
    for wrong in (old, None, "", "x"):
        assert mgr.cancel(KEY, wrong)[0] == 409
    assert mgr.get(KEY)["handover"]["agent"] == "Codex"


def test_observed_and_unknown_cannot_be_taken(mgr) -> None:  # noqa: F811
    _define(mgr, id="seen", observed=True, port=1)
    assert mgr.take("machine/seen", ME)[0] == 409
    assert mgr.take("machine/none", ME)[0] == 404
    assert mgr.take("machine/seen", {})[0] == 400
    assert mgr.release("machine/seen", ME)[0] == 404


def test_it_survives_a_restart_and_the_file_is_private(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    _take(mgr)
    assert stat.S_IMODE(mgr.handovers.path.stat().st_mode) == 0o600
    again = ServiceManager(mgr.daemon)
    again.tick()
    assert again.get(KEY)["status"] == "stopped"
    assert again.release(KEY, ME)[0] == 200
    again.machine().stop("svc")
    again.shutdown()


def test_a_broken_file_starts_nothing(mgr) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    _take(mgr)
    mgr.handovers.path.write_text("{broken")
    again = ServiceManager(mgr.daemon)
    again.tick()
    row = again.list()["services"][0]
    assert row["status"] == "stopped" and "handovers.json" in row["note"]
    assert again.control(KEY, "start")[0] == 409
    again.shutdown()


def test_a_changed_command_is_not_started_by_a_release(mgr, tmp_path) -> None:  # noqa: F811
    from test_services import _add_project

    reg = _add_project(mgr, tmp_path / "p", "proj")
    reg.create({"id": "web", "command": "sleep 60"})
    key = "proj/web"
    mgr.set_always_on(key, True)
    assert mgr.take(key, ME)[0] == 200
    with reg._lock:
        reg._reload_defs()
        reg._write_defs([{**reg._def("web"), "command": "sleep 61"}])
    r = mgr.release(key, ME)[1]
    assert not r["started"] and "changed" in r["message"]
    mgr.tick(time.monotonic() + 1000)
    assert mgr.get(key)["status"] != "running"


# ── the copy an agent leaves behind ──────────────────────────────────────
def test_a_copy_in_the_way_is_shown_and_replaced_only_on_request(mgr) -> None:  # noqa: F811
    port = _free_port()
    cmd = f"exec {sys.executable} -m http.server {port} --bind 127.0.0.1"
    _define(mgr, id="svc", command=cmd, port=port, always_on=True)
    _take(mgr)
    theirs = _listen(port)
    try:
        r = mgr.release(KEY, ME)[1]
        assert not r["started"] and "in use" in r["message"]
        assert r["service"]["leftover"] and theirs.poll() is None
        threading.Thread(target=theirs.wait, daemon=True).start()
        code, r = mgr.replace(KEY)
        assert code == 200, r
        assert r["service"]["status"] == "running" and not r["service"]["leftover"]
        assert theirs.poll() is not None
        assert mgr.replace(KEY)[0] == 409, "nothing left to replace"
    finally:
        theirs.kill()


def test_a_process_that_is_not_the_leftover_is_never_stopped(mgr) -> None:  # noqa: F811
    port = _free_port()
    _define(mgr, id="svc", command="sleep 60", port=port)
    theirs = _listen(port)
    try:
        assert mgr.replace(KEY)[0] == 409
        mgr._leftover[KEY] = (theirs.pid, "another moment")
        assert mgr.replace(KEY)[0] == 409 and theirs.poll() is None
    finally:
        theirs.kill()


def test_always_on_returns_by_itself_when_the_port_is_freed(mgr) -> None:  # noqa: F811
    port = _free_port()
    _define(mgr, id="svc", command="sleep 60", port=port, always_on=True)
    _take(mgr)
    theirs = _listen(port)
    assert not mgr.release(KEY, ME)[1]["started"]
    theirs.kill()
    theirs.wait()
    mgr.tick(time.monotonic() + 1000)
    mgr.tick(time.monotonic() + 2000)
    assert mgr.get(KEY)["status"] == "running"


# ── is the holder's session still there ──────────────────────────────────
def _session(d: Path, pid: int, sid: str, host: str = "") -> None:
    (d / f"{pid}.json").write_text(
        json.dumps(
            {
                "sessionId": sid,
                "hostSessionId": host,
                "procStart": handover.started(pid),
            }
        )
    )


def test_the_holders_session(sessions: Path) -> None:
    p, q = (subprocess.Popen(["sleep", "60"]) for _ in range(2))
    try:
        rec = handover.Handovers.record({**ME, "host_session": "h", "pid": p.pid}, True)
        state = lambda: handover.holder_state(rec)  # noqa: E731
        assert state() == "alive", "the process alone is enough"
        _session(sessions, p.pid, "s-1")
        assert state() == "alive"
        _session(sessions, p.pid, "s-9")
        assert state() == "ended", "the same process, another conversation"
        _session(sessions, p.pid, "s-9", "h")
        assert state() == "alive", "the app still calls it the same session"
        (sessions / f"{p.pid}.json").write_text("{broken")
        assert state() == "alive"
        p.kill()
        p.wait()
        assert state() == "ended"
        _session(sessions, q.pid, "s-1")
        assert state() == "alive", "resumed in another process"
        rec["pid"], rec["session"], rec["host_session"] = q.pid, "s-5", ""
        assert state() == "ended", "the pid is somebody else's now"
        rec["pid"] = None
        assert state() == "unknown"
    finally:
        p.kill()
        q.kill()


def test_what_the_panel_is_told(mgr, box) -> None:  # noqa: F811
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    assert panel.snapshot(box, "x")["services"][0]["handover"] is None
    _take(mgr, pid=os.getpid(), host_session="secret-h", reason="secret-r")
    h = panel.snapshot(box, "x")["services"][0]["handover"]
    assert set(h) == {"id", "agent", "project", "since", "holder"}
    assert h["holder"] == "alive"
    assert "secret" not in json.dumps(panel.snapshot(box, "x")) and "s-1" not in str(h)


# ── the command and MCP, against a real daemon ───────────────────────────
def test_command_and_mcp(daemon: Daemon, monkeypatch, capsys) -> None:
    root = daemon.work / "global-ledger"
    monkeypatch.setenv("MESHKORE_GLOBAL_ROOT", str(root))
    for k in ("CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID"):
        monkeypatch.delenv(k, raising=False)
    daemon.post(
        "/services",
        headers=daemon.auth,
        json={"id": "svc", "name": "My Svc", "command": "sleep 60", "always_on": True},
    )
    cli = svccli.services_cli
    assert cli(["take", "svc"]) == 1
    assert "--session" in capsys.readouterr().err
    assert cli(["take", "my svc", "--agent", "Codex", "--session", "c1"]) == 0
    assert "is yours" in capsys.readouterr().out
    assert cli(["release", "svc", "--session", "c2"]) == 1
    assert "Codex" in capsys.readouterr().err
    assert cli([]) == 0
    assert "held by Codex" in capsys.readouterr().out
    assert cli(["release", "svc", "--session", "c1"]) == 0
    assert cli(["take", "nope", "--session", "c1"]) == 1
    assert cli(["fly"]) == 1
    capsys.readouterr()

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "m1")
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "h1")
    other = svccli.who(session="c9", agent="Codex")
    assert (other["host_session"], other["pid"]) == ("", None), "not this process's"
    asks = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {
            "id": 3,
            "method": "tools/call",
            "params": {"name": "service_take", "arguments": {"service": "svc"}},
        },
        {
            "id": 4,
            "method": "tools/call",
            "params": {"name": "services_list"},
        },
        {
            "id": 5,
            "method": "tools/call",
            "params": {"name": "service_release", "arguments": {"service": "svc"}},
        },
        {"id": 6, "method": "tools/call", "params": {"name": "service_take"}},
        {"id": 7, "method": "nope"},
    ]
    out = io.StringIO()
    svccli.serve([json.dumps(a) for a in asks] + ["{bad"], out)
    got = [json.loads(x) for x in out.getvalue().splitlines()]
    assert [g["id"] for g in got] == [1, 2, 3, 4, 5, 6, 7, None]
    assert len(got[1]["result"]["tools"]) == 3
    assert "is yours" in got[2]["result"]["content"][0]["text"]
    assert "held by Claude Code" in got[3]["result"]["content"][0]["text"]
    assert "running" in got[4]["result"]["content"][0]["text"]
    assert got[5]["result"]["isError"] and got[6]["error"]["code"] == -32601

    launcher = root / "bin" / "services"
    done = subprocess.run([launcher], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and "machine/svc" in done.stdout, done.stderr


def test_the_jobs_tab_cannot_touch_it_either(daemon: Daemon) -> None:
    made = daemon.post(
        "/jobs", headers=daemon.auth, json={"id": "web", "command": "sleep 60"}
    )
    assert made.status_code == 201, made.text
    rows = daemon.get("/services", headers=daemon.auth).json()["services"]
    key = next(s["key"] for s in rows if s["id"] == "web")
    url = f"/services/{key}"
    assert daemon.post(url + "/take", headers=daemon.auth, json=ME).status_code == 200
    for a in ("start", "stop", "restart"):
        r = daemon.post(f"/jobs/web/{a}", headers=daemon.auth, json={})
        assert r.status_code == 409 and "Claude Code" in r.text
    r = daemon.client.request(
        "DELETE", daemon.base + "/jobs/web", headers=daemon.auth, timeout=30.0
    )
    assert r.status_code == 409
    r = daemon.post(url + "/release", headers=daemon.auth, json=ME)
    assert r.status_code == 200 and r.json()["started"]
    assert (
        daemon.post("/jobs/web/stop", headers=daemon.auth, json={}).status_code == 200
    )


def test_the_local_key_reaches_it(tmp_path: Path) -> None:
    k = LocalAppKey(tmp_path)
    k.publish(1, False)
    key = json.loads(k.path.read_text())["key"]
    for a in ("take", "release", "cancel", "replace"):
        assert k.opens(key, "POST", f"/services/machine/a/{a}")
