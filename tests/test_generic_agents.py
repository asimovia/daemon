"""test_generic_agents.py — GA-1..GA-4: the team in its minimal expression.

A roster of many fixed roles fills the agent list and confuses users; the
fewer things needed to define an agent, the better. So the thing that makes
an agent specialised is exactly two things the operator can see — the prompt
they wrote and the slice of the context map it names. The roster is the
store's `members` table (edition 43).

These tests pin the parts that are easy to regress by accident: the base
team a project is born with, derived look, system-member resolution, the tag
vocabulary (not re-derived from the prompt registry) and `⟦become⟧` parsing.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import team as T  # noqa: E402
from agent_types import KNOWN_AGENT_TYPES, _agent_type_from_conv_slug  # noqa: E402
from conftest import STANDARD_TOOL, store_call  # noqa: E402
from runner import ChatRunner  # noqa: E402
from storesvc import store_init  # noqa: E402

needs_tool = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)


class _P:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.meshkore = root / ".meshkore"
        self.runtime = self.meshkore / ".runtime"
        self.runtime.mkdir(parents=True, exist_ok=True)


def _project(root: Path) -> _P:
    tool = root / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(root, "generic")
    return _P(root)


# ── GA-1 · look and the base team ──────────────────────────────────────


@needs_tool
def test_emoji_and_colour_are_derived_not_stored(tmp_path: Path) -> None:
    p = _project(tmp_path)
    store_call(
        tmp_path, "new", "members", "id=deployer", "title=Deployer", "body=# Deployer\n"
    )
    (member,) = T.TeamStore(p).team_list()
    assert member["emoji"] == "🚀"
    assert member["color"].startswith("#")
    # Stable: a member must not change colour between two reads.
    assert T.derived_look("deployer") == T.derived_look("deployer")


def test_an_unknown_member_still_gets_a_glyph() -> None:
    emoji, color = T.derived_look("contracts-auditor")
    assert emoji == "🤖"
    assert color.startswith("#")


@needs_tool
def test_a_new_project_is_born_with_the_base_team(tmp_path: Path) -> None:
    """Standard v45 §15.3 — a new project is born with the Architect alone;
    the profiles it hands work to are optional cards."""
    p = _project(tmp_path)
    assert T.seed_members(tmp_path, T.BASE_TEAM) == ["a01"]
    store = T.TeamStore(p)
    assert sorted(store.ids()) == ["a01"]
    card = store.team_get("a01")
    assert card["frontmatter"]["title"] == "Architect Agent"
    # `context: []` — the Architect gets the pinned base; every other card
    # declares the narrow slice its work needs.
    assert card["frontmatter"]["context"] == []
    assert T.seed_members(tmp_path, T.BASE_TEAM) == []  # never overwrites
    assert {"developer", "git-manager", "deployer", "consultant"} <= set(
        T.OPTIONAL_SEEDS
    )
    assert store.team_seed_optional(["deployer"])["written"] == ["deployer"]
    assert store.team_get("deployer")["frontmatter"]["context"] == ["constraints"]


@needs_tool
def test_the_system_ids_resolve_under_both_spellings(tmp_path: Path) -> None:
    """A project seeded before the rename has `architect-master`. Both
    spellings have to resolve — including in the remote-control gate, where
    guessing wrong either locks the operator out or widens an auth check."""
    p = _project(tmp_path)
    store_call(
        tmp_path,
        "new",
        "members",
        "id=architect-master",
        "title=Architect",
        "model=opus",
    )
    assert (
        T.resolve_system_member(T.TeamStore(p), T.ARCHITECT_IDS) == "architect-master"
    )
    assert T.is_architect_id("architect-master")
    assert T.is_architect_id("architect")
    assert not T.is_architect_id("developer")


@needs_tool
def test_resolve_returns_empty_when_the_operator_deleted_the_card(
    tmp_path: Path,
) -> None:
    """Deleting the Architect is allowed. Callers must handle "" rather
    than assume the member exists."""
    p = _project(tmp_path)
    assert T.resolve_system_member(T.TeamStore(p), T.ARCHITECT_IDS) == ""


# ── GA-2 · one role, and the tag that is not a role ────────────────────


def test_the_tag_vocabulary_is_not_the_prompt_registry() -> None:
    """The known-types check used to be `t in AGENT_PROMPTS`, so collapsing
    the registry to one entry silently made `roadmap-architect` unknown —
    and the Orchestrator stopped getting its `[architect-wake]`
    continuation, with nothing failing loudly."""
    assert "roadmap-architect" in KNOWN_AGENT_TYPES
    assert _agent_type_from_conv_slug("roadmap-architect-abcde") == "roadmap-architect"


def test_the_retired_service_prefixes_imply_nothing() -> None:
    for conv in ("deploy-fix", "testing-suite", "db-migrate", "review-pr"):
        assert _agent_type_from_conv_slug(conv) is None


# ── GA-3 · become ──────────────────────────────────────────────────────


def _become(text: str) -> str | None:
    m = ChatRunner._BECOME_RE.match(text)
    return m.group(1) if m else None


def test_become_accepts_every_bracket_an_llm_actually_emits() -> None:
    """Models normalise rare Unicode to ASCII; a marker that only matches the
    canonical glyphs both fails to fire AND leaks into the chat bubble."""
    for raw in (
        "⟦become⟧ deployer\n",
        "[become] deployer\n",
        "[[become]] deployer\n",
        "【become】deployer\n",
        "⟦become⟧ `deployer`\n",
    ):
        assert _become(raw) == "deployer"


def test_become_rejects_things_that_are_not_member_ids() -> None:
    assert _become("⟦become⟧ Not An Id\n") is None
    assert _become("I will become the deployer now\n") is None
