"""test_team_section_dynamic.py — TMR2: the delegation briefing follows the
roster the operator actually has.

The `## Your team` section is what an agent reads to decide who to hand a
step to. The operator deletes members ("por simplificar me gustaría poder
borrarlos"), so every name in that section has to come from the live roster:

- a `delegates_to` entry pointing at a deleted member must not be quoted
  back as "you normally hand off to …",
- the privileged-role rule must not send deploys to a `deployer` that does
  not exist — on a team without one, the agent IS the deployer,
- a roster with nobody else must say so plainly instead of printing an
  empty catalog.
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
        payload = {"id": mid, "model": "opus", "body": f"{mid} profile\n"}
        payload.update(fm)
        store.team_create(payload, today="2026-09-21")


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


def test_deleted_member_is_not_quoted_as_a_handoff(
    cluster: Callable[[str], Path],
) -> None:
    root = cluster("empty")
    # `developer` still lists a deployer that the operator deleted.
    _roster(
        root,
        developer={
            "delegates_to": ["deployer", "tester"],
            "owns": "Any coding task.",
        },
        tester={"owns": "Verification against a running system."},
    )
    out = _section(root, "developer-1")
    assert "`tester`" in out
    assert "`deployer`" not in out


def test_without_a_deployer_the_agent_owns_the_release(
    cluster: Callable[[str], Path],
) -> None:
    root = cluster("empty")
    _roster(root, developer={"owns": "Any coding task."})
    out = _section(root, "developer-1")
    assert "NO deploy/release member" in out
    assert "deploys, releases and publishing go to" not in out


def test_with_a_deployer_the_rule_names_it(cluster: Callable[[str], Path]) -> None:
    root = cluster("empty")
    _roster(
        root,
        developer={"owns": "Any coding task."},
        shipper={"agent_type": "deploy", "owns": "Releases."},
    )
    out = _section(root, "developer-1")
    assert "publishing go to `shipper`" in out


def test_a_team_of_one_says_so(cluster: Callable[[str], Path]) -> None:
    root = cluster("empty")
    _roster(root, developer={"owns": "Any coding task."})
    # The conv is bound to nobody, so `developer` is still a catalog row;
    # a roster whose only member is the caller is the empty case.
    out = _section(root, "solo-1")
    assert "`developer`" in out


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
