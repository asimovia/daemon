"""Machine services (MSV-2): the machine-wide list, always-on supervision and
observed services. Plus what MSV-1 promises: an update keeps the process, and a
launchd copy waits instead of crash-looping."""

from __future__ import annotations

import http.server
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jobs  # noqa: E402
import residency  # noqa: E402
import services  # noqa: E402
from jobs import JobsRegistry  # noqa: E402
from paths import Paths  # noqa: E402
from selfupdatesvc import _argv_with_port  # noqa: E402
from services import ServiceManager  # noqa: E402

from conftest import DAEMON_PY, Daemon, _free_port  # noqa: E402
from test_jobs import FakeHub, _project, _wait  # noqa: E402


class _Registry:
    def __init__(self) -> None:
        self.ctx: dict[str, Any] = {}

    def has(self, pid: str) -> bool:
        return pid in self.ctx

    is_built = has

    def get(self, pid: str) -> Any:
        return self.ctx.get(pid)

    def ids(self) -> list[str]:
        return list(self.ctx)

    def built_contexts(self) -> list[Any]:
        return list(self.ctx.values())


@pytest.fixture
def mgr(tmp_path: Path) -> Iterator[ServiceManager]:
    daemon = SimpleNamespace(
        global_ledger=SimpleNamespace(
            root=tmp_path / "ledger", load_projects=lambda: {"projects": []}
        ),
        _registry=_Registry(),
    )
    m = ServiceManager(daemon)
    yield m
    for reg in [m.machine(), *(c.jobs_registry for c in daemon._registry.ctx.values())]:
        for j in reg.list():
            reg.stop(j["id"])
        reg.shutdown()
    m.shutdown()


def _define(m: ServiceManager, **body: Any) -> dict[str, Any]:
    code, resp = m.define(body)
    assert code in (200, 201), resp
    return resp["service"]


def _ended(m: ServiceManager, key: str) -> None:
    assert _wait(lambda: m.get(key)["status"] != "running")


# ── always-on ────────────────────────────────────────────────────────────


def test_a_crash_is_restarted_after_the_wait_and_not_before(mgr) -> None:
    svc = _define(mgr, id="svc", command="sleep 60", always_on=True)
    assert svc["always_on"] and svc["status"] == "running"
    first = svc["pid"]
    os.killpg(first, 9)
    _ended(mgr, "machine/svc")

    t = time.monotonic()
    mgr.tick(t)
    assert mgr.get("machine/svc")["phase"] == "waiting"
    mgr.tick(t + 1)
    assert mgr.get("machine/svc")["status"] != "running", "the wait is 2 s"
    mgr.tick(t + 3)
    again = mgr.get("machine/svc")
    assert again["status"] == "running" and again["pid"] != first


def test_a_clean_exit_is_restarted_too(mgr) -> None:
    _define(mgr, id="svc", command="true", always_on=True)
    _ended(mgr, "machine/svc")
    mgr.tick(0)
    assert mgr._sup["machine/svc"]["failures"] == 1


def test_repeated_failures_halt_and_a_start_clears_it(mgr) -> None:
    _define(mgr, id="bad", command="exit 3", always_on=True)
    now = 0.0
    for _ in range(services._MAX_FAILURES + 2):
        _ended(mgr, "machine/bad")
        mgr.tick(now)
        now += 1000
        mgr.tick(now)
        now += 1000
        # Runs are told apart by their timestamps, which are in seconds.
        time.sleep(1.05)
    row = mgr.get("machine/bad")
    assert row["phase"] == "halted" and row["failures"] == services._MAX_FAILURES
    started = row["started_at"]
    mgr.tick(now + 10_000)
    assert mgr.get("machine/bad")["started_at"] == started, "halted means halted"
    assert mgr.control("machine/bad", "start")[0] == 200
    assert mgr.get("machine/bad")["failures"] == 0


@pytest.mark.parametrize("through", ["services", "jobs-tab"])
def test_a_stop_somebody_asked_for_holds(mgr, through: str) -> None:
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    if through == "services":
        assert mgr.control("machine/svc", "stop")[0] == 200
    else:
        assert mgr.machine().stop("svc")[0]
    _ended(mgr, "machine/svc")
    mgr.tick(1e9)
    row = mgr.get("machine/svc")
    assert row["phase"] == "stopped" and row["always_on"]
    # …and a daemon restart keeps it: the reason is on disk.
    other = ServiceManager(mgr.daemon)
    other.tick(1e9)
    assert other.get("machine/svc")["phase"] == "stopped"
    other.machine().shutdown()


def test_a_stop_during_the_wait_holds(mgr) -> None:
    _define(mgr, id="svc", command="exit 1", always_on=True)
    _ended(mgr, "machine/svc")
    mgr.tick(0)
    assert mgr.control("machine/svc", "stop")[0] == 200
    mgr.tick(1e9)
    assert mgr.get("machine/svc")["phase"] == "stopped"


def test_a_reboot_brings_it_back_but_not_what_was_stopped(mgr, monkeypatch) -> None:
    _define(mgr, id="up", command="sleep 60", always_on=True)
    _define(mgr, id="manual", command="sleep 60")
    mgr.control("machine/manual", "start")
    old = {k: mgr.get(f"machine/{k}")["pid"] for k in ("up", "manual")}
    # After a reboot the same pids belong to other processes — here they still
    # lead a group, as a recycled pid may.
    monkeypatch.setattr(jobs, "_machine_boot_time", lambda: time.time() + 3600)
    after = ServiceManager(mgr.daemon)
    try:
        assert after.get("machine/up")["status"] == "stopped"
        after.tick(1e9)
        assert after.get("machine/up")["status"] == "running"
        assert after.get("machine/up")["pid"] != old["up"]
        assert after.get("machine/manual")["status"] == "stopped"
    finally:
        after.machine().stop("up")
        after.machine().shutdown()
        for pid in old.values():
            os.killpg(pid, 9)


def test_a_taken_port_is_left_alone(mgr) -> None:
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        _define(mgr, id="svc", command="sleep 60", port=port, always_on=True)
        mgr.tick(0)
        mgr.probe_all()
        row = mgr.get("machine/svc")
        assert row["pid"] is None and row["phase"] == "external"
        code, resp = mgr.control("machine/svc", "start")
        assert code == 409 and "in use" in resp["error"]
    mgr.tick(1000)
    assert mgr.get("machine/svc")["status"] == "running"


# ── the mark is the machine's, never the project's ───────────────────────


def _add_project(mgr: ServiceManager, root: Path, pid: str) -> JobsRegistry:
    root.mkdir()
    _project(root)
    reg = JobsRegistry(Paths(root), FakeHub())
    mgr.daemon._registry.ctx[pid] = SimpleNamespace(jobs_registry=reg)
    return reg


def test_a_project_job_can_be_always_on_and_the_project_never_says_so(
    mgr, tmp_path: Path
) -> None:
    reg = _add_project(mgr, tmp_path / "p", "proj")
    assert reg.create({"id": "web", "command": "sleep 60", "start": False})[0] == 201
    mgr.tick(0)
    assert reg.get("web")["status"] == "stopped", "nothing starts unasked"
    assert mgr.set_always_on("proj/web", True)[0] == 200
    assert reg.get("web")["status"] == "running"
    assert "always" not in json.dumps(reg.defs)
    f = mgr.file.path
    assert "proj/web" in f.read_text()
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert mgr.set_always_on("proj/web", False)[0] == 200
    assert reg.get("web")["status"] == "running", "off only stops the watching"


def test_a_changed_command_is_not_started_until_approved_again(
    mgr, tmp_path: Path
) -> None:
    reg = _add_project(mgr, tmp_path / "p", "proj")
    reg.create({"id": "web", "command": "sleep 60", "start": False})
    mgr.set_always_on("proj/web", True)
    os.killpg(reg.get("web")["pid"], 9)
    assert _wait(lambda: reg.get("web")["status"] != "running")
    reg._write_defs([{**reg.defs[0], "command": "sleep 61"}])
    mgr.tick(0)
    mgr.tick(1e9)
    assert mgr.get("proj/web")["phase"] == "changed"
    assert reg.get("web")["status"] != "running"
    mgr.set_always_on("proj/web", True)
    assert mgr.get("proj/web")["status"] == "running"


def test_a_broken_file_drops_nothing_and_is_never_overwritten(mgr) -> None:
    _define(mgr, id="svc", command="sleep 60", always_on=True)
    mgr.file.path.write_text("{ nope")
    mgr.tick(0)
    listed = mgr.list()
    assert [s["id"] for s in listed["services"]] == ["svc"] and listed["errors"]
    with pytest.raises(ValueError):
        mgr.set_always_on("machine/svc", False)
    assert mgr.file.path.read_text() == "{ nope"


# ── observed ─────────────────────────────────────────────────────────────


def test_observed_services_are_reported_and_never_driven(mgr, monkeypatch) -> None:
    monkeypatch.setattr(
        services,
        "_launchd_jobs",
        lambda: {
            "com.x.up": {"pid": 42, "exit": 0},
            "com.x.bad": {"pid": None, "exit": 78},
        },
    )
    for sid in ("up", "bad", "absent"):
        _define(mgr, id=sid, launchd=f"com.x.{sid}")
    mgr.probe_all()
    phase = {s["id"]: (s["phase"], s["exit_code"]) for s in mgr.list()["services"]}
    assert phase == {
        "up": ("running", None),
        "bad": ("stopped", 78),
        "absent": ("stopped", None),
    }
    assert mgr.control("machine/up", "stop")[0] == 409
    assert mgr.set_always_on("machine/up", True)[0] == 409
    assert mgr.define({"id": "x", "launchd": "com.x.y", "command": "true"})[0] == 400
    assert mgr.define({"id": "x", "observed": True, "always_on": True})[0] == 400


def test_a_service_alive_outside_its_launchd_job_says_so(mgr, monkeypatch) -> None:
    monkeypatch.setattr(
        services, "_launchd_jobs", lambda: {"com.x.d": {"pid": None, "exit": 1}}
    )
    with socket.create_server(("127.0.0.1", 0)) as s:
        _define(mgr, id="d", launchd="com.x.d", port=s.getsockname()[1])
        mgr.probe_all()
        row = mgr.get("machine/d")
    assert row["phase"] == "running" and "outside" in row["note"]


def test_health_codes(mgr) -> None:
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(401)
            self.end_headers()

        def log_message(self, *a: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        h = {"type": "http", "path": "/health"}
        _define(mgr, id="a", observed=True, port=port, health=h)
        _define(mgr, id="b", observed=True, port=port, health={**h, "ok": "200,401"})
        mgr.probe_all()
        assert mgr.get("machine/a")["phase"] == "stopped"
        assert mgr.get("machine/b")["phase"] == "running"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"id": "x"},
        {"id": "../x", "command": "true"},
        {"id": "x", "command": "true", "cwd": "relative"},
        {"id": "x", "command": "true", "health": {"type": "http"}},
        {
            "id": "x",
            "command": "true",
            "port": 1,
            "health": {"type": "http", "path": "x y"},
        },
        {"id": "x", "launchd": "a b"},
    ],
)
def test_bad_definitions_are_refused(mgr, body: dict[str, Any]) -> None:
    assert mgr.define(body)[0] == 400
    assert not mgr.file.path.exists()


# ── logs and adopted children ────────────────────────────────────────────


def test_a_log_is_cut_while_the_service_keeps_writing(mgr, monkeypatch) -> None:
    monkeypatch.setattr(jobs, "_LOG_MAX_BYTES", 2000)
    _define(
        mgr, id="loud", command="while :; do echo 0123456789012345; sleep 0.001; done"
    )
    mgr.control("machine/loud", "start")
    log = mgr._root / mgr.get("machine/loud")["log"]
    assert _wait(lambda: log.stat().st_size > 4000)
    mgr.machine().rotate_logs()
    assert log.with_name(log.name + ".1").stat().st_size > 4000
    assert _wait(lambda: b"0123" in log.read_bytes())
    assert b"\0" not in log.read_bytes()


def test_old_runs_are_pruned(mgr) -> None:
    _define(mgr, id="svc", command="true")
    d = mgr.machine().paths.jobs_logs_dir / "svc"
    d.mkdir(parents=True)
    for i in range(30):
        (d / f"20260101T0000{i:02d}Z.log").write_text("x")
    mgr.control("machine/svc", "start")
    assert len(list(d.glob("*.log"))) == jobs._LOG_KEEP_RUNS + 1


def test_an_adopted_child_that_exits_is_noticed(mgr) -> None:
    """After an in-place update the service is still our child with nobody
    waiting on it: unreaped, it would read as running for ever."""
    _define(mgr, id="svc", command="sleep 60; exit 5")
    mgr.control("machine/svc", "start")
    pid = mgr.get("machine/svc")["pid"]
    child = subprocess.Popen(["sleep", "60"], start_new_session=True)
    reg = mgr.machine()
    with reg._lock:
        reg._state["svc"]["pid"] = child.pid
        orphan = reg._procs.pop("svc")
    child.kill()
    try:
        assert _wait(lambda: mgr.get("machine/svc")["status"] == "failed")
        assert mgr.get("machine/svc")["exit_code"] == -9
    finally:
        os.killpg(pid, 9)
        orphan.wait()


# ── wire ─────────────────────────────────────────────────────────────────


@pytest.mark.cluster("empty")
def test_services_over_http(daemon: Daemon) -> None:
    assert daemon.get("/services").status_code == 401
    r = daemon.post(
        "/services",
        headers=daemon.auth,
        json={"id": "probe", "command": "sleep 60", "always_on": True},
    )
    assert r.status_code == 200, r.text
    first = r.json()["service"]
    assert first["status"] == "running"
    # A project that is not registered must not matter: the key says where.
    auth = {**daemon.auth, "X-MeshKore-Project": "nowhere"}
    rows = daemon.get("/services", headers=auth).json()["services"]
    assert [s["key"] for s in rows] == ["machine/probe"]
    os.killpg(first["pid"], 9)
    url = "/services/machine/probe"

    def _back() -> bool:
        row = daemon.get(url, headers=daemon.auth).json()
        return row["status"] == "running" and row["pid"] != first["pid"]

    assert _wait(_back, 20)
    r = daemon.post(url + "/always-on", headers=daemon.auth, json={"enabled": "yes"})
    assert r.status_code == 400
    assert daemon.post(url + "/stop", headers=daemon.auth).status_code == 200
    r = daemon.client.request(
        "DELETE", daemon.base + url, headers=daemon.auth, timeout=30.0
    )
    assert r.status_code == 200
    assert daemon.get("/services", headers=daemon.auth).json()["services"] == []


# ── MSV-1: one process across an update, one daemon under launchd ─────────


def test_the_update_keeps_our_arguments_and_our_port() -> None:
    assert _argv_with_port(["--root", "/h"], 5573) == ["--root", "/h", "--port", "5573"]
    assert _argv_with_port(["--port", "1", "--root", "/h"], 5573) == [
        "--root",
        "/h",
        "--port",
        "5573",
    ]


def test_standby_only_for_launchds_own_child(monkeypatch) -> None:
    monkeypatch.setenv("XPC_SERVICE_NAME", residency.LAUNCHD_LABEL)
    monkeypatch.setattr(os, "getppid", lambda: 1)
    assert residency.under_launchd()
    monkeypatch.setattr(os, "getppid", lambda: 4242)
    assert not residency.under_launchd(), "a service we started inherits the variable"


@pytest.mark.cluster("empty")
def test_standby_waits_for_the_other_daemon_then_starts_over(
    daemon: Daemon, monkeypatch
) -> None:
    monkeypatch.setattr(residency, "under_launchd", lambda: True)
    monkeypatch.setattr(residency, "_STANDBY_POLL_SEC", 0.2)
    execs: list[Any] = []
    monkeypatch.setattr(os, "execv", lambda *a: execs.append(a))
    residency.wait_if_already_served(Paths(daemon.root), _free_port())
    assert execs == [], "a free port is the normal case"
    t = threading.Thread(
        target=residency.wait_if_already_served, args=(Paths(daemon.root), daemon.port)
    )
    t.start()
    time.sleep(1.5)
    assert t.is_alive() and execs == []
    daemon.proc.terminate()
    t.join(timeout=30)
    assert len(execs) == 1


def test_update_source_execs_in_place() -> None:
    src = (DAEMON_PY.parent / "selfupdatesvc.py").read_text()
    assert "os.execve(sys.executable, argv, child_env)" in src


# ── MSV-7: services that are apps ────────────────────────────────────────


@pytest.fixture
def app(tmp_path: Path) -> Iterator[SimpleNamespace]:
    """An app the way `open -W` runs one: the command only waits for it, and it
    lives in a session of its own."""
    exe = tmp_path / "Fake Player.app" / "Contents" / "MacOS" / "player"
    exe.parent.mkdir(parents=True)
    exe.write_text("import time\ntime.sleep(60)\n")
    # Anchored on the interpreter: another `pgrep` that names it is not the app.
    seen = f"ytho[n][^ ]* {exe}"
    opener = tmp_path / "opener.py"
    opener.write_text(
        "import subprocess, sys, time\n"
        f"m, seen = {str(exe)!r}, {seen!r}\n"
        "def up(): return subprocess.run(['pgrep', '-f', seen], capture_output=True).returncode == 0\n"
        "if not up(): subprocess.Popen([sys.executable, m], start_new_session=True)\n"
        "time.sleep(0.5)\n"
        "while up(): time.sleep(0.1)\n"
    )
    kill = f"pkill -TERM -f '{exe}'"
    yield SimpleNamespace(
        body={
            "command": f"{sys.executable} {opener}",
            "stop_command": kill,
            "health": {"type": "process", "match": "Fake Player.app/Contents/MacOS"},
        },
        exe=exe,
        up=lambda: subprocess.run(["pgrep", "-f", seen], capture_output=True).stdout,
    )
    subprocess.run(kill, shell=True)


def test_a_stop_closes_the_app_and_a_restart_replaces_it(mgr, app) -> None:
    _define(mgr, id="app", **app.body)
    assert mgr.control("machine/app", "start")[0] == 200
    assert _wait(app.up)
    first = app.up()
    assert mgr.control("machine/app", "restart")[0] == 200
    assert _wait(lambda: app.up() and app.up() != first)
    assert mgr.control("machine/app", "stop")[0] == 200
    assert not app.up()


def test_an_app_opened_by_somebody_else_is_external_and_not_doubled(mgr, app) -> None:
    mine = subprocess.Popen([sys.executable, str(app.exe)], start_new_session=True)
    try:
        assert _wait(app.up)
        svc = _define(mgr, id="app", always_on=True, **app.body)
        mgr.tick(0)
        mgr.probe_all()
        row = mgr.get("machine/app")
        assert svc["pid"] is None and row["phase"] == "external"
        assert mgr.control("machine/app", "start")[0] == 409
    finally:
        mine.kill()
        mine.wait()
    mgr.tick(1000)
    assert mgr.get("machine/app")["status"] == "running", "closed → the daemon opens it"
    mgr.control("machine/app", "stop")


def test_a_process_that_only_mentions_the_app_is_not_the_app(tmp_path) -> None:
    exe = tmp_path / "Real One.app" / "Contents" / "MacOS" / "sleeper"
    exe.parent.mkdir(parents=True)
    exe.write_text("import time\ntime.sleep(60)\n")
    match = "Real One.app/Contents/MacOS"
    mentions = [
        ["/bin/sh", "-c", f"sleep 30; echo '{exe}'"],
        [sys.executable, "-c", f"import time; time.sleep(30)  # {exe}"],
        ["/usr/bin/tail", "-f", str(exe)],
    ]
    procs = [subprocess.Popen(a, stdout=subprocess.DEVNULL) for a in mentions]
    try:
        time.sleep(0.5)
        assert all(p.poll() is None for p in procs)
        assert not services._process_running(match)
        procs.append(subprocess.Popen([sys.executable, str(exe)]))
        assert _wait(lambda: services._process_running(match))
    finally:
        for p in procs:
            p.kill()
            p.wait()


@pytest.mark.skipif(sys.platform != "darwin", reason="full paths in `ps comm`")
def test_a_native_app_is_seen_by_its_path(tmp_path) -> None:
    exe = tmp_path / "Native One.app" / "Contents" / "MacOS" / "one"
    exe.parent.mkdir(parents=True)
    exe.symlink_to("/bin/sleep")
    p = subprocess.Popen([str(exe), "30"])
    try:
        assert _wait(lambda: services._process_running("Native One.app/Contents/MacOS"))
    finally:
        p.kill()
        p.wait()
