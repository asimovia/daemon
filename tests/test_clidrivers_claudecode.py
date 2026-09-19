"""test_clidrivers_claudecode.py — ClaudeCodeDriver catalog (flagship-models).

Pure-logic test, no daemon boot — same style as test_clidrivers_codex.py.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import providers  # noqa: E402
from clidrivers.claudecode import (  # noqa: E402
    META_INCOMPATIBLE_TOOLS,
    ClaudeCodeDriver,
    with_meta_tool_compat,
)


def test_anthropic_catalogs_agree():
    """The drift check the comment in claudecode.py points at.

    Three places list Anthropic models: this driver, `providers.py`'s
    provider registry, and the cockpit's `models.ts`. The first two are both
    served by GET /clients — the driver list when no provider is chosen, the
    registry list once one is — so a picker could offer either. They drifted
    for a whole release: the registry stopped at Opus 4.8 and the driver at
    the three aliases, which is how a Fable id became unreachable from the
    daemon side even though the cockpit had one. Same ids, same order.
    """
    driver_ids = [m["id"] for m in ClaudeCodeDriver().models_catalog()]
    registry_ids = [m["id"] for m in providers.provider_models("anthropic")]
    assert sorted(driver_ids) == sorted(registry_ids), (
        f"driver {sorted(driver_ids)} != registry {sorted(registry_ids)}"
    )
    # The flagship stays reachable as a PINNED id (DM-CLI-12: the `fable`
    # alias now exists too), so its presence is the property worth pinning,
    # not just set equality.
    assert "claude-fable-5-1" in driver_ids
    assert "fable" in driver_ids
    assert "claude-opus-5" in driver_ids


# ── with_meta_tool_compat (DM-CLI-16) ──────────────────────────────────
#
# Meta's Model API rejects the `Artifact` tool schema
# (400 Invalid JSON schema ... is not a "regex" — its `pattern` uses
# `\p{...}` escapes the validator doesn't support), failing EVERY
# claude-code turn with tools. Verified live 2026-09-19: `Artifact`
# alone 400s, everything else is accepted, and disallowing it yields
# working chat + real Bash tool-use turns.


def _base_args():
    return ClaudeCodeDriver().build_args(
        "/usr/bin/claude",
        prompt="hi",
        model=None,
        effort=None,
        session_id="sid",
        use_session=False,
    )


def test_meta_compat_lists_artifact():
    assert "Artifact" in META_INCOMPATIBLE_TOOLS


def test_meta_compat_appends_artifact_to_disallowed():
    patched = with_meta_tool_compat(_base_args())
    i = patched.index("--disallowed-tools")
    denied = patched[i + 1].split(",")
    assert "Artifact" in denied
    # pre-existing entries survive
    assert "AskUserQuestion" in denied and "ExitPlanMode" in denied


def test_meta_compat_is_idempotent():
    once = with_meta_tool_compat(_base_args())
    twice = with_meta_tool_compat(once)
    i = twice.index("--disallowed-tools")
    denied = twice[i + 1].split(",")
    assert denied.count("Artifact") == 1


def test_meta_compat_does_not_mutate_input():
    base = _base_args()
    before = list(base)
    with_meta_tool_compat(base)
    assert base == before


def test_meta_compat_adds_flag_when_absent():
    patched = with_meta_tool_compat(["/usr/bin/claude", "-p"])
    i = patched.index("--disallowed-tools")
    assert "Artifact" in patched[i + 1].split(",")
