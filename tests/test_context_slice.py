"""test_context_slice.py — BT-2: a member's `context` slice reaches its turns.

The base layer comes from the project tool (`base --for <member>`): the map,
what is happening now, every pinned doc, plus the docs named in the bound
member's `context` and its role prompt. A conv bound to another member does
not get that slice; a conv bound to a member the store does not have still
gets the project's base, with a note.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import STANDARD_TOOL, store_call  # noqa: E402
from paths import Paths  # noqa: E402
from prompts import BriefingPipeline  # noqa: E402
from storesvc import store_init  # noqa: E402

pytestmark = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)


def _project(tmp_path: Path) -> Paths:
    tool = tmp_path / ".meshkore" / "tool" / "meshkore.py"
    tool.parent.mkdir(parents=True)
    shutil.copy(STANDARD_TOOL, tool)
    store_init(tmp_path, "slice")
    for doc, node, load, body in (
        ("context/overview", "project", "pinned", "OVERVIEW-BODY"),
        ("context/stack", "tech", "pinned", "STACK-BODY"),
        ("context/constraints", "rules", "on-demand", "CONSTRAINTS-BODY"),
    ):
        store_call(
            tmp_path,
            "new",
            "docs",
            f"id={doc}",
            "kind=context",
            f"node={node}",
            f"load={load}",
            f"title={node}",
            f"body={body}",
        )
    store_call(
        tmp_path,
        "new",
        "members",
        "id=deployer",
        "title=Deployer",
        'context=["rules"]',
        "body=DEPLOYER-ROLE",
    )
    store_call(
        tmp_path, "new", "members", "id=a01", "title=Architect", "body=ARCHITECT-ROLE"
    )
    paths = Paths(tmp_path)
    paths.runtime.mkdir(parents=True, exist_ok=True)
    (paths.runtime / "conv_meta.json").write_text(
        json.dumps(
            {
                "dep": {"agent_type": "custom", "member": "deployer"},
                "arch": {"agent_type": "custom", "member": "a01"},
                "ghost": {"agent_type": "custom", "member": "nobody"},
            }
        )
    )
    return paths


def _context(paths: Paths, conv: str) -> str:
    return BriefingPipeline(
        paths=paths, cluster=None, identity="me", conv=conv, user_text="go"
    )._section_project_context()


def test_the_bound_member_gets_its_slice_and_role(tmp_path: Path) -> None:
    paths = _project(tmp_path)
    dep = _context(paths, "dep")
    assert "CONSTRAINTS-BODY" in dep and "DEPLOYER-ROLE" in dep
    assert "OVERVIEW-BODY" in dep  # pinned docs are everyone's
    assert "`tech`" in dep  # the map names every node

    arch = _context(paths, "arch")  # negative control: no slice, own role
    assert "CONSTRAINTS-BODY" not in arch
    assert "ARCHITECT-ROLE" in arch and "DEPLOYER-ROLE" not in arch


def test_an_unknown_member_still_gets_the_base(tmp_path: Path) -> None:
    ghost = _context(_project(tmp_path), "ghost")
    assert "OVERVIEW-BODY" in ghost
    assert "member `nobody` has no card" in ghost
