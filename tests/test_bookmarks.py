"""Bookmarks — initiative `jobs-and-links`, task JL-4.

The decision under test: bookmarks are a SECTION of `links.yaml`, served by
the SAME `LinksRegistry` and announced by the SAME `links.updated` event.
There is no `bookmarks.yaml` and there never was one (verified 2026-09-20
across every project registered on this machine — nothing to migrate).

The regression this file exists for: every write round-trips
parse → mutate → emit, so an emitter that forgets a section ERASES it on the
next unrelated patch. `test_patching_a_module_preserves_bookmarks` pins that.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from paths import Paths  # noqa: E402
from registries import LinksRegistry  # noqa: E402

from conftest import Daemon  # noqa: E402


class FakeHub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, payload: Dict[str, Any]) -> None:
        self.events.append(payload)


def _registry(tmp_path: Path) -> tuple[LinksRegistry, FakeHub, Paths]:
    (tmp_path / ".meshkore" / "public").mkdir(parents=True, exist_ok=True)
    paths = Paths(tmp_path)
    hub = FakeHub()
    return LinksRegistry(paths, hub), hub, paths


def test_one_file_serves_modules_and_bookmarks(tmp_path: Path) -> None:
    reg, _hub, paths = _registry(tmp_path)
    try:
        paths.links_yaml.write_text(
            "version: 1\n"
            "modules:\n"
            "  - id: api\n"
            "    local:\n"
            "      url: http://localhost:8080\n"
            "\n"
            "bookmarks:\n"
            '  - id: cf\n    title: Cloudflare\n    url: "https://dash.cloudflare.com"\n'
            "    tags: [infra, ops]\n"
        )
        reg._mtime = None
        reg.reload(broadcast=True)
        d = reg.as_dict()
        assert [m["id"] for m in d["modules"]] == ["api"]
        assert d["bookmarks"] == [
            {
                "id": "cf",
                "url": "https://dash.cloudflare.com",
                "title": "Cloudflare",
                "tags": ["infra", "ops"],
            }
        ]
        assert not d["_errors"]
    finally:
        reg.shutdown()


def test_put_and_delete_bookmark(tmp_path: Path) -> None:
    reg, hub, paths = _registry(tmp_path)
    try:
        ok, msg = reg.put_bookmark("gh", {"title": "Repo", "url": "https://github.com"})
        assert ok, msg
        assert reg.get_bookmark("gh")["url"] == "https://github.com"
        assert "bookmarks:" in paths.links_yaml.read_text()
        assert any(e["type"] == "links.updated" for e in hub.events)
        assert "gh" in hub.events[-1]["bookmarks"]

        ok, _ = reg.put_bookmark("gh", {"title": "Renamed"})
        assert ok and reg.get_bookmark("gh")["title"] == "Renamed"

        assert reg.delete_bookmark("gh")[0] is True
        assert reg.get_bookmark("gh") is None
        assert reg.delete_bookmark("gh")[0] is False
    finally:
        reg.shutdown()


def test_creating_a_bookmark_needs_a_url(tmp_path: Path) -> None:
    reg, _hub, _paths = _registry(tmp_path)
    try:
        ok, msg = reg.put_bookmark("nope", {"title": "no url"})
        assert not ok and "url" in msg
    finally:
        reg.shutdown()


def test_patching_a_module_preserves_bookmarks(tmp_path: Path) -> None:
    """The emitter is the single write path for BOTH sections."""
    reg, _hub, paths = _registry(tmp_path)
    try:
        reg.put_bookmark("cf", {"title": "CF", "url": "https://dash.cloudflare.com"})
        ok, msg = reg.patch("api", {"prod": {"url": "https://api.meshkore.com"}})
        assert ok, msg
        text = paths.links_yaml.read_text()
        assert "dash.cloudflare.com" in text
        assert reg.get_bookmark("cf") is not None
        assert reg.get("api")["prod"]["url"] == "https://api.meshkore.com"
    finally:
        reg.shutdown()


def test_bookmarks_absent_keeps_the_file_section_free(tmp_path: Path) -> None:
    """Clusters with no bookmarks keep a links.yaml free of the new section."""
    reg, _hub, paths = _registry(tmp_path)
    try:
        reg.patch("api", {"notes": "hello"})
        assert "bookmarks:" not in paths.links_yaml.read_text()
        assert reg.as_dict()["bookmarks"] == []
    finally:
        reg.shutdown()


@pytest.mark.cluster("empty")
def test_bookmarks_over_http(daemon: Daemon) -> None:
    r = daemon.post(
        "/links/bookmarks/cf",
        headers=daemon.auth,
        json={"title": "Cloudflare", "url": "https://dash.cloudflare.com"},
    )
    assert r.status_code == 200, r.text
    r = daemon.get("/links", headers=daemon.auth)
    assert [b["id"] for b in r.json()["bookmarks"]] == ["cf"]
    r = daemon.get("/links/bookmarks", headers=daemon.auth)
    assert r.json()["bookmarks"][0]["title"] == "Cloudflare"
    r = daemon.client.request(
        "DELETE", daemon.base + "/links/bookmarks/cf", headers=daemon.auth, timeout=20.0
    )
    assert r.status_code == 200
    assert daemon.get("/links", headers=daemon.auth).json()["bookmarks"] == []
