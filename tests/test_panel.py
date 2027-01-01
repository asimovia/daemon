"""The panel (MSV-5): silent until asked, outbound only, and nothing leaves the
machine but the agreed fields."""

from __future__ import annotations

import hashlib
import http.server
import json
import stat
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import panel  # noqa: E402
import services  # noqa: E402
from panel import PanelReporter, panel_cli, snapshot  # noqa: E402

from test_services import _define, mgr  # noqa: E402, F401


@pytest.fixture
def cloud(monkeypatch) -> Iterator[SimpleNamespace]:
    state = SimpleNamespace(calls=[], status=200, answers={})

    class H(http.server.BaseHTTPRequestHandler):
        def _do(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state.calls.append(
                (
                    self.command,
                    self.path,
                    json.loads(body or b"null"),
                    dict(self.headers),
                )
            )
            self.send_response(state.status)
            if state.status == 302:
                self.send_header("Location", "/elsewhere")
            self.end_headers()
            said = state.answers.get(self.path)
            self.wfile.write(
                json.dumps(said or {"stop": "machine/a", "command": "x"}).encode()
            )

        do_POST = do_DELETE = do_GET = _do  # noqa: N815

        def log_message(self, *a: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("MESHKORE_PANEL_URL", f"http://127.0.0.1:{srv.server_port}")
    yield state
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def box(mgr) -> SimpleNamespace:  # noqa: F811
    d = mgr.daemon
    d.services = mgr
    d.global_ledger.load_projects = lambda: {
        "projects": [{"id": "users-someone-docs", "name": "Nice"}]
    }
    return d


def test_nothing_is_sent_until_the_owner_asks(box, cloud) -> None:
    assert PanelReporter(box).tick() is None
    assert cloud.calls == []


def test_pairing_keeps_the_key_private_and_the_code_out_of_the_request(
    box, cloud, capsys
) -> None:
    root = box.global_ledger.root
    assert panel_cli("on", root, open_page=False) == 0
    f = root / "panel.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    code = capsys.readouterr().out.strip().rpartition("#code=")[2]
    method, path, body, _ = cloud.calls[0]
    assert (method, path) == ("POST", "/api/machine/pair")
    assert body == {"code_hash": hashlib.sha256(code.encode()).hexdigest()}
    before = f.read_text()
    assert panel_cli("on", root, open_page=False) == 0  # a new link, the same machine
    assert f.read_text() == before


def test_reports_on_change_and_on_the_beat(box, cloud) -> None:
    panel_cli("on", box.global_ledger.root, open_page=False)
    r = PanelReporter(box)
    assert r.tick(1000) == 200
    assert r.tick(1100) is None  # nothing new
    _define(box.services, id="a", name="A", link="https://a.example/")
    assert r.tick(1101) == 200
    _define(box.services, id="b", name="B", link="https://b.example/")
    assert r.tick(1110) is None  # too soon after the last one
    assert r.tick(1122) == 200
    assert r.tick(1122 + panel._BEAT_SEC) == 200


def test_only_the_agreed_fields_leave(box, cloud) -> None:
    _define(
        box.services,
        id="a",
        name="A",
        project="P",
        command="run --token SECRET",
        cwd="/SECRET",
        env={"K": "SECRET"},
        notes="SECRET",
        port=9,
        health={"type": "http", "path": "/"},
    )
    _define(
        box.services,
        id="b",
        parent="machine/a",
        notes="SECRET",
        port=8,
        health={"type": "http", "path": "/health"},
    )
    snap = snapshot(box, "salt")
    assert "SECRET" not in json.dumps(snap)
    a, b = snap["services"]
    assert set(a) == {
        "key",
        "name",
        "project",
        "phase",
        "managed",
        "always_on",
        "port",
        "parent",
        "handover",
        "link",
    }
    assert a["link"] == "http://localhost:9/"
    assert b["link"] is None  # an endpoint is not a page
    assert b["project"] == ""
    assert b["parent"] == a["key"]


def test_a_project_id_made_from_a_path_never_leaves(box, tmp_path) -> None:
    from test_services import _add_project

    reg = _add_project(box.services, tmp_path / "p", "users-someone-docs")
    assert reg.create({"id": "web", "name": "Web", "command": "true"})[0] in (200, 201)
    snap = snapshot(box, "salt")
    assert "someone" not in json.dumps(snap)
    assert snap["projects"] == ["Nice"] == [s["project"] for s in snap["services"]]


def test_an_answer_is_never_an_order_nor_followed(box, cloud) -> None:
    panel_cli("on", box.global_ledger.root, open_page=False)
    cloud.calls.clear()
    cloud.status = 302
    assert PanelReporter(box).tick(1000) == 302
    assert [c[1] for c in cloud.calls] == ["/api/machine/snapshot"]


def test_waits_for_the_passkey_backs_off_and_ends_when_removed(box, cloud) -> None:
    root = box.global_ledger.root
    panel_cli("on", root, open_page=False)
    r = PanelReporter(box)
    cloud.status = 409
    assert r.tick(1000) == 409
    assert r.tick(1011) == 409
    cloud.status = 500
    assert r.tick(1022) == 500
    assert r.tick(1050) is None
    assert r.tick(1063) == 500
    assert r.tick(1063 + 79) is None
    cloud.status = 401
    assert r.tick(1063 + 81) == 401
    assert not (root / "panel.json").exists()
    assert r.tick(9999) is None


def test_off_removes_the_machine_and_keeps_the_key_if_it_could_not(box, cloud) -> None:
    root = box.global_ledger.root
    panel_cli("on", root, open_page=False)
    cloud.status = 500
    assert panel_cli("off", root) == 1
    assert (root / "panel.json").exists()
    cloud.status = 200
    assert panel_cli("off", root) == 0
    assert cloud.calls[-1][:2] == ("DELETE", "/api/machine")
    assert not (root / "panel.json").exists()


@pytest.mark.parametrize(
    "link",
    [
        "http://a.example/",
        "https://u:p@a.example/",
        "https://a.example/?token=x",
        "https://a.example/#x",
        "javascript:alert(1)",
        "https://a b/",
        7,
    ],
)
def test_links_with_secrets_or_without_tls_are_refused(mgr, link) -> None:  # noqa: F811
    assert mgr.define({"id": "a", "link": link})[0] == 400


def test_a_published_address_is_checked_seldom(mgr, monkeypatch) -> None:  # noqa: F811
    asked: list[str] = []
    answer = {"ok": True, "detail": "HTTP 200"}
    monkeypatch.setattr(services, "_probe_link", lambda u: (asked.append(u), answer)[1])
    _define(mgr, id="a", link="https://a.example/")
    assert mgr.get("machine/a")["phase"] == "unknown"
    mgr.probe_all()
    mgr.probe_all()
    assert asked == ["https://a.example/"]
    assert mgr.get("machine/a")["phase"] == "running"
    monkeypatch.setattr(services, "_LINK_EVERY_SEC", -1)
    answer = {"ok": False, "detail": "HTTP 500"}
    mgr.probe_all()
    assert mgr.get("machine/a")["phase"] == "unhealthy"


def test_the_owners_order_is_data_and_nothing_else_is_taken(box, cloud) -> None:
    root = box.global_ledger.root
    panel_cli("on", root, open_page=False)
    r = PanelReporter(box)
    assert r.tick() == 200
    assert r.state()["main"] is None, "the answer's `stop` and `command` do nothing"
    assert panel._names(["a", 1, "b" * 200]) == ["a", "b" * 80]
    assert panel._names({"a": 1}) is None


# ── the one thing the panel can ask (MSV-11) ─────────────────────────────
def _asked(cloud: SimpleNamespace) -> list[Any]:
    return [b for _, p, b, _ in cloud.calls if p.endswith("/orders/result")]


def test_the_owner_ends_a_handover_from_the_panel(box, cloud) -> None:
    m, key = box.services, "machine/a"
    _define(m, id="a", command="sleep 60", always_on=True)
    panel_cli("on", box.global_ledger.root, open_page=False)
    r = PanelReporter(box)
    assert r.tick() == 200
    cloud.calls.clear()
    assert r.orders(0.0) == [] and cloud.calls == [], "nobody holds anything"

    m.take(key, {"session": "s"})
    hid = m.get(key)["handover"]["id"]
    bad = [
        {"id": "1", "handover": "ff" * 8},
        {"id": "2", "handover": key, "action": "stop"},
        {"id": "3", "service": key},
        {"id": "4", "handover": [hid]},
        {"handover": hid},
        "x",
    ]
    cloud.answers["/api/machine/orders"] = {"orders": bad, "command": "x"}
    assert r.orders(100.0) == ["already_ended"] * 4
    assert m.get(key)["handover"]["id"] == hid, "only that handover's id ends it"

    cloud.answers["/api/machine/orders"] = {"orders": [{"id": "9", "handover": hid}]}
    assert r.orders(105.0) == [], "not before its turn"
    cloud.calls.clear()
    assert r.orders(111.0) == ["started"]
    assert _asked(cloud) == [{"id": "9", "result": "started"}]
    row = m.get(key)
    assert row["handover"] is None and row["status"] == "running"

    m.take(key, {"session": "s"})  # a later one: the old order does not reach it
    assert r.orders(200.0) == ["already_ended"]
    assert m.get(key)["handover"] is not None


def test_a_broken_handover_file_does_not_end_reporting(box, cloud, monkeypatch) -> None:
    panel_cli("on", box.global_ledger.root, open_page=False)
    box.services.handovers.path.write_text("{broken")
    monkeypatch.setattr(panel, "_TICK_SEC", 0.02)
    r = PanelReporter(box)
    r.start()
    for _ in range(100):
        if r.state()["connected"]:
            break
        threading.Event().wait(0.05)
    r.stop()
    assert r.state()["connected"]
