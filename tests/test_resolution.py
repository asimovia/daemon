"""Task resolution record (`_persist_task_resolution`), edition 43.

When a turn anchored to a task ends, the daemon writes through the project
tool (`set`): on success with the task `done`, `completed_at` / `resolved_by`
/ `resolved_by_conv` and the turn's summary in the task's `resolution`
column; on a non-zero exit, `blocked` + `failed_at` + the reason — unless the
task is already `done`. In-process, on a real project store.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anchor import AnchorMixin  # noqa: E402
from anchorprogress import AnchorProgressMixin  # noqa: E402
from conftest import STANDARD_TOOL, store_call  # noqa: E402
from storesvc import store_init  # noqa: E402

pytestmark = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root


class _Sessions:
    def usage_total(self, conv: str) -> Dict[str, int]:
        return {"input_tokens": 1000, "output_tokens": 500}


class _Hub:
    def __init__(self) -> None:
        self.events = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _Daemon(AnchorMixin, AnchorProgressMixin):
    _TASK_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,31}$")

    def __init__(self, root: Path) -> None:
        self.paths = _Paths(root)
        self.chat_sessions = _Sessions()
        self.hub = _Hub()
        self.meta: Dict[str, Dict[str, Any]] = {"c1": {"task_id": "T1"}}

    def _conv_meta_load(self) -> Dict[str, Dict[str, Any]]:
        return self.meta


@pytest.fixture()
def d(tmp_path: Path) -> _Daemon:
    tool = tmp_path / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(tmp_path, "resolution")
    store_call(
        tmp_path,
        "new",
        "tasks",
        "id=T1",
        "title=T1",
        "module=general",
        "status=active",
        "body=# Spec\n\nDo the thing.\n",
    )
    return _Daemon(tmp_path)


def _task(d: _Daemon) -> Dict[str, Any]:
    return store_call(d.paths.root, "show", "T1")


def test_success_on_a_done_task_records_the_resolution(d: _Daemon) -> None:
    store_call(d.paths.root, "set", "T1", "status=done")
    d._persist_task_resolution(
        conv="c1", agent_id="developer", final_text="Shipped it.", exit_code=0
    )
    t = _task(d)
    assert t["resolution"].startswith("Shipped it.")
    assert (
        t["extra"]["resolved_by"] == "developer"
        and t["extra"]["resolved_by_conv"] == "c1"
    )
    assert t["extra"]["completed_at"]
    assert "Do the thing." in t["body"]  # the spec is untouched


def test_success_on_an_open_task_writes_nothing(d: _Daemon) -> None:
    rev = _task(d)["rev"]
    d._persist_task_resolution(
        conv="c1", agent_id="developer", final_text="Shipped it.", exit_code=0
    )
    assert _task(d)["rev"] == rev


def test_failure_blocks_the_task_with_the_reason(d: _Daemon) -> None:
    d._persist_task_resolution(
        conv="c1", agent_id="developer", final_text="boom", exit_code=2
    )
    t = _task(d)
    assert t["status"] == "blocked"
    assert "Failed — exit 2" in t["resolution"] and "boom" in t["resolution"]
    assert t["extra"]["failed_at"]


def test_a_late_failure_never_reopens_done_work(d: _Daemon) -> None:
    store_call(d.paths.root, "set", "T1", "status=done")
    d._persist_task_resolution(
        conv="c1", agent_id="developer", final_text="boom", exit_code=1
    )
    assert _task(d)["status"] == "done"


def test_progress_marker_sets_the_status_and_broadcasts(d: _Daemon) -> None:
    d._handle_anchor_progress("c1", {"t": "T1"}, raw="")
    assert _task(d)["status"] == "done"
    ev = [e for e in d.hub.events if e["type"] == "conv.task_completed"]
    assert ev and ev[0]["task_id"] == "T1" and ev[0]["new_status"] == "done"
    # negative control: an unknown task id writes nothing and says nothing
    d.hub.events.clear()
    d._handle_anchor_progress("c1", {"t": "T404"}, raw="")
    assert d.hub.events == []


def test_unanchored_conv_is_left_alone(d: _Daemon) -> None:
    d.meta = {"c1": {}}
    rev = _task(d)["rev"]
    d._persist_task_resolution(conv="c1", agent_id="x", final_text="y", exit_code=1)
    assert _task(d)["rev"] == rev
