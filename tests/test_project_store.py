"""§46 — the daemon as a client of the project's own tool.

The tool's own behaviour is tested with the standard (api/edge/tests/standard-tool).
Here: the daemon accepts only pinned builds, refuses unmigrated projects with the
fix, and its /project routes are thin pass-throughs behind the portal token.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import shutil
from pathlib import Path

import pytest

from conftest import STANDARD_TOOL, Daemon, _write

DAEMON_DIR = Path(__file__).resolve().parents[1]
STANDARD_JSON = STANDARD_TOOL.parents[1] / "standard.json"

pytestmark = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)


def _pins_in_storesvc() -> set:
    sys.path.insert(0, str(DAEMON_DIR))
    try:
        import storesvc  # noqa: PLC0415

        return set(storesvc.ST_TOOL_PINS)
    finally:
        sys.path.remove(str(DAEMON_DIR))


def test_daemon_pins_equal_the_standard() -> None:
    std = json.loads(STANDARD_JSON.read_text())["project_db"]["tool"]
    assert _pins_in_storesvc() == set(std["pins"])
    assert hashlib.sha256(STANDARD_TOOL.read_bytes()).hexdigest() in std["pins"]


def test_routes_require_the_portal_token(daemon: Daemon) -> None:
    assert daemon.get("/project").status_code == 401
    assert daemon.get("/project/agents").status_code == 401
    assert daemon.post("/project", json={"argv": ["ready"]}).status_code == 401


def test_unmigrated_tree_is_refused_at_boot(tmp_path: Path) -> None:
    """A `.meshkore/` tree without project.db needs the tool's `migrate`; the
    daemon names the fix and does not start."""
    _write(tmp_path, ".meshkore/public/cluster.yaml", "version: 1\nid: old\n")
    r = subprocess.run(
        [
            sys.executable,
            str(DAEMON_DIR / "daemon.py"),
            "--port",
            "1",
            "--root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "MESHKORE_DAEMON_NO_BOOT_UPDATE": "1",
            "MESHKORE_GLOBAL_ROOT": str(tmp_path / "g"),
        },
    )
    assert r.returncode != 0
    assert "migrate" in (r.stdout + r.stderr)


def test_unpinned_tool_is_refused(daemon: Daemon) -> None:
    """Negative control: one changed byte in the project's tool and the daemon won't load it."""
    tool = daemon.root / ".meshkore" / "tool" / "meshkore.py"
    tool.write_text(tool.read_text() + "\n# local edit\n")
    r = daemon.get("/project", headers=daemon.auth)
    assert r.status_code == 409 and r.json()["error"] == "unpinned_tool"


def test_routes_pass_through_to_the_tool(daemon: Daemon) -> None:
    h = daemon.auth
    assert daemon.get("/project", headers=h).status_code == 200
    r = daemon.post(
        "/project",
        json={
            "argv": [
                "new",
                "tasks",
                "id=T-1",
                "title=Wire the frobnicator",
                "module=general",
            ]
        },
        headers=h,
    )
    assert r.status_code == 200, r.text
    t = daemon.get("/project/show?ref=T-1", headers=h).json()
    assert t["status"] == "backlog" and t["title"] == "Wire the frobnicator"
    hits = daemon.get("/project/search?q=frobnicator", headers=h).json()["results"]
    assert hits[0]["id"] == "T-1"
    assert any(
        x["id"] == "T-1"
        for x in daemon.get("/project/ready", headers=h).json()["results"]
    )

    # same rules as the CLI
    bad = daemon.post(
        "/project", json={"argv": ["set", "T-1", "status=zzz"]}, headers=h
    )
    assert bad.status_code == 422 and "status must be one of" in bad.json()["error"]
    rev = t["rev"]
    assert (
        daemon.post(
            "/project",
            json={"argv": ["set", "T-1", "priority=high", "--if-rev", str(rev)]},
            headers=h,
        ).status_code
        == 200
    )
    stale = daemon.post(
        "/project",
        json={"argv": ["set", "T-1", "priority=low", "--if-rev", str(rev)]},
        headers=h,
    )
    assert stale.status_code == 409

    # what HTTP must never reach
    assert (
        daemon.post(
            "/project", json={"argv": ["merge-driver", "a", "b", "c"]}, headers=h
        ).status_code
        == 403
    )
    assert (
        daemon.post(
            "/project", json={"argv": ["show", "T-1", "--project=/"]}, headers=h
        ).status_code
        == 403
    )
    assert daemon.post("/project", json={"argv": []}, headers=h).status_code == 400
    assert daemon.get("/project/nope", headers=h).status_code == 404
    assert daemon.get("/project/search", headers=h).status_code == 400
    assert daemon.get("/project/show?ref=NOPE", headers=h).status_code == 404

    # live state lands in the ignored runtime.db and reads back through agents
    assert (
        daemon.post(
            "/project",
            json={"argv": ["state", "developer", "--status", "working"]},
            headers=h,
        ).status_code
        == 200
    )
    assert (daemon.root / ".meshkore" / "runtime.db").is_file()


def test_member_set_internal_revokes_its_gateway_token(daemon: Daemon) -> None:
    """Exposure is read from the store at auth time: `set <member>
    exposure=internal` through the tool refuses the token minted while the
    member was external, with no daemon call in between."""
    from conftest import store_call

    store_call(
        daemon.root,
        "new",
        "members",
        "id=helper",
        "title=Helper",
        "exposure=external",
        "body=# Helper\n",
    )
    r = daemon.post("/team/helper/token/rotate", headers=daemon.auth)
    assert r.status_code == 200, r.text
    bearer = {"Authorization": f"Bearer {r.json()['token']}"}
    # Negative control: while external the token authenticates (an empty
    # ask is refused only for its body).
    r = daemon.post("/team/helper/ask", headers=bearer, json={"text": ""})
    assert r.status_code == 400 and r.json()["error"] == "text required"
    assert (
        daemon.post(
            "/team/helper/ask",
            headers={"Authorization": "Bearer nope"},
            json={"text": ""},
        ).status_code
        == 401
    )

    store_call(daemon.root, "set", "helper", "exposure=internal")
    r = daemon.post("/team/helper/ask", headers=bearer, json={"text": "hi"})
    assert r.status_code == 403 and r.json()["error"] == "member_not_exposed"


def test_team_ask_on_an_unpinned_tool_is_409_not_500(daemon: Daemon) -> None:
    """A daemon that lags the project's tool answers the team gateway with the
    refusal (409 + fix), never an opaque 500: the gateway once went down with
    500s because the tool was a newer build than the daemon pinned."""
    from conftest import store_call

    store_call(
        daemon.root,
        "new",
        "members",
        "id=helper",
        "title=Helper",
        "exposure=external",
        "body=# Helper\n",
    )
    r = daemon.post("/team/helper/token/rotate", headers=daemon.auth)
    assert r.status_code == 200, r.text
    bearer = {"Authorization": f"Bearer {r.json()['token']}"}
    tool = daemon.root / ".meshkore" / "tool" / "meshkore.py"
    tool.write_text(tool.read_text() + "\n# newer build\n")
    r = daemon.post("/team/helper/ask", headers=bearer, json={"text": "hi"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["error"] == "unpinned_tool" and "update the daemon" in body["fix"]


def test_a_refused_project_never_stops_the_daemon(tmp_path: Path) -> None:
    """Negative control for boot: an unmigrated folder and an unpinned tool are
    recorded on the Cluster, not raised."""
    sys.path.insert(0, str(DAEMON_DIR))
    try:
        from cluster import Cluster  # noqa: PLC0415
        from paths import Paths  # noqa: PLC0415

        (tmp_path / ".meshkore").mkdir()
        c = Cluster(Paths(tmp_path))
        assert c.refused == "not_migrated" and c.id == "unknown"
        tool = tmp_path / ".meshkore" / "tool" / "meshkore.py"
        tool.parent.mkdir(parents=True)
        shutil.copy(STANDARD_TOOL, tool)
        subprocess.run(
            [sys.executable, str(tool), "--project", str(tmp_path), "init", "x"],
            check=True,
            capture_output=True,
        )
        tool.write_text(tool.read_text() + "\n# local edit\n")
        c.reload()
        assert c.refused.startswith("unpinned_tool")
    finally:
        sys.path.remove(str(DAEMON_DIR))
