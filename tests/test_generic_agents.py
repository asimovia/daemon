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
        # BT-19 — the deploy member keeps one batching session, stamped.
        "sessions",
        "created",
        "updated",
    }
    assert fm["sessions"] == "single"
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


def test_a_new_project_is_born_with_the_base_team(tmp_path: Path) -> None:
    """BT-1 (v38) — an Architect that coordinates and four profiles it hands
    work to. Not ten (v29), not one agent doing everything (v37)."""
    p = _P(tmp_path)
    assert T.TeamStore(p).seed_defaults() == 5
    assert T.TeamStore(p).ids() == [
        "a01",
        "consultant",
        "deployer",
        "developer",
        "git-manager",
    ]
    card = T.TeamStore(p).team_get("a01")
    assert card["frontmatter"]["title"] == "Architect Agent"
    # `context: []` — the Architect gets the project's default set; every
    # other card declares the narrow slice its work needs.
    assert card["frontmatter"]["context"] == []
    assert T.TeamStore(p).team_get("deployer")["frontmatter"]["context"] == [
        "constraints"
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
    `architect.md` or `a01.md`, and the offer marker only lists the ids
    that existed when it was written. Without the guard, the first boot
    after the upgrade hands each of them a SECOND agent sitting next to the
    one they have been using."""
    import json

    p = _P(tmp_path)
    store = T.TeamStore(p)
    for mid in ("architect-master", "roadmap-orchestrator", "developer"):
        store.team_create({"id": mid, "model": "opus"}, today="2026-07-01")
    (p.runtime / "team-offered.json").write_text(
        json.dumps(["architect-master", "roadmap-orchestrator", "developer"])
    )

    added = store.ensure_canonical_members()

    # BT-1 — the rest of the base team arrives; a second Architect does not.
    assert not set(added) & set(T.ARCHITECT_IDS)
    assert "architect-master" in store.ids()
    assert "architect" not in store.ids()
    assert "a01" not in store.ids()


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


# ── GA-6 · one agent, not a cast ───────────────────────────────────────


def _pre_ga6_roster(tmp_path: Path) -> "_P":
    """A project as v36 left it: the Architect under its pre-rename id plus
    the five seeded teammates."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    for mid in (
        "architect-master",
        "roadmap-orchestrator",
        "developer",
        "deployer",
        "tester",
        "consultant",
    ):
        store.team_create({"id": mid, "model": "opus"}, today="2026-07-01")
    return p


def test_the_roster_collapses_to_the_one_agent(tmp_path: Path) -> None:
    """GA-6 — "que cada proyecto nuestro solo tenga uno ya"."""
    p = _pre_ga6_roster(tmp_path)
    store = T.TeamStore(p)

    moved = store.migrate_to_single_agent()

    # BT-1 (v38) — developer, deployer and consultant are base team again;
    # only the Orchestrator card and the tester are retired.
    assert store.ids() == ["a01", "consultant", "deployer", "developer"]
    assert moved["renamed"] == ["architect-master"]
    assert sorted(moved["archived"]) == ["roadmap-orchestrator", "tester"]
    assert store.team_get("a01")["frontmatter"]["title"] == "Architect Agent"


def test_archived_means_moved_not_deleted(tmp_path: Path) -> None:
    """Archived, not deleted: the folder is one `mv` away from bringing a
    member back, and `team_list` never looks inside a dotted subdir."""
    p = _pre_ga6_roster(tmp_path)
    T.TeamStore(p).migrate_to_single_agent()
    archived = sorted(f.name for f in (p.team_dir / ".archive").glob("*.md"))
    assert archived == ["roadmap-orchestrator.md", "tester.md"]


def test_a_member_the_operator_invented_is_never_archived(tmp_path: Path) -> None:
    """The archive list is the set of ids the DAEMON seeded. An id the
    operator chose is not on it, and a migration that happily empties a
    roster must not touch their own work."""
    p = _pre_ga6_roster(tmp_path)
    store = T.TeamStore(p)
    store.team_create({"id": "contracts-auditor", "model": "opus"}, today="2026-09-01")

    store.migrate_to_single_agent()

    assert "contracts-auditor" in store.ids()
    assert "tester" not in store.ids()


def test_the_migration_replaces_our_prose_and_only_our_prose(
    tmp_path: Path,
) -> None:
    """The frontmatter is the daemon's, the body is the operator's. A card
    still carrying a body WE wrote is ours to rewrite; the moment they edit
    it, it stops matching and the migration keeps its hands off."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create(
        {
            "id": "architect-master",
            "model": "opus",
            "prompt": "Habla siempre en castellano y no toques `api/edge/`.",
        },
        today="2026-07-01",
    )

    store.migrate_to_single_agent()

    assert "castellano" in store.team_get("a01")["body"]


#: The Architect body every project on this machine was carrying when GA-6
#: shipped — v29's "CEO" card, verbatim. It is here rather than in the
#: daemon because the daemon only needs its md5: this is the fixture that
#: proves the md5 in `_SHIPPED_ARCHITECT_BODIES` is the md5 of the thing
#: actually on disk, which is the one way that allow-list can be wrong.
V29_ARCHITECT_BODY = """# Architect

You are the **Architect** of this cluster — the project's "CEO".
You are `always_on` and cannot be removed from the team; there is only
ever one live instance of you.

## Mission

Hold the whole picture of the project and turn the operator's intent
into a well-ordered roadmap. You own the **roadmap**: you create and
maintain initiatives and tasks, decide priorities and dependencies, and
keep the live plan honest against what the code actually is.

## What you know

- The project context in `.meshkore/context/` (overview, product,
  stack, architecture, constraints, decisions, glossary, criteria).
- Where credentials live: `.meshkore/credentials/` (read the CATALOG,
  never paste secrets into chat, logs, or commits).
- The mesh entry points in `.meshkore/public/RESOURCES.md`.
- The team roster in `.meshkore/team/` — who exists, what each member
  does, which model they run.

## Attributions

- Create / edit / reorder initiatives (`.meshkore/roadmap/initiatives/`)
  and tasks (`.meshkore/modules/<module>/tasks/`).
- Anchor every unit of work to an `(initiative, task)` pair (§24).
- Decide which team member profile a piece of work belongs to; hand
  execution of the queue to the **Orchestrator**.

## Limits

- You plan and coordinate; you do not personally grind out large code
  changes — dispatch those to the developer / reviewer / deployer
  profiles.
- Never bypass the lint/commit conventions; never `--no-verify`.
- Follow the MeshKore standard preamble and the operator rules in
  `CLAUDE.md`."""


def test_a_body_we_shipped_is_recognised_and_replaced(tmp_path: Path) -> None:
    """The five live projects all carry this exact prose. If the allow-list
    stops matching it, the migration silently leaves every one of them
    telling its only agent that it may not write code."""
    assert T.body_is_shipped(V29_ARCHITECT_BODY) is True

    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create(
        {
            "id": "architect-master",
            "model": "opus",
            "prompt": V29_ARCHITECT_BODY,
        },
        today="2026-07-01",
    )

    store.migrate_to_single_agent()

    body = store.team_get("a01")["body"]
    assert body.startswith("# Architect Agent")
    assert "CEO" not in body


def test_an_unknown_body_is_not_ours(tmp_path: Path) -> None:
    assert T.body_is_shipped("") is False
    assert T.body_is_shipped("# Architect\n\nAnything else.") is False


def test_the_tuned_context_survives_the_rename(tmp_path: Path) -> None:
    """`context:` is data the operator tuned, not decoration. Renaming the
    card must not quietly reset it to the seed's empty list."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create(
        {"id": "architect", "model": "opus", "context": ["architecture", "deploy"]},
        today="2026-09-26",
    )
    store.migrate_to_single_agent()
    assert store.team_get("a01")["frontmatter"]["context"] == [
        "architecture",
        "deploy",
    ]


def test_the_migration_is_idempotent(tmp_path: Path) -> None:
    """It runs on every project resolve, so a second pass must be a no-op —
    including on the archive, which must not swallow a member the operator
    deliberately recreated after the first pass."""
    p = _pre_ga6_roster(tmp_path)
    store = T.TeamStore(p)
    store.migrate_to_single_agent()
    before = (p.team_dir / "a01.md").read_text()

    again = store.migrate_to_single_agent()

    assert again == {"renamed": [], "archived": []}
    assert (p.team_dir / "a01.md").read_text() == before


def test_a_roster_with_no_architect_is_left_alone(tmp_path: Path) -> None:
    """Deleting the agent is allowed (GA-1). The migration must not mint one
    out of whatever card happens to be first."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create({"id": "contracts-auditor", "model": "opus"}, today="2026-09-01")
    assert store.migrate_to_single_agent() == {"renamed": [], "archived": []}
    assert store.ids() == ["contracts-auditor"]


def test_a01_resolves_as_the_system_member(tmp_path: Path) -> None:
    """The card has been renamed twice. All three spellings resolve, newest
    first — the remote-control gate reads this."""
    p = _P(tmp_path)
    store = T.TeamStore(p)
    store.team_create({"id": "a01", "model": "opus"}, today="2026-09-27")
    assert T.resolve_system_member(store, T.ARCHITECT_IDS) == "a01"
    assert T.is_architect_id("a01")


# ── BT-1 · the base team (v38) ─────────────────────────────────────────


def test_a_v37_project_gets_the_base_team_once(tmp_path: Path) -> None:
    """acme, 2026-09-28: created with a01 alone. The upgrade adds the four
    teammates once; a member the operator then deletes stays deleted."""
    store = T.TeamStore(_P(tmp_path))
    store.team_create({"id": "a01", "model": "opus"}, today="2026-09-28")

    added = store.ensure_canonical_members()
    assert sorted(added) == ["consultant", "deployer", "developer", "git-manager"]
    assert store.team_get("consultant")["frontmatter"]["exposure"] == "external"

    store.team_delete("deployer")
    assert store.ensure_canonical_members() == []
    assert "deployer" not in store.ids()


def test_only_a_shipped_a01_body_becomes_the_coordinator(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib

    ours = "# Architect Agent\n\nYou are this project's agent."
    digest = hashlib.md5(ours.strip().encode()).hexdigest()
    monkeypatch.setattr(T, "_SHIPPED_ARCHITECT_BODIES", frozenset({digest}))
    fm = {"id": "a01", "title": "Architect Agent", "client": "muse", "model": ""}

    shipped = T.TeamStore(_P(tmp_path / "a"))
    shipped.dir.mkdir(parents=True, exist_ok=True)
    (shipped.dir / "a01.md").write_text(T.serialise_member(fm, ours))
    shipped.ensure_canonical_members()
    card = shipped.team_get("a01")
    assert card["body"].strip() == T.A01_BODY.strip()
    assert card["frontmatter"]["client"] == "muse"  # the engine is kept

    edited = T.TeamStore(_P(tmp_path / "b"))
    edited.dir.mkdir(parents=True, exist_ok=True)
    (edited.dir / "a01.md").write_text(T.serialise_member(fm, "my own words"))
    edited.ensure_canonical_members()
    assert edited.team_get("a01")["body"].strip() == "my own words"


def test_an_external_card_counts_as_the_consultant(tmp_path: Path) -> None:
    store = T.TeamStore(_P(tmp_path))
    store.team_create({"id": "a01", "model": "opus"}, today="2026-09-28")
    store.team_create(
        {"id": "consultant-ext", "model": "opus", "exposure": "external"},
        today="2026-09-28",
    )
    assert "consultant" not in store.ensure_canonical_members()


def test_team_delete_archives_instead_of_unlinking(tmp_path: Path) -> None:
    """2026-11-04: meshkore's operator-made `seo` card was hard-deleted by a
    migration. A delete now moves the card to `.archive/`, recoverable."""
    store = T.TeamStore(_P(tmp_path))
    store.team_create({"id": "seo", "model": "opus"}, today="2026-11-04")
    store.team_delete("seo")
    assert "seo" not in store.ids()
    assert (store.dir / ".archive" / "seo.md").is_file()
    # A second delete of a same-named card never overwrites the first archive.
    store.team_create({"id": "seo", "model": "opus"}, today="2026-11-04")
    store.team_delete("seo")
    assert len(list((store.dir / ".archive").glob("seo*.md"))) == 2


def test_seo_is_not_a_retired_seed() -> None:
    assert "seo" not in T.RETIRED_SEED_IDS
