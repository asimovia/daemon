"""test_team_delegation_fields.py — HD-9 / HD-10 (hierarchical-delegation).

A member card is what tells an agent WHO to hand work to. Before this the
only machine-readable thing on a card was its engine; the briefing catalog
was built by truncating the init prompt's first paragraph to 140 chars,
which reads as a role description, not as "delegate to me when…".

`owns` / `delegates_to` / `never` fix that, and the backfill brings existing
rosters up to it WITHOUT touching the operator's prose — which is the part
that must not regress: these files are git-tracked and hand-edited.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from team import (  # noqa: E402
    DELEGATION_CONTRACT,
    SEED_FILES,
    TeamStore,
    TeamValidationError,
    serialise_member,
    split_member_file,
    validate_member,
)


class _Paths:
    def __init__(self, root: Path) -> None:
        self.team_dir = root / "team"
        self.runtime = root / ".runtime"
        self.runtime.mkdir(parents=True, exist_ok=True)


def _store(tmp_path: Path) -> TeamStore:
    return TeamStore(_Paths(tmp_path))


# ── schema ─────────────────────────────────────────────────────────────


def test_every_seed_carries_the_delegation_contract() -> None:
    for mid, text in SEED_FILES.items():
        fm, _ = split_member_file(text)
        validate_member(fm)
        assert fm.get("owns"), (
            f"{mid} has no `owns` — it would be invisible in the catalog"
        )
        assert mid in DELEGATION_CONTRACT, mid
        assert fm["owns"] == DELEGATION_CONTRACT[mid]["owns"]
        assert fm.get("delegates_to") == DELEGATION_CONTRACT[mid]["delegates_to"]


def test_the_canonical_team_includes_a_tester() -> None:
    """A delegation rail with no verifier can only hand work between people
    who write code — HD-5's role is part of the default team now."""
    assert "tester" in SEED_FILES
    fm, body = split_member_file(SEED_FILES["tester"])
    assert fm["agent_type"] == "testing"
    assert "W10" in body and "no-recipe" in body


def test_delegates_to_only_names_real_looking_member_ids() -> None:
    fm, _ = split_member_file(SEED_FILES["developer"])
    fm["delegates_to"] = ["not a slug"]
    with pytest.raises(TeamValidationError):
        validate_member(fm)


def test_owns_and_never_must_stay_one_short_line() -> None:
    """They are injected into EVERY other member's briefing — a paragraph
    here is paid for on every spawn, forever."""
    fm, _ = split_member_file(SEED_FILES["developer"])
    for key in ("owns", "never"):
        bad = dict(fm)
        bad[key] = "x" * 241
        with pytest.raises(TeamValidationError):
            validate_member(bad)
        bad[key] = "two\nlines"
        with pytest.raises(TeamValidationError):
            validate_member(bad)


def test_the_fields_survive_a_serialise_round_trip(tmp_path: Path) -> None:
    fm, body = split_member_file(SEED_FILES["api-developer"])
    again, body2 = split_member_file(serialise_member(fm, body))
    assert again["delegates_to"] == fm["delegates_to"]
    assert again["owns"] == fm["owns"] and again["never"] == fm["never"]
    assert body2 == body


def test_a_member_file_without_the_fields_is_still_valid() -> None:
    """Back-compat: rosters in the wild predate HD-9 and must not break."""
    fm, _ = split_member_file(SEED_FILES["developer"])
    for key in ("owns", "delegates_to", "never"):
        fm.pop(key, None)
    validate_member(fm)


# ── backfill ───────────────────────────────────────────────────────────


def _legacy_roster(store: TeamStore) -> None:
    """The team as it looked before HD-9, with operator-edited prose."""
    store.dir.mkdir(parents=True, exist_ok=True)
    for mid in ("developer", "deployer", "ui-reviewer"):
        fm, body = split_member_file(SEED_FILES[mid])
        for key in ("owns", "delegates_to", "never"):
            fm.pop(key, None)
        body = body + "\n\n## Operator note\n\nHand-written. Do not touch.\n"
        (store.dir / f"{mid}.md").write_text(serialise_member(fm, body))


def test_backfill_adds_the_fields_and_never_touches_the_body(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _legacy_roster(store)
    before = {
        f.name: split_member_file(f.read_text())[1] for f in store.dir.glob("*.md")
    }

    touched = store.upgrade_delegation_fields()

    assert sorted(touched) == ["deployer", "developer", "ui-reviewer"]
    for f in store.dir.glob("*.md"):
        fm, body = split_member_file(f.read_text())
        assert fm["owns"] == DELEGATION_CONTRACT[f.stem]["owns"]
        assert body == before[f.name], f"{f.name}: the operator's prose was rewritten"
        assert "Hand-written. Do not touch." in body


def test_backfill_is_idempotent_and_respects_an_operator_override(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    _legacy_roster(store)
    store.upgrade_delegation_fields()
    assert store.upgrade_delegation_fields() == []

    p = store.dir / "developer.md"
    fm, body = split_member_file(p.read_text())
    fm["owns"] = "Only the payments module, nothing else."
    p.write_text(serialise_member(fm, body))
    assert store.upgrade_delegation_fields() == []
    assert split_member_file(p.read_text())[0]["owns"].startswith("Only the payments")


def test_backfill_skips_a_member_the_contract_does_not_know(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _legacy_roster(store)
    fm, body = split_member_file(SEED_FILES["developer"])
    fm["id"] = "payments-dev"
    for key in ("owns", "delegates_to", "never"):
        fm.pop(key, None)
    (store.dir / "payments-dev.md").write_text(serialise_member(fm, body))

    store.upgrade_delegation_fields()

    fm_after, _ = split_member_file((store.dir / "payments-dev.md").read_text())
    assert "owns" not in fm_after  # guessed values would be worse than none


# ── offering new canonical members ─────────────────────────────────────


def test_a_new_canonical_member_is_offered_once_and_a_deletion_sticks(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    _legacy_roster(store)

    assert "tester" in store.ensure_canonical_members()
    assert store.exists("tester")
    assert store.ensure_canonical_members() == []

    (store.dir / "tester.md").unlink()
    assert store.ensure_canonical_members() == [], "a deleted member must stay deleted"
    marker = json.loads((store.paths.runtime / "team-offered.json").read_text())
    assert "tester" in marker


def test_an_empty_roster_is_seed_defaults_job_not_the_offer_path(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.dir.mkdir(parents=True, exist_ok=True)
    assert store.ensure_canonical_members() == []
    assert store.seed_defaults() == len(SEED_FILES)
