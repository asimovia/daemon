"""The menu bar app's key (MSV-4): it opens the services and the panel, and no
other door."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localapp import LocalAppKey, allowed  # noqa: E402

from conftest import Daemon  # noqa: E402


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/services"),
        ("GET", "/services/machine/a"),
        ("GET", "/panel"),
        ("POST", "/services/machine/a/start"),
        ("POST", "/services/some-project/a/always-on"),
        ("POST", "/panel/pair"),
        ("DELETE", "/panel"),
    ],
)
def test_what_it_opens(method: str, path: str) -> None:
    assert allowed(method, path)


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/services"),  # defining a service is choosing a command
        ("DELETE", "/services/machine/a"),
        ("POST", "/services/machine/a"),
        ("POST", "/services/machine/a/delete"),
        ("PUT", "/services/machine/a/start"),
        ("GET", "/servicesx"),
        ("GET", "/state"),
        ("GET", "/credentials"),
        ("POST", "/chat/dispatch"),
        ("POST", "/jobs"),
        ("POST", "/shutdown"),
        ("POST", "/self-update"),
    ],
)
def test_what_it_does_not_open(method: str, path: str) -> None:
    assert not allowed(method, path)


def test_the_file_is_private_and_the_key_survives(tmp_path: Path) -> None:
    k = LocalAppKey(tmp_path)
    assert not k.opens("", "GET", "/services")
    assert not k.opens(None, "GET", "/services")
    k.publish(5573, True)
    first = json.loads(k.path.read_text())
    assert stat.S_IMODE(k.path.stat().st_mode) == 0o600
    again = LocalAppKey(tmp_path)
    again.publish(5574, False)
    second = json.loads(k.path.read_text())
    assert (second["port"], second["tls"]) == (5574, False)
    assert second["key"] == first["key"]
    assert again.opens(first["key"], "GET", "/services")
    assert not again.opens("ñ", "GET", "/services")
    k.path.write_text("{broken")
    again.publish(5574, False)
    assert len(json.loads(k.path.read_text())["key"]) == 43


def test_over_http(daemon: Daemon) -> None:
    made = daemon.post(
        "/services", headers=daemon.auth, json={"id": "probe", "command": "sleep 60"}
    )
    assert made.status_code in (200, 201), made.text
    info = json.loads((daemon.work / "global-ledger/local-app.json").read_text())
    assert daemon.base.endswith(f":{info['port']}")
    key = {"Authorization": f"Bearer {info['key']}"}
    row = daemon.get("/services", headers=key).json()["services"][0]
    assert (row["project_name"], row["page"]) == ("", None)
    url = "/services/machine/probe"
    assert daemon.post(url + "/start", headers=key).status_code == 200
    assert daemon.post(url + "/stop", headers=key).status_code == 200
    assert daemon.get("/panel", headers=key).json()["connected"] is False
    for method, path in [
        ("POST", "/services"),
        ("DELETE", url),
        ("GET", "/state"),
        ("GET", "/credentials"),
        ("POST", "/chat/dispatch"),
        ("PUT", "/credentials/x"),
    ]:
        r = daemon.client.request(
            method, daemon.base + path, headers=key, json={}, timeout=30.0
        )
        assert r.status_code == 401, (method, path, r.status_code)
