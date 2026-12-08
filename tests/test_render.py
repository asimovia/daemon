"""§17 agent files (render.py / AgentInstructionsRenderer), edition 43.

The root agent files (CLAUDE.md, AGENTS.md, GEMINI.md) come only from the
project tool's `render`, built from the `preamble` and `operator_block` config
rows. The daemon renders at boot and whenever either row changes, and surfaces
standard-version drift; the preamble itself comes with the tool. In-process tests on a
real project store — no daemon subprocess."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import STANDARD_TOOL, store_call  # noqa: E402
from paths import Paths  # noqa: E402
from render import AgentInstructionsRenderer  # noqa: E402
from storesvc import store_config_get, store_config_set, store_init  # noqa: E402

pytestmark = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)

AGENT_FILES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md")


class _DummyHub:
    def __init__(self) -> None:
        self.events = []

    def broadcast(self, ev: dict) -> None:
        self.events.append(ev)


def _project(root: Path) -> Paths:
    tool = root / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(root, "render-fixture")
    store_config_set(root, "preamble", "# A stale preamble\n\nRule 1.\n")
    store_config_set(root, "operator_block", "# my-project\n\nProject rule A.\n")
    return Paths(root)


def test_boot_renders_every_agent_file_from_the_store(tmp_path: Path) -> None:
    r = AgentInstructionsRenderer(_project(tmp_path), _DummyHub())
    r.shutdown()
    for name in AGENT_FILES:
        text = (tmp_path / name).read_text()
        # the tool's own edition preamble replaces a stale row (§14.1)
        assert "edition 43" in text and "Rule 1." not in text
        assert "Project rule A." in text
    assert "Rule 1." not in store_config_get(tmp_path, "preamble")


def test_render_is_idempotent(tmp_path: Path) -> None:
    r = AgentInstructionsRenderer(_project(tmp_path), _DummyHub())
    assert r.render() == []
    r.shutdown()


def test_a_hand_edited_agent_file_is_healed(tmp_path: Path) -> None:
    paths = _project(tmp_path)
    store_call(tmp_path, "render")
    (tmp_path / "CLAUDE.md").write_text("hand edit\n")
    hub = _DummyHub()
    r = AgentInstructionsRenderer(paths, hub)
    assert "Project rule A." in (tmp_path / "CLAUDE.md").read_text()
    assert r.render() == []  # negative control: nothing left to heal
    r.shutdown()


def test_an_operator_block_change_reaches_the_files(tmp_path: Path) -> None:
    paths = _project(tmp_path)
    hub = _DummyHub()
    r = AgentInstructionsRenderer(paths, hub)
    store_config_set(tmp_path, "operator_block", "# my-project\n\nProject rule B.\n")
    assert sorted(r.render()) == sorted(AGENT_FILES)
    assert "Project rule B." in (tmp_path / "AGENTS.md").read_text()
    assert any(e.get("type") == "agent_instructions.rendered" for e in hub.events)
    r.shutdown()


def test_standard_drift_detection(tmp_path: Path) -> None:
    paths = _project(tmp_path)
    hub = _DummyHub()
    r = AgentInstructionsRenderer(paths, hub)
    local = r.local_standard_version
    assert local is not None
    r._fetch_standard_version = lambda: local + 1  # type: ignore[assignment]
    assert r.check_standard_drift() is True
    assert r.latest_standard_version == local + 1
    assert any(e.get("type") == "standard.drift" for e in hub.events)
    # a second poll while still drifted does NOT re-broadcast
    n = len([e for e in hub.events if e.get("type") == "standard.drift"])
    r.check_standard_drift()
    assert len([e for e in hub.events if e.get("type") == "standard.drift"]) == n
    r.shutdown()


def test_no_drift_when_current(tmp_path: Path) -> None:
    r = AgentInstructionsRenderer(_project(tmp_path), _DummyHub())
    local = r.local_standard_version
    r._fetch_standard_version = lambda: local  # type: ignore[assignment]
    assert r.check_standard_drift() is False
    # a failed fetch (None) must not flip drift or crash
    r._fetch_standard_version = lambda: None  # type: ignore[assignment]
    assert r.check_standard_drift() is False
    r.shutdown()


# ── PRIV-2: required sections (§17.7, HR-28) ────────────────────────────
