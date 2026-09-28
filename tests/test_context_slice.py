"""test_context_slice.py — BT-2: a member's `context:` is ALL it gets pinned.

Operator, 2026-09-28: *"a un deployer no le hace falta cargar el modelo de
datos, ni todo el Roadmap, ni todo el Stack. Solo necesita saber de deploy"*.
The slice replaces the project's default pinned set; the rest stays visible
as a map line (manifest projects) or a path (plain context folders), so the
agent knows it exists and reads it only when its task needs it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import team as T  # noqa: E402
from paths import Paths  # noqa: E402
from prompts import BriefingPipeline  # noqa: E402


def _project(tmp_path: Path, *, manifest: bool) -> Paths:
    paths = Paths(tmp_path)
    ctx = paths.context_dir
    ctx.mkdir(parents=True, exist_ok=True)
    (ctx / "overview.md").write_text("OVERVIEW-BODY")
    (ctx / "stack.md").write_text("STACK-BODY")
    (ctx / "constraints.md").write_text("CONSTRAINTS-BODY")
    if manifest:
        (ctx / "_index.yaml").write_text(
            "version: 1\n"
            "nodes:\n"
            "  - id: project\n"
            '    title: "Project"\n'
            "    load: pinned\n"
            "    src: context/overview.md\n"
            "  - id: tech\n"
            '    title: "Stack"\n'
            "    load: pinned\n"
            "    src: context/stack.md\n"
            "  - id: rules\n"
            '    title: "Rules"\n'
            "    load: on-demand\n"
            "    src: context/constraints.md\n"
        )
    paths.runtime.mkdir(parents=True, exist_ok=True)
    (paths.runtime / "conv_meta.json").write_text(
        json.dumps(
            {
                "dep": {"agent_type": "custom", "member": "deployer"},
                "arch": {"agent_type": "custom", "member": "a01"},
            }
        )
    )
    T.TeamStore(paths).seed_defaults()
    return paths


def _context(paths: Paths, conv: str) -> str:
    return BriefingPipeline(
        paths=paths, cluster=None, identity="me", conv=conv, user_text="go"
    )._section_project_context()


def test_with_a_manifest_the_deployer_gets_only_its_slice(tmp_path: Path) -> None:
    paths = _project(tmp_path, manifest=True)
    dep = _context(paths, "dep")
    assert "CONSTRAINTS-BODY" in dep  # `constraints` resolved by file stem
    assert "OVERVIEW-BODY" not in dep and "STACK-BODY" not in dep
    assert "GET /knowledge/tech" in dep  # …but it knows the stack exists

    arch = _context(paths, "arch")  # context: [] → the project default
    assert "OVERVIEW-BODY" in arch and "STACK-BODY" in arch
    assert "CONSTRAINTS-BODY" not in arch


def test_without_a_manifest_the_rest_is_a_list_of_paths(tmp_path: Path) -> None:
    paths = _project(tmp_path, manifest=False)
    dep = _context(paths, "dep")
    assert "CONSTRAINTS-BODY" in dep
    assert "STACK-BODY" not in dep
    assert "- .meshkore/context/stack.md" in dep

    arch = _context(paths, "arch")
    assert "STACK-BODY" in arch and "ALSO IN THIS PROJECT" not in arch
