"""test_team_section_dynamic.py — the team catalog follows the live roster.

TMR2 asked for this because the operator deletes members ("por simplificar
me gustaría poder borrarlos") and the briefing kept quoting the ones that
were gone. GA-3 made it structural: the catalog is DERIVED from the roster
on every spawn — the title, and the first sentence of the member's own
prompt — so there is no authored `owns` / `delegates_to` graph left to go
stale. Deleting a member removes it from everyone's catalog by
construction, which is the property these tests pin.

Also pinned here: the two verbs (`become` / `delegate`) are both offered,
and a one-member team is told it is one rather than shown an empty list to
route around.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import daemon as d  # type: ignore[import-not-found]  # noqa: E402
from team import TeamStore  # noqa: E402


def _roster(root: Path, **members: dict) -> None:
    class _P:
        team_dir = root / ".meshkore/team"

    store = TeamStore(_P())
    for mid, fm in members.items():
        # GA-3 — the catalog line is the first SENTENCE of the prompt, so
        # the body is what a test controls, not an `owns` field.
        payload = {"id": mid, "model": "opus", "body": f"{mid} profile.\n"}
        payload.update(fm)
        store.team_create(payload, today="2026-09-26")


def _section(root: Path, conv: str) -> str:
    paths = d.Paths(root)
    bp = d.BriefingPipeline(
        paths=paths,
        cluster=d.Cluster(paths),
        identity="id-x",
        conv=conv,
        user_text="hi",
        agent_type="custom",
    )
    return bp._section_team()


def test_only_live_members_are_in_the_catalog(
    cluster: Callable[[str], Path],
) -> None:
    """The regression TMR2 was opened for, now impossible by construction:
    there is no authored list of teammates to fall out of date."""
    root = cluster("empty")
    _roster(
        root,
        developer={"body": "Implements things.\n"},
        tester={"body": "Verification against a running system.\n"},
    )
    out = _section(root, "developer-1")
    assert "`tester`" in out
    assert "`deployer`" not in out


def test_the_catalog_line_comes_from_the_members_own_prompt(
    cluster: Callable[[str], Path],
) -> None:
    """GA-1 removed `owns`. A card that opens with one sentence saying what
    it is for already carries that line — deriving it means the catalog
    cannot describe a member differently from the member itself."""
    root = cluster("empty")
    _roster(
        root,
        deployer={"body": "You own releases and deploys. Nobody else runs them.\n"},
    )
    out = _section(root, "developer-1")
    assert "You own releases and deploys." in out
    # The FIRST sentence only — the rest of the card is not every other
    # agent's business and this text is quoted into every spawn.
    assert "Nobody else runs them" not in out


def test_context_slice_is_advertised_so_routing_can_use_it(
    cluster: Callable[[str], Path],
) -> None:
    """GA-4 — "who knows about deploys" is the question an agent is
    actually asking when it reads this list."""
    root = cluster("empty")
    _roster(root, deployer={"context": ["deploy", "workflows"]})
    out = _section(root, "developer-1")
    assert "knows deploy, workflows" in out


def test_both_verbs_are_offered(cluster: Callable[[str], Path]) -> None:
    """GA-3 — `become` is the half that did not exist. Without it the only
    way to act on the catalog was to spawn another session, which is why
    the old section spent most of its length arguing against doing that."""
    root = cluster("empty")
    _roster(root, deployer={"body": "You own releases.\n"})
    out = _section(root, "developer-1")
    assert "⟦become⟧" in out
    assert "/chat/delegate" in out
    # And doing it yourself stays a legitimate answer.
    assert "Most work is just work." in out


def test_a_team_of_one_says_so(cluster: Callable[[str], Path]) -> None:
    """An agent told to look for teammates it does not have is how it ends
    up inventing one."""
    root = cluster("empty")
    _roster(root, developer={"body": "Implements things.\n"})
    import json

    paths = d.Paths(root)
    paths.runtime.mkdir(parents=True, exist_ok=True)
    (paths.runtime / "conv_meta.json").write_text(
        json.dumps({"developer-1": {"member": "developer"}})
    )
    out = _section(root, "developer-1")
    assert "only member of this team" in out
    assert "### Catalog" not in out


# ── TMR3 · an edited profile reaches a session that is already open ────


def _pipeline(root: Path, **kw):
    paths = d.Paths(root)
    return d.BriefingPipeline(
        paths=paths,
        cluster=d.Cluster(paths),
        identity="id-x",
        conv="developer-1",
        user_text="hi",
        agent_type="custom",
        **kw,
    )


def test_profile_is_injected_once_on_the_first_turn(
    cluster: Callable[[str], Path],
) -> None:
    bp = _pipeline(cluster("empty"), member_body="Standing instructions.")
    bp.is_first_turn = True
    out = bp._section_member()
    assert "Team member profile (your standing instructions)" in out
    assert "Standing instructions." in out


def test_an_unchanged_profile_is_not_repeated(cluster: Callable[[str], Path]) -> None:
    bp = _pipeline(cluster("empty"), member_body="Standing instructions.")
    bp.is_first_turn = False
    assert bp._section_member() == ""


def test_an_edited_profile_is_re_injected_and_labelled(
    cluster: Callable[[str], Path],
) -> None:
    """The operator rewrote the member card mid-conversation: the agent has
    to be told the new text REPLACES what it was given on turn 1."""
    bp = _pipeline(
        cluster("empty"),
        member_body="New standing instructions.",
        member_profile_changed=True,
    )
    bp.is_first_turn = False
    out = bp._section_member()
    assert "UPDATED (replaces your standing instructions)" in out
    assert "this text wins" in out
    assert "New standing instructions." in out


# ── GA-6 · the Architect boundary needs an Orchestrator to point at ────


def _system_role(root: Path, member: str) -> str:
    paths = d.Paths(root)
    bp = d.BriefingPipeline(
        paths=paths,
        cluster=d.Cluster(paths),
        identity="id-x",
        conv=f"{member}-1",
        user_text="hi",
        agent_type="custom",
    )
    bp.bound_member = lambda: member  # type: ignore[method-assign]
    return bp._section_system_role()


def test_the_no_code_boundary_is_silent_on_a_one_agent_roster(
    cluster: Callable[[str], Path],
) -> None:
    """GA-6 — "you do not write product code, hand it to the Orchestrator"
    used to be unconditional. On a project whose roster is one agent there
    is nobody to hand it to, so that section leaves the agent unable to do
    anything at all — and it reads it directly under a card saying the plan
    and the build are both its job."""
    root = cluster("empty")
    _roster(root, a01={"body": "The project's agent.\n"})
    assert _system_role(root, "a01") == ""


def test_the_boundary_re_arms_when_an_orchestrator_exists(
    cluster: Callable[[str], Path],
) -> None:
    """Bring one back and the split is announced again. The rule is "does
    the split exist on this roster", not "which release is this"."""
    root = cluster("empty")
    _roster(
        root,
        a01={"body": "The project's agent.\n"},
        orchestrator={"body": "Runs the queue.\n"},
    )
    out = _system_role(root, "a01")
    assert "You do not write product code" in out
    assert "Orchestrator" in out


def test_the_boundary_still_knows_the_pre_rename_ids(
    cluster: Callable[[str], Path],
) -> None:
    """A project that never migrated keeps both halves under their old
    ids, and must keep behaving exactly as it did."""
    root = cluster("empty")
    _roster(
        root,
        **{
            "architect-master": {"body": "The Architect.\n"},
            "roadmap-orchestrator": {"body": "Runs the queue.\n"},
        },
    )
    assert "You do not write product code" in _system_role(root, "architect-master")
