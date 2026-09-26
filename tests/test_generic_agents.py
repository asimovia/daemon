"""test_generic_agents.py — GA-1..GA-4: the team in its minimal expression.

The operator's verdict on the old model (2026-09-26): "esta fórmula de
tener un arquitecto, un orquestrador del roadmap, luego un agente que hace
el deploy, un agente que hace el developer de la API… al final se llena la
lista de agentes y confunden al usuario", and "cuantas menos cosas para
definir un agente mejor".

So: eighteen frontmatter keys became six, eight agent_types became one, ten
seeded members became five, and the thing that makes an agent specialised
is now exactly two things the operator can see — the prompt they wrote and
the slice of the knowledge tree it names.

These tests pin the parts that are easy to regress by accident: the
migration must not eat an operator's prose, the tag vocabulary must not be
re-derived from the prompt registry, and the catalog must stay derived.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import team as T  # noqa: E402
from agent_types import KNOWN_AGENT_TYPES, _agent_type_from_conv_slug  # noqa: E402
from runner import ChatRunner  # noqa: E402


class _P:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.meshkore = root / ".meshkore"
        self.team_dir = self.meshkore / "team"
        self.runtime = self.meshkore / ".runtime"
        self.team_dir.mkdir(parents=True, exist_ok=True)
        self.runtime.mkdir(parents=True, exist_ok=True)


LEGACY_CARD = """---
id: deployer
name: "Deployer"
emoji: "🚀"
color: "#F59E0B"
kind: profile
required: false
agent_type: deploy
client: claude-code
provider: anthropic
model: sonnet
effort: default
pinned_order: 30
owns: "Releases and deploys."
delegates_to:
  - developer
never: "Write features."
refs:
  - .meshkore/workflows/W2-deploy.md
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-09-21
---
# Deployer

You own releases. Follow the W-runbook — `git commit -m "fix #3"` and
`notes: something # with a hash` must survive this round-trip.
"""


# ── GA-1 · the migration ───────────────────────────────────────────────


def test_migration_keeps_the_operators_prose_byte_identical(tmp_path: Path) -> None:
    """The body is the one thing in a member file the operator authored by
    hand. A migration that reflows it is a migration that loses work."""
    p = _P(tmp_path)
    (p.team_dir / "deployer.md").write_text(LEGACY_CARD, encoding="utf-8")
    before = LEGACY_CARD.split("---\n", 2)[2]

    touched = T.TeamStore(p).migrate_to_minimal_schema()

    assert touched == ["deployer"]
    after = (
        (p.team_dir / "deployer.md").read_text(encoding="utf-8").split("---\n", 2)[2]
    )
    assert after == before


def test_migration_drops_every_legacy_key_and_keeps_the_real_ones(
    tmp_path: Path,
) -> None:
    p = _P(tmp_path)
    (p.team_dir / "deployer.md").write_text(LEGACY_CARD, encoding="utf-8")
    T.TeamStore(p).migrate_to_minimal_schema()

    fm, _ = T.split_member_file((p.team_dir / "deployer.md").read_text())
    # `exposure` is absent because the legacy card had none, and absent
    # means internal: the migration adds nothing the operator did not
    # write. Every other key is one of the six the schema keeps.
    assert set(fm) == {
        "id",
        "title",
        "client",
        "provider",
        "model",
        "effort",
        "context",
        "created",
        "updated",
    }
    assert fm["title"] == "Deployer"  # from `name`
    assert fm["model"] == "sonnet"
    for gone in T.LEGACY_FIELDS:
        assert gone not in fm


def test_migration_is_idempotent(tmp_path: Path) -> None:
    """It runs on every boot, for every project. A second pass that
    rewrites is a second pass that churns git and invalidates mtimes."""
    p = _P(tmp_path)
    (p.team_dir / "deployer.md").write_text(LEGACY_CARD, encoding="utf-8")
    store = T.TeamStore(p)
    assert store.migrate_to_minimal_schema() == ["deployer"]
    assert store.migrate_to_minimal_schema() == []


def test_an_unmigrated_card_already_reads_as_the_new_shape(tmp_path: Path) -> None:
    """Reads migrate in memory, so a project nobody has booted yet still
    serves the new shape — the on-disk rewrite is housekeeping, not a
    precondition."""
    p = _P(tmp_path)
    (p.team_dir / "deployer.md").write_text(LEGACY_CARD, encoding="utf-8")
    (member,) = T.TeamStore(p).team_list()
    assert member["title"] == "Deployer"
    assert "delegates_to" not in member
    assert "kind" not in member


def test_emoji_and_colour_are_derived_not_stored(tmp_path: Path) -> None:
    p = _P(tmp_path)
    (p.team_dir / "deployer.md").write_text(LEGACY_CARD, encoding="utf-8")
    T.TeamStore(p).migrate_to_minimal_schema()
    fm, _ = T.split_member_file((p.team_dir / "deployer.md").read_text())
    assert "emoji" not in fm and "color" not in fm
    # …but the API still serves them, so no consumer had to be changed.
    (member,) = T.TeamStore(p).team_list()
    assert member["emoji"] == "🚀"
    assert member["color"].startswith("#")
    # Stable: a member must not change colour between two reads.
    assert T.derived_look("deployer") == T.derived_look("deployer")


def test_an_unknown_member_still_gets_a_glyph(tmp_path: Path) -> None:
    emoji, color = T.derived_look("contracts-auditor")
    assert emoji == "🤖"
    assert color.startswith("#")


# ── GA-1 · the base team ───────────────────────────────────────────────


def test_the_base_team_is_six_members(tmp_path: Path) -> None:
    """Ten was the problem ("se llena la lista de agentes"). Six is the set
    the operator enumerated: architect, orchestrator, consultant, developer,
    deployer, tester."""
    p = _P(tmp_path)
    assert T.TeamStore(p).seed_defaults() == 6
    assert T.TeamStore(p).ids() == [
        "architect",
        "consultant",
        "deployer",
        "developer",
        "orchestrator",
        "tester",
    ]


def test_seeded_cards_are_already_in_the_minimal_schema(tmp_path: Path) -> None:
    """A fresh project must not need migrating on its first boot."""
    p = _P(tmp_path)
    T.TeamStore(p).seed_defaults()
    assert T.TeamStore(p).migrate_to_minimal_schema() == []


def test_the_system_ids_resolve_under_both_spellings(tmp_path: Path) -> None:
    """A project seeded before the rename has `architect-master.md` and may
    never be touched again. Both spellings have to resolve — including in
    the remote-control gate, where guessing wrong either locks the operator
    out or widens an auth check."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create({"id": "architect-master", "model": "opus"}, today="2026-09-26")
    assert T.resolve_system_member(store, T.ARCHITECT_IDS) == "architect-master"
    assert T.is_architect_id("architect-master")
    assert T.is_architect_id("architect")
    assert not T.is_architect_id("developer")


def test_resolve_returns_empty_when_the_operator_deleted_the_card(
    tmp_path: Path,
) -> None:
    """Deleting the Architect is allowed. Callers must handle "" rather
    than assume the member exists."""
    p = _P(tmp_path)
    assert T.resolve_system_member(T.TeamStore(p), T.ARCHITECT_IDS) == ""


def test_upgrading_a_pre_v36_roster_does_not_add_a_second_architect(
    tmp_path: Path,
) -> None:
    """Every project seeded before v36 has `architect-master.md` and no
    `architect.md`, and the offer marker only lists the ids that existed
    when it was written. Without the guard, the first boot after the
    upgrade hands each of them a SECOND Architect sitting next to the one
    they have been using."""
    import json

    p = _P(tmp_path)
    store = T.TeamStore(p)
    for mid in ("architect-master", "roadmap-orchestrator", "developer"):
        store.team_create({"id": mid, "model": "opus"}, today="2026-07-01")
    (p.runtime / "team-offered.json").write_text(
        json.dumps(["architect-master", "roadmap-orchestrator", "developer"])
    )

    added = store.ensure_canonical_members()

    assert "architect" not in added
    assert "orchestrator" not in added
    assert "architect-master" in store.ids()
    assert "architect" not in store.ids()
    # Canonical members it genuinely lacks are still offered.
    assert "tester" in added


# ── GA-2 · one role, and the tag that is not a role ────────────────────


def test_the_tag_vocabulary_is_not_the_prompt_registry() -> None:
    """The bug this exists to prevent: the known-types check used to be
    `t in AGENT_PROMPTS`, so collapsing the registry to one entry silently
    made `roadmap-architect` unknown — and the Orchestrator stopped getting
    its `[architect-wake]` continuation, with nothing failing loudly."""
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
    """Same Postel's-law reasoning as ⟦anchor⟧ (py-1.14.10): models
    normalise rare Unicode to ASCII, and a marker that only matches the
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


# ── GA-4 · the context slice ───────────────────────────────────────────


def test_context_survives_the_round_trip(tmp_path: Path) -> None:
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create(
        {"id": "shipper", "model": "opus", "context": ["deploy", "workflows"]},
        today="2026-09-26",
    )
    assert store.team_get("shipper")["frontmatter"]["context"] == [
        "deploy",
        "workflows",
    ]


def test_context_rejects_a_value_that_is_not_a_node_id() -> None:
    fm: Dict[str, Any] = {"id": "xx", "model": "opus", "context": ["not a slug!"]}
    try:
        T.validate_member(fm)
    except T.TeamValidationError:
        return
    raise AssertionError("expected a validation error")


def test_context_accepts_a_leaf_not_just_a_branch() -> None:
    T.validate_member({"id": "xx", "model": "opus", "context": ["project.idea"]})


def test_no_context_is_valid_and_means_the_project_default(tmp_path: Path) -> None:
    """Every member from before the field existed, and most members after
    it: the common case must not be an error."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create({"id": "plain", "model": "opus"}, today="2026-09-26")
    assert store.team_get("plain")["frontmatter"]["context"] == []


def test_legacy_payload_keys_are_accepted_and_dropped(tmp_path: Path) -> None:
    """An older cockpit still POSTs `name`, `emoji`, `kind`, `refs`. The
    create must succeed — and must not write them back."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create(
        {
            "id": "old",
            "name": "Old Shape",
            "emoji": "🐌",
            "kind": "profile",
            "required": False,
            "refs": [".meshkore/context/stack.md"],
            "model": "opus",
        },
        today="2026-09-26",
    )
    fm, _ = T.split_member_file((p.team_dir / "old.md").read_text())
    assert fm["title"] == "Old Shape"
    assert "name" not in fm and "emoji" not in fm and "refs" not in fm
