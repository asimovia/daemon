"""test_single_agent_migration_live.py — GA-6, against a real daemon.

The unit tests next door pin what `migrate_to_single_agent` does to files.
This one pins the half that cannot be tested from a TeamStore: the daemon
runs the migration the first time it RESOLVES a project, and in the same
breath repoints the conv sidecars that named the old member id.

Those two must not drift apart. A conv whose `member` no longer resolves
does not fail — `bound_member()` swallows everything by design so a
briefing never dies over a roster edit — it just quietly loses its model
dial, its effort and the slice of the knowledge tree its card declared.
That is the failure this file exists to catch.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

PRE_GA6_CARD = """---
id: {mid}
title: "{title}"
model: opus
effort: default
context: []
created: 2026-07-03
updated: 2026-07-03
---
# {title}

{title} profile.
"""


def _seed_pre_ga6(root: Path) -> None:
    """A project exactly as v36 left it: the Architect under its pre-rename
    id, the five seeded teammates, and one member the operator invented."""
    team = root / ".meshkore" / "team"
    team.mkdir(parents=True, exist_ok=True)
    for mid, title in (
        ("architect-master", "Architect"),
        ("roadmap-orchestrator", "Orchestrator"),
        ("developer", "Developer"),
        ("deployer", "Deployer"),
        ("tester", "Tester"),
        ("consultant", "Consultant"),
        ("contracts-auditor", "Contracts Auditor"),
    ):
        (team / f"{mid}.md").write_text(PRE_GA6_CARD.format(mid=mid, title=title))
    runtime = root / ".meshkore" / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "conv_meta.json").write_text(
        json.dumps(
            {
                "_onboarding_v1": {
                    "agent_type": "custom",
                    "member": "architect-master",
                },
                "general-01": {"agent_type": "custom", "member": "architect-master"},
                "deploy-07": {"agent_type": "custom", "member": "deployer"},
                "loose-99": {"agent_type": "custom"},
            }
        )
    )


@pytest.mark.cluster("populated")
def test_resolving_a_pre_ga6_project_collapses_it_to_one_agent(
    daemon, tmp_path: Path
) -> None:
    root = tmp_path / "project-legacy"
    root.mkdir(parents=True, exist_ok=True)
    _seed_pre_ga6(root)

    r = daemon.post(
        "/projects", headers=daemon.auth, json={"path": str(root), "name": "Legacy"}
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    headers = {**daemon.auth, "X-MeshKore-Project": pid}

    # Resolving the project is what runs the migration.
    r = daemon.get("/team", headers=headers)
    assert r.status_code == 200, r.text
    ids = sorted(m["id"] for m in r.json()["members"])

    # BT-1 (v38) — the retired seeds are gone, the base team is complete,
    # and the operator's own member is untouched.
    assert ids == [
        "a01",
        "consultant",
        "contracts-auditor",
        "deployer",
        "developer",
        "git-manager",
    ]
    assert (root / ".meshkore/team/.archive/tester.md").is_file()
    assert not (root / ".meshkore/team/architect-master.md").exists()

    meta = json.loads((root / ".meshkore/.runtime/conv_meta.json").read_text())
    # Every conv that named the Architect follows it to its new id …
    assert meta["_onboarding_v1"]["member"] == "a01"
    assert meta["general-01"]["member"] == "a01"
    # … and a conv bound to any other member keeps its binding.
    assert meta["deploy-07"]["member"] == "deployer"
    assert "member" not in meta["loose-99"]


@pytest.mark.cluster("populated")
def test_a_fresh_project_is_scaffolded_with_the_base_team(
    daemon, tmp_path: Path
) -> None:
    root = tmp_path / "project-fresh"
    root.mkdir(parents=True, exist_ok=True)
    r = daemon.post(
        "/projects", headers=daemon.auth, json={"path": str(root), "name": "Fresh"}
    )
    assert r.status_code == 201, r.text
    headers = {**daemon.auth, "X-MeshKore-Project": r.json()["id"]}

    r = daemon.get("/team", headers=headers)
    assert r.status_code == 200, r.text
    members = r.json()["members"]
    ids = [m["id"] for m in members]
    assert ids[0] == "a01" and members[0]["title"] == "Architect Agent"
    assert sorted(ids[1:]) == ["consultant", "deployer", "developer", "git-manager"]
    consultant = next(m for m in members if m["id"] == "consultant")
    assert consultant["exposure"] == "external"
