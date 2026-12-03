"""test_instructions_bootstrap.py — HD-11 (§17 self-heal).

A project adopted without a scaffold has no `.meshkore/public/
AGENT_INSTRUCTIONS.md`, so §17 never engaged for it: its `CLAUDE.md` is
whatever a human typed, wired to nothing, and no preamble refresh can reach
it. Four of the seven projects on the operator's machine were in that state
on 2026-09-14 — which is why "does this affect CLAUDE.md?" had a worse answer
than expected.

The heal adopts the existing CLAUDE.md as the OPERATOR_CONTENT block. The
thing that must never regress is the one asserted hardest here: the
operator's own prose survives, byte for byte, into the rendered file.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from render import AgentInstructionsRenderer  # noqa: E402

PREAMBLE = "# MeshKore — agent instructions\n\nCanonical text v33.\n"
OPERATOR_RULES = "# acme\n\n## How we work here\n\nNever deploy on a Friday.\n"


class _Hub:
    def broadcast(self, ev: dict) -> None:  # pragma: no cover - not asserted
        pass


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.meshkore = root / ".meshkore"
        self.public = self.meshkore / "public"
        self.public.mkdir(parents=True, exist_ok=True)


def _renderer(root: Path) -> AgentInstructionsRenderer:
    r = AgentInstructionsRenderer(_Paths(root), _Hub())
    r._fetch_canonical = lambda: PREAMBLE  # type: ignore[method-assign]
    # Not about the required-section check (test_render.py covers it); no network.
    r._required_markers = lambda: []  # type: ignore[method-assign]
    return r


def test_a_handwritten_claude_md_becomes_the_operator_block(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text(OPERATOR_RULES)
    r = _renderer(tmp_path)

    assert r.refresh_from_remote() is True

    src = (tmp_path / ".meshkore" / "public" / "AGENT_INSTRUCTIONS.md").read_text()
    assert "MESHKORE_PREAMBLE_BEGIN" in src and "OPERATOR_CONTENT_BEGIN" in src
    assert "Canonical text v33." in src
    assert "Never deploy on a Friday." in src

    r.render_targets(broadcast=False)
    rendered = (tmp_path / "CLAUDE.md").read_text()
    assert "Never deploy on a Friday." in rendered, "the operator's rules were lost"
    assert "Canonical text v33." in rendered
    assert (tmp_path / "AGENTS.md").exists()


def test_bootstrap_is_idempotent_and_does_not_nest_the_render_header(
    tmp_path: Path,
) -> None:
    (tmp_path / "CLAUDE.md").write_text(OPERATOR_RULES)
    r = _renderer(tmp_path)
    r.refresh_from_remote()
    r.render_targets(broadcast=False)

    # A second daemon boot re-reads the RENDERED CLAUDE.md; nothing may be
    # duplicated and no header may end up inside the operator block.
    r2 = _renderer(tmp_path)
    (tmp_path / ".meshkore" / "public" / "AGENT_INSTRUCTIONS.md").unlink()
    r2.refresh_from_remote()
    src = (tmp_path / ".meshkore" / "public" / "AGENT_INSTRUCTIONS.md").read_text()

    assert src.count("Never deploy on a Friday.") == 1
    assert src.count("Canonical text v33.") == 1
    assert "Auto-rendered from" not in src


def test_no_claude_md_yields_a_placeholder_block_not_an_empty_file(
    tmp_path: Path,
) -> None:
    r = _renderer(tmp_path)
    assert r.refresh_from_remote() is True
    src = (tmp_path / ".meshkore" / "public" / "AGENT_INSTRUCTIONS.md").read_text()
    assert "OPERATOR_CONTENT_BEGIN" in src and "OPERATOR_CONTENT_END" in src
    assert "This block is yours" in src


def test_an_existing_source_is_refreshed_in_place_not_bootstrapped(
    tmp_path: Path,
) -> None:
    """The normal path must keep winning: an existing file has its preamble
    replaced and its operator block preserved byte-for-byte."""
    src = tmp_path / ".meshkore" / "public" / "AGENT_INSTRUCTIONS.md"
    _Paths(tmp_path)
    src.write_text(
        "<!-- MESHKORE_PREAMBLE_BEGIN — managed -->\n\nOLD PREAMBLE\n\n"
        "<!-- MESHKORE_PREAMBLE_END -->\n\n"
        "<!-- OPERATOR_CONTENT_BEGIN — yours -->\n\n" + OPERATOR_RULES + "\n"
        "<!-- OPERATOR_CONTENT_END -->\n"
    )
    r = _renderer(tmp_path)

    assert r.refresh_from_remote() is True

    out = src.read_text()
    assert "OLD PREAMBLE" not in out
    assert "Canonical text v33." in out
    assert OPERATOR_RULES in out
