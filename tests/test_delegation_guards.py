"""test_delegation_guards.py — HD-1 / HD-2 (hierarchical-delegation), unit level.

The tree guards, the depth/ancestry helpers, the ⟦report⟧ capture and the
outcome mapping of the general delegate-wake — each exercised on the mixin
that owns it, wired to a tmp project the same way the real Daemon combines
them. The end-to-end version (real spawned daemon, real HTTP) lives in
test_delegation_live.py.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from convmeta import ConvMetaMixin  # noqa: E402
from coordination import CoordinationMixin  # noqa: E402
from coordwake import WakeMixin  # noqa: E402
from runneranchor import RunnerAnchorMixin  # noqa: E402


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = root / ".runtime"
        self.runtime.mkdir(parents=True, exist_ok=True)


class _Archive:
    def __init__(self) -> None:
        self.archived: set = set()

    def is_archived(self, conv: str) -> bool:
        return conv in self.archived


class _Tree(CoordinationMixin, WakeMixin, ConvMetaMixin):
    """Tree guards + wake, over a real conv_meta sidecar on disk."""

    def __init__(
        self, root: Path, cluster_data: Optional[Dict[str, Any]] = None
    ) -> None:
        self.paths = _Paths(root)
        self.cluster = SimpleNamespace(data=cluster_data or {}, id="test")
        self.hub = None
        self.chat_archive = _Archive()
        self.dispatched: List[Dict[str, Any]] = []

    # The wake goes through chat_dispatch; capture instead of spawning.
    def chat_dispatch(self, body: Dict[str, Any]):
        self.dispatched.append(body)
        return 202, {"conv": body["conv"]}

    def _broadcast_conv_activity(self, conv: str, **_: Any) -> None:
        pass


def _edge(t: _Tree, child: str, parent: Optional[str]) -> None:
    depth = t._conv_meta_depth(parent) + 1 if parent else 0
    t._conv_meta_set(child, "custom", None, parent_conv=parent, depth=depth)


# ── depth + ancestry ───────────────────────────────────────────────────


def test_depth_and_ancestors_follow_parent_conv(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "root", None)
    _edge(t, "a", "root")
    _edge(t, "b", "a")
    assert t._conv_meta_depth("root") == 0
    assert t._conv_meta_depth("a") == 1
    assert t._conv_meta_depth("b") == 2
    assert t._conv_meta_ancestors("b") == ["a", "root"]
    assert t._conv_meta_ancestors("root") == []


def test_pre_hd_child_without_depth_reads_as_depth_one(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    t._conv_meta_set("legacy", "custom", None, parent_conv="root")
    assert t._conv_meta_depth("legacy") == 1


def test_ancestry_walk_is_bounded_against_a_corrupt_sidecar(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    t._conv_meta_set("a", "custom", None, parent_conv="b")
    t._conv_meta_set("b", "custom", None, parent_conv="a")
    assert t._conv_meta_ancestors("a") == ["b"]  # stops when it sees itself


# ── the three guards ───────────────────────────────────────────────────


def _check(t: _Tree, conv: str, parent: str, live: List[str]):
    depth = t._conv_meta_depth(parent) + 1
    return t._delegation_tree_check(
        conv=conv,
        parent_conv=parent,
        depth=depth,
        live=live,
        all_meta=t._conv_meta_load(),
    )


def test_cycle_self_and_ancestor_are_refused(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "root", None)
    _edge(t, "a", "root")
    _edge(t, "b", "a")
    assert _check(t, "a", "a", [])[0] == 409
    code, body = _check(t, "root", "b", [])  # root delegating under its grandchild
    assert code == 409 and body["error"] == "delegation-cycle"
    assert body["ancestors"] == ["b", "a", "root"]


def test_depth_cap_default_three_and_configurable(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "root", None)
    _edge(t, "d1", "root")
    _edge(t, "d2", "d1")
    _edge(t, "d3", "d2")
    assert _check(t, "d3-again", "d2", []) is None  # depth 3 == cap: allowed
    code, body = _check(t, "d4", "d3", [])
    assert code == 409 and body["error"] == "delegation-depth-exceeded"
    assert body["depth"] == 4 and body["max_depth"] == 3

    wide = _Tree(tmp_path / "wide", {"delegation": {"max_depth": 5}})
    _edge(wide, "root", None)
    _edge(wide, "d1", "root")
    _edge(wide, "d2", "d1")
    _edge(wide, "d3", "d2")
    assert _check(wide, "d4", "d3", []) is None


def test_fan_out_counts_every_live_child_not_only_workers(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "root", None)
    for c in ("c1", "c2", "c3"):
        _edge(t, c, "root")
    _edge(t, "other-child", "elsewhere")
    code, body = _check(t, "c4", "root", ["c1", "c2", "c3", "other-child"])
    assert code == 429 and body["error"] == "wave-cap-reached"
    assert body["children"] == ["c1", "c2", "c3"]
    # One finishes → a slot frees.
    assert _check(t, "c4", "root", ["c1", "c2", "other-child"]) is None


def test_re_entering_an_existing_child_bypasses_depth_and_fan_out(
    tmp_path: Path,
) -> None:
    """A follow-up turn from the parent on an existing child is not a new
    edge: it must pass even with the wave full or the depth at the cap."""
    t = _Tree(tmp_path)
    _edge(t, "root", None)
    for c in ("c1", "c2", "c3"):
        _edge(t, c, "root")
    assert _check(t, "c1", "root", ["c1", "c2", "c3"]) is None


# ── ⟦report⟧ capture ───────────────────────────────────────────────────


class _Runner(RunnerAnchorMixin):
    _ANCHOR_OPEN = r"(?:⟦|〚|【|\[\[?)"
    _ANCHOR_CLOSE = r"(?:⟧|〛|】|\]\]?)"
    _ANCHOR_RE = re.compile(
        _ANCHOR_OPEN + r"anchor" + _ANCHOR_CLOSE + r"\s*(\{[^\n]*\})\s*(?:\n|$)"
    )
    _ANCHOR_PROGRESS_RE = re.compile(
        _ANCHOR_OPEN
        + r"anchor-progress"
        + _ANCHOR_CLOSE
        + r"\s*(\{[^\n]*\})\s*(?:\n|$)"
    )
    _REPORT_RE = re.compile(
        _ANCHOR_OPEN + r"report" + _ANCHOR_CLOSE + r"\s*(\{[^\n]*\})\s*(?:\n|$)"
    )

    def __init__(self) -> None:
        self.conv = "child"
        self.report = None
        self.daemon = None


def test_report_is_captured_and_stripped_from_the_final_text() -> None:
    r = _Runner()
    final = 'Done, shipped it.\n\n⟦report⟧ {"outcome":"success","commit":"abc1234","tests":"green"}\n'
    cleaned = r._strip_all_anchor_markers(final)
    assert r.report == {"outcome": "success", "commit": "abc1234", "tests": "green"}
    assert "report" not in cleaned and cleaned.strip() == "Done, shipped it."


def test_report_accepts_ascii_brackets_and_survives_the_delta_path() -> None:
    r = _Runner()
    visible = r._strip_anchor_progress(
        'partial…\n[report] {"outcome":"partial","next":"tests"}\n'
    )
    assert r.report == {"outcome": "partial", "next": "tests"}
    assert visible.strip() == "partial…"


def test_malformed_report_is_stripped_and_yields_no_report() -> None:
    r = _Runner()
    cleaned = r._strip_all_anchor_markers("ok\n⟦report⟧ {not json}\n")
    assert r.report is None
    assert "report" not in cleaned


# ── the general wake ───────────────────────────────────────────────────


def _wake(t: _Tree, **kw: Any) -> Dict[str, Any]:
    base = dict(
        child_conv="child",
        child_agent_id="A9",
        child_final_text="did the thing",
        child_exit=0,
        child_report=None,
    )
    base.update(kw)
    t._maybe_wake_parent_architect(**base)
    assert len(t.dispatched) == 1, t.dispatched
    return t.dispatched[0]


def test_any_parent_type_is_woken_with_the_report(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "parent", None)
    t._conv_meta_set("parent", "custom", None, member="developer")
    _edge(t, "child", "parent")
    body = _wake(t, child_report={"outcome": "success", "commit": "abc1234"})
    assert body["conv"] == "parent"
    assert body["author"] == "delegate-wake"
    assert body["member"] == "developer"  # the parent's own engine, not the child's
    assert "[delegate-wake]" in body["text"]
    assert "VERDICT: ✓ success" in body["text"]
    assert '"commit": "abc1234"' in body["text"]


def test_missing_report_is_an_explicit_failure(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "parent", None)
    _edge(t, "child", "parent")
    body = _wake(t, child_report=None)
    assert "no-report" in body["text"]
    assert "VERDICT: ✗" in body["text"]


def test_non_zero_exit_overrides_a_happy_report(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "parent", None)
    _edge(t, "child", "parent")
    body = _wake(t, child_exit=137, child_report={"outcome": "success"})
    assert "VERDICT: ✗ failed exit=137" in body["text"]


def test_wake_to_an_archived_parent_is_dropped(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    _edge(t, "parent", None)
    _edge(t, "child", "parent")
    t.chat_archive.archived.add("parent")
    t._maybe_wake_parent_architect(
        child_conv="child", child_agent_id=None, child_final_text="x", child_exit=0
    )
    assert t.dispatched == []


def test_roadmap_architect_parent_keeps_its_own_wake_shape(tmp_path: Path) -> None:
    """The architect SOP reads [architect-wake] + the matrix verdicts; a
    child report must feed it, not replace it."""
    t = _Tree(tmp_path)
    t._conv_meta_set("roadmap-architect-abcde", "roadmap-architect", "A1")
    _edge(t, "work-x", "roadmap-architect-abcde")
    # PauseMixin helpers the architect branch calls — stub the two it needs.
    t._classify_subagent_final = lambda preview, exit_code: "no-commit"  # type: ignore[attr-defined]
    t._bump_task_failure = lambda task_id: 1  # type: ignore[attr-defined]
    t._roadmap_pass_complete = lambda: False  # type: ignore[attr-defined]
    body = _wake(
        t,
        child_conv="work-x",
        child_report={"outcome": "failed", "next": "needs creds"},
    )
    assert body["author"] == "architect-wake"
    assert "[architect-wake]" in body["text"]
    assert "Child report:" in body["text"] and '"next": "needs creds"' in body["text"]
