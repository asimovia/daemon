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

import json
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import daemon as d  # type: ignore[import-not-found]  # noqa: E402
from conftest import store_call  # noqa: E402


def _roster(root: Path, **members: dict) -> None:
    """Members through the project tool. GA-3 — the catalog line is the
    first SENTENCE of the prompt, so the body is what a test controls."""
    for mid, fm in members.items():
        fields = {"title": mid, "model": "opus", "body": f"{mid} profile.\n", **fm}
        store_call(
            root,
            "new",
            "members",
            f"id={mid}",
            *[
                f"{k}={json.dumps(v) if isinstance(v, list) else v}"
                for k, v in fields.items()
            ],
        )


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
    paths = d.Paths(root)
    paths.runtime.mkdir(parents=True, exist_ok=True)
    (paths.runtime / "conv_meta.json").write_text(
        json.dumps({"developer-1": {"member": "developer"}})
    )
    out = _section(root, "developer-1")
    assert "only member of this team" in out
    assert "### Catalog" not in out
