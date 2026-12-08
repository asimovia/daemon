"""Jobs registry — initiative `jobs-and-links`, task JL-1.

Two halves:

* **Unit** — `JobsRegistry` driven directly against a tmp project store,
  with a fake hub. This is where the interesting behaviour lives: the
  definitions/runtime split (record `public/jobs.yaml` vs `.runtime/jobs.json`), the boot reconcile (no phantom `running` after a restart),
  and killing the process TREE rather than just the shell.
* **Wire** — the four endpoints the cockpit contract names, exercised over
  HTTP against a real daemon: `GET /jobs`, `POST /jobs`,
  `POST /jobs/<id>/stop|restart`, `DELETE /jobs/<id>`.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobs import JOBS_RECORD, JobsRegistry, _pid_is_our_session_leader  # noqa: E402
from paths import Paths  # noqa: E402
from storesvc import store_init  # noqa: E402

from conftest import STANDARD_TOOL, Daemon, store_call  # noqa: E402


class FakeHub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, payload: Dict[str, Any]) -> None:
        self.events.append(payload)

    def types(self) -> List[str]:
        return [e.get("type") for e in self.events]


def _project(root: Path) -> None:
    if (root / ".meshkore" / "project.db").exists():
        return
    tool = root / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(root, "jobs")


def _defs_text(root: Path) -> str:
    """The committed definitions: the body of record `public/jobs.yaml`."""
    return store_call(root, "show", JOBS_RECORD)["body"]


def _registry(tmp_path: Path) -> tuple[JobsRegistry, FakeHub, Paths]:
    _project(tmp_path)
    paths = Paths(tmp_path)
    hub = FakeHub()
    return JobsRegistry(paths, hub), hub, paths


def _wait(pred, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


# ── unit: storage split ──────────────────────────────────────────────────


def test_definitions_are_committable_and_state_is_runtime(tmp_path: Path) -> None:
    """JL-1 step 1: the command goes to the record `public/jobs.yaml` in
    project.db (travels with the repo); the pid goes to .runtime/jobs.json
    (per-machine, gitignored)."""
    reg, _hub, paths = _registry(tmp_path)
    code, body = reg.create({"id": "sleeper", "command": "sleep 30", "name": "Sleeper"})
    assert code == 201, body
    try:
        yaml = _defs_text(tmp_path)
        assert "id: sleeper" in yaml and 'command: "sleep 30"' in yaml
        assert "pid:" not in yaml, "runtime state must never reach the committed file"
        state = json.loads(paths.jobs_state_path.read_text())
        assert state["jobs"]["sleeper"]["status"] == "running"
        assert isinstance(state["jobs"]["sleeper"]["pid"], int)
    finally:
        reg.stop("sleeper")
        reg.shutdown()


def test_create_start_stop_restart_delete_cycle(tmp_path: Path) -> None:
    reg, hub, paths = _registry(tmp_path)
    try:
        code, _ = reg.create({"id": "sleeper", "command": "sleep 60"})
        assert code == 201
        job = reg.get("sleeper")
        assert job["status"] == "running" and job["pid"]
        assert job["uptime_sec"] is not None
        pid = job["pid"]

        assert reg.stop("sleeper")[0] is True
        assert _wait(lambda: reg.get("sleeper")["status"] == "stopped")
        assert reg.get("sleeper")["pid"] is None
        assert not _pid_is_our_session_leader(pid)

        assert reg.restart("sleeper")[0] is True
        assert reg.get("sleeper")["status"] == "running"
        assert reg.get("sleeper")["pid"] != pid

        code, body = reg.delete("sleeper")
        assert code == 200 and body["deleted"] is True
        assert reg.get("sleeper") is None
        assert "sleeper" not in _defs_text(tmp_path)
        assert "jobs.updated" in hub.types()
    finally:
        reg.shutdown()


def test_stop_kills_the_tree_not_just_the_shell(tmp_path: Path) -> None:
    """JL-1 step 5 — `npm run dev`-shaped jobs put the real server in a
    grandchild. Killing only the shell would orphan it (and keep the port)."""
    reg, _hub, _paths = _registry(tmp_path)
    marker = tmp_path / "grandchild.pid"
    cmd = f"sh -c 'sleep 60 & echo $! > {marker}; wait' "
    try:
        code, _ = reg.create({"id": "tree", "command": cmd})
        assert code == 201
        assert _wait(lambda: marker.exists())
        grandchild = int(marker.read_text().strip())
        assert reg.stop("tree")[0] is True
        alive = True
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                os.kill(grandchild, 0)
            except OSError:
                alive = False
                break
            time.sleep(0.1)
        assert not alive, f"grandchild {grandchild} survived the stop"
    finally:
        reg.delete("tree")
        reg.shutdown()


def test_boot_reconcile_marks_dead_jobs_stopped_and_never_restarts(
    tmp_path: Path,
) -> None:
    """JL-1 step 4 — a daemon restart must not leave phantom `running` rows,
    and must not silently re-grab a port by auto-starting anything."""
    _project(tmp_path)
    (tmp_path / ".meshkore" / ".runtime").mkdir(parents=True, exist_ok=True)
    store_call(
        tmp_path,
        "new",
        "records",
        f"id={JOBS_RECORD}",
        "kind=public",
        "body=version: 1\njobs:\n  - id: ghost\n    name: Ghost\n    command: sleep 60\n",
    )
    # A pid that is certainly not a live session leader.
    (tmp_path / ".meshkore" / ".runtime" / "jobs.json").write_text(
        json.dumps(
            {
                "version": 1,
                "jobs": {
                    "ghost": {
                        "status": "running",
                        "pid": 2147480000,
                        "started_at": "2026-09-20T00:00:00Z",
                        "log": None,
                    }
                },
            }
        )
    )
    reg, _hub, _paths = _registry(tmp_path)
    try:
        job = reg.get("ghost")
        assert job["status"] == "stopped"
        assert job["pid"] is None
        assert job["reason"] == "daemon-restart"
    finally:
        reg.shutdown()


def test_create_rejects_missing_command_and_duplicate_ids(tmp_path: Path) -> None:
    reg, _hub, _paths = _registry(tmp_path)
    try:
        assert reg.create({"id": "x"})[0] == 400
        assert reg.create({"id": "dup", "command": "true", "start": False})[0] == 201
        assert reg.create({"id": "dup", "command": "true", "start": False})[0] == 409
    finally:
        reg.shutdown()


def test_failed_command_is_reported_as_failed(tmp_path: Path) -> None:
    reg, _hub, _paths = _registry(tmp_path)
    try:
        reg.create({"id": "boom", "command": "exit 3"})
        assert _wait(lambda: reg.get("boom")["status"] == "failed")
        assert reg.get("boom")["exit_code"] == 3
    finally:
        reg.shutdown()


# ── wire: the endpoints the cockpit contract names ───────────────────────


@pytest.mark.cluster("empty")
def test_jobs_endpoints_roundtrip(daemon: Daemon) -> None:
    assert daemon.get("/jobs").status_code == 401, "/jobs must be portal-gated"

    r = daemon.get("/jobs", headers=daemon.auth)
    assert r.status_code == 200 and r.json()["jobs"] == []

    r = daemon.post(
        "/jobs", headers=daemon.auth, json={"id": "probe", "command": "sleep 60"}
    )
    assert r.status_code == 201, r.text
    assert r.json()["job"]["status"] == "running"

    r = daemon.get("/jobs", headers=daemon.auth)
    row = r.json()["jobs"][0]
    assert r.json()["running"] == 1
    # The contract the cockpit (JL-2) is built against.
    for field in ("name", "command", "status", "pid", "port", "uptime_sec"):
        assert field in row

    assert daemon.post("/jobs/probe/stop", headers=daemon.auth).status_code == 200
    assert daemon.get("/jobs/probe", headers=daemon.auth).json()["status"] == "stopped"
    assert daemon.post("/jobs/probe/restart", headers=daemon.auth).status_code == 200
    assert daemon.get("/jobs/probe", headers=daemon.auth).json()["status"] == "running"

    r = daemon.client.request(
        "DELETE", daemon.base + "/jobs/probe", headers=daemon.auth, timeout=30.0
    )
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert daemon.get("/jobs", headers=daemon.auth).json()["jobs"] == []


@pytest.mark.cluster("empty")
def test_unknown_job_is_a_resource_404(daemon: Daemon) -> None:
    r = daemon.get("/jobs/nope", headers=daemon.auth)
    assert r.status_code == 404 and r.json()["error"] == "unknown job"
    r = daemon.post("/jobs/nope/stop", headers=daemon.auth)
    assert r.status_code == 404
