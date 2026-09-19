"""test_singleton_autobind.py — DM-CLI-18: Run All dispatches name a profile.

A Run All / external dispatch carries only `agent_type`
(e.g. roadmap-architect) with no `member` — so the roster instance's
client/model/provider never applied and the turn silently ran daemon
defaults (observed 2026-09-19: the orchestrator ficha said codex while
its convs ran claude-code/anthropic into a burned quota).

`TeamMixin._singleton_for_agent_type` is the generic repair: bind the
conv when EXACTLY one singleton claims the agent_type and it holds no
other live conv. Every miss mode returns None so the dispatch stays
memberless — today's behavior, no regression.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from convmeta import ConvMetaMixin  # noqa: E402
from runnerspawn import RunnerSpawnMixin  # noqa: E402
from teamsvc import TeamMixin  # noqa: E402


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


class _TeamStore:
    def __init__(self, members: List[Dict[str, Any]]) -> None:
        self._members = members

    def team_list(self) -> List[Dict[str, Any]]:
        return [dict(m) for m in self._members]


class _H(TeamMixin, ConvMetaMixin):
    def __init__(self, root: Path, members: List[Dict[str, Any]]) -> None:
        self.paths = _Paths(root)
        self.chat_archive = _Archive()
        self.team_store = _TeamStore(members)


def _orch(**kw: Any) -> Dict[str, Any]:
    m: Dict[str, Any] = {
        "id": "roadmap-orchestrator",
        "kind": "singleton",
        "agent_type": "roadmap-architect",
    }
    m.update(kw)
    return m


def test_exactly_one_claimant_binds(tmp_path: Path) -> None:
    h = _H(tmp_path, [_orch()])
    assert (
        h._singleton_for_agent_type("roadmap-architect", exclude_conv="c-new")
        == "roadmap-orchestrator"
    )


def test_no_claimant_returns_none(tmp_path: Path) -> None:
    h = _H(tmp_path, [_orch(agent_type="other-type")])
    assert (
        h._singleton_for_agent_type("roadmap-architect", exclude_conv="c-new") is None
    )


def test_ambiguous_claimants_return_none(tmp_path: Path) -> None:
    h = _H(
        tmp_path,
        [_orch(), _orch(id="roadmap-orchestrator-2")],
    )
    assert (
        h._singleton_for_agent_type("roadmap-architect", exclude_conv="c-new") is None
    )


def test_non_singleton_claimant_is_ignored(tmp_path: Path) -> None:
    h = _H(tmp_path, [_orch(kind="standard")])
    assert (
        h._singleton_for_agent_type("roadmap-architect", exclude_conv="c-new") is None
    )


def test_live_conflict_elsewhere_returns_none(tmp_path: Path) -> None:
    h = _H(tmp_path, [_orch()])
    h._conv_meta_set("c-live", "roadmap-architect", None, member="roadmap-orchestrator")
    assert (
        h._singleton_for_agent_type("roadmap-architect", exclude_conv="c-new") is None
    )


def test_same_conv_rebind_is_fine(tmp_path: Path) -> None:
    # Chained turns on the already-bound conv must keep resolving.
    h = _H(tmp_path, [_orch()])
    h._conv_meta_set("c-mine", "roadmap-architect", None, member="roadmap-orchestrator")
    assert (
        h._singleton_for_agent_type("roadmap-architect", exclude_conv="c-mine")
        == "roadmap-orchestrator"
    )


def test_blank_agent_type_returns_none(tmp_path: Path) -> None:
    h = _H(tmp_path, [_orch()])
    assert h._singleton_for_agent_type("", exclude_conv="c-new") is None
    assert h._singleton_for_agent_type("  ", exclude_conv="c-new") is None


def test_origin_tag_names_conv_client_provider_model() -> None:
    ns = SimpleNamespace(
        conv="c1", client="codex", provider="anthropic", model="gpt-5.6-sol"
    )
    assert RunnerSpawnMixin._origin_tag(ns) == "c1 · codex/anthropic · gpt-5.6-sol"


def test_origin_tag_defaults_mirror_spawn() -> None:
    ns = SimpleNamespace(conv="c2", client=None, provider=None, model=None)
    assert RunnerSpawnMixin._origin_tag(ns) == "c2 · claude-code/anthropic · -"
