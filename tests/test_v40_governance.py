"""test_v40_governance.py — Standard v40 daemon side.

§29.4 author principals (recorded at delegation, bound on report), §36.4 /
§38 approvals (409 self-approval), §38 `can_be` + reviewer `findings`, the
opt-in planner/reviewer/tester cards, the §42 Architect body, and
`GET /conformance` over a stub evaluator. Unit level, on the mixins the
Daemon combines; one live test proves the routes are wired and private.
"""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import team as team_mod  # noqa: E402
from conformsvc import ConformanceMixin  # noqa: E402
from convmeta import ConvMetaMixin  # noqa: E402
from coordination import CoordinationMixin  # noqa: E402
from coordwake import WakeMixin  # noqa: E402
from principals import PrincipalsMixin, report_commits  # noqa: E402
from team import (  # noqa: E402
    A01_BODY,
    BASE_TEAM,
    OPTIONAL_SEED_FILES,
    TeamStore,
    TeamValidationError,
    body_is_shipped,
    serialise_member,
    split_member_file,
    validate_member,
)


# ── harness ────────────────────────────────────────────────────────────


class _Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.meshkore = root / ".meshkore"
        self.runtime = self.meshkore / ".runtime"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.team_dir = self.meshkore / "team"


class _Archive:
    def is_archived(self, conv: str) -> bool:
        return False


class _Team:
    def exists(self, member: str) -> bool:
        return member in ("developer", "reviewer", "git-manager")


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _D(
    PrincipalsMixin, ConformanceMixin, CoordinationMixin, WakeMixin, ConvMetaMixin
):
    def __init__(self, root: Path) -> None:
        from types import SimpleNamespace

        self.paths = _Paths(root)
        self.cluster = SimpleNamespace(data={}, id="test")
        self.hub = _Hub()
        self.chat_archive = _Archive()
        self.team_store = _Team()
        self.dispatched: List[Dict[str, Any]] = []

    def chat_dispatch(self, body: Dict[str, Any]):
        self.dispatched.append(body)
        self._conv_meta_set(body["conv"], "custom", None, member=body.get("member"))
        return 202, {"conv": body["conv"]}

    def _broadcast_conv_activity(self, conv: str, **_: Any) -> None:
        pass

    def _classify_subagent_final(self, preview: str, exit_code: Optional[int]) -> str:
        return "success"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _repo(root: Path, n: int = 3) -> List[str]:
    """A git repo with n commits; returns their full shas, oldest first."""
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    shas = []
    for i in range(n):
        (root / f"f{i}.txt").write_text(str(i))
        _git(root, "add", f"f{i}.txt")
        _git(root, "commit", "-q", "-m", f"c{i}")
        shas.append(_git(root, "rev-parse", "HEAD"))
    return shas


def _delegate_and_report(d: _D, member: str, commits: List[str]) -> Dict[str, Any]:
    d._conv_meta_set("root", "custom", None, member="a01")
    code, r = d.chat_delegate({"parent_conv": "root", "member": member, "brief": "x"})
    assert code == 202, r
    d._maybe_wake_parent_architect(
        child_conv=r["conv"],
        child_agent_id=None,
        child_final_text="done",
        child_exit=0,
        child_report={"outcome": "success", "commits": commits},
    )
    return r


# ── E2: author principal ───────────────────────────────────────────────


def test_principal_recorded_at_delegation(tmp_path: Path) -> None:
    d = _D(tmp_path)
    d._conv_meta_set("root", "custom", None, member="a01")
    code, r = d.chat_delegate(
        {"parent_conv": "root", "member": "developer", "brief": "x"}
    )
    assert code == 202
    expected = f"developer@{r['conv']}"
    assert r["author_principal"] == expected
    meta = d._conv_meta_load()[r["conv"]]
    assert meta["author_principal"] == expected
    (req,) = d._delegation_requests(r["conv"])
    assert req["author_principal"] == expected


def test_report_commits_are_bound_append_only(tmp_path: Path) -> None:
    shas = _repo(tmp_path, 2)
    d = _D(tmp_path)
    r = _delegate_and_report(d, "developer", [s[:10] for s in shas])
    ledger = tmp_path / ".meshkore/.runtime/principals.jsonl"
    rows = [json.loads(x) for x in ledger.read_text().splitlines()]
    assert [x["sha"] for x in rows] == shas  # short shas expanded via git
    assert {x["principal"] for x in rows} == {f"developer@{r['conv']}"}
    # A second report naming the same commits writes nothing new.
    d._principal_bind_report(r["conv"], {"commits": shas})
    assert len(ledger.read_text().splitlines()) == 2


def test_report_commits_parser() -> None:
    assert report_commits(
        {"commit": "ABCDEF1", "commits": ["abcdef1", "1234567", "nope"]}
    ) == [
        "abcdef1",
        "1234567",
    ]
    assert report_commits({"commit": None}) == []
    assert report_commits(None) == []


# ── E3: approvals ──────────────────────────────────────────────────────


def test_self_approval_is_refused_409(tmp_path: Path) -> None:
    shas = _repo(tmp_path, 2)
    d = _D(tmp_path)
    r = _delegate_and_report(d, "developer", [shas[1]])
    author = f"developer@{r['conv']}"
    code, body = d.approval_create(
        {
            "change_digest": f"{shas[0]}..{shas[1]}",
            "scope": ["f1.txt"],
            "approver_principal": author,
        }
    )
    assert code == 409
    assert body["error"] == "self-approval"
    assert body["authored_commits"] == [shas[1]]
    assert not (tmp_path / ".meshkore/approvals").exists()


def test_independent_approval_is_written_201(tmp_path: Path) -> None:
    shas = _repo(tmp_path, 3)
    d = _D(tmp_path)
    r = _delegate_and_report(d, "developer", shas[1:])
    code, body = d.approval_create(
        {
            "change_digest": f"{shas[0]}..{shas[2]}",
            "scope": ["f1.txt", "f2.txt"],
            "approver_principal": "reviewer@mb-reviewer-1",
        }
    )
    assert code == 201, body
    assert body["unbound_commits"] == []
    rec = json.loads((tmp_path / body["path"]).read_text())
    assert set(rec) == {
        "change_digest",
        "scope",
        "author_principals",
        "approver_principal",
        "at",
    }
    assert sorted(rec["change_digest"]) == sorted(shas[1:])
    assert rec["author_principals"] == [f"developer@{r['conv']}"]
    assert rec["approver_principal"] == "reviewer@mb-reviewer-1"
    code, listing = d.approval_list()
    assert code == 200 and listing["approvals"][0]["id"] == body["id"]


def test_unbound_commits_are_reported(tmp_path: Path) -> None:
    shas = _repo(tmp_path, 2)
    d = _D(tmp_path)
    code, body = d.approval_create(
        {"change_digest": shas, "scope": ["f0.txt"], "approver_principal": "owner"}
    )
    assert code == 201
    assert body["unbound_commits"] == shas
    assert body["approval"]["author_principals"] == []


@pytest.mark.parametrize(
    "payload,err",
    [
        ({"change_digest": ["abc1234"], "scope": ["x"]}, "approver_principal required"),
        (
            {"change_digest": "zz", "scope": ["x"], "approver_principal": "o"},
            "bad-change-digest",
        ),
        (
            {"change_digest": ["abc1234"], "scope": [], "approver_principal": "o"},
            "bad-scope",
        ),
        (
            {
                "change_digest": ["abc1234"],
                "scope": ["../x"],
                "approver_principal": "o",
            },
            "bad-scope",
        ),
        (
            {"change_digest": "a...b", "scope": ["x"], "approver_principal": "o"},
            "bad-change-digest",
        ),
    ],
)
def test_approval_input_validation(tmp_path: Path, payload, err) -> None:
    code, body = _D(tmp_path).approval_create(payload)
    assert code == 400 and body["error"] == err


# ── E4b: reviewer findings pass through ────────────────────────────────


def test_findings_reach_the_parent_wake_and_event(tmp_path: Path) -> None:
    d = _D(tmp_path)
    d._conv_meta_set("root", "custom", None, member="a01")
    code, r = d.chat_delegate(
        {"parent_conv": "root", "member": "reviewer", "brief": "review"}
    )
    d.dispatched.clear()
    d._maybe_wake_parent_architect(
        child_conv=r["conv"],
        child_agent_id=None,
        child_final_text="reviewed",
        child_exit=0,
        child_report={"outcome": "success", "findings": {"BLOCKER": 1, "major": 2}},
    )
    (wake,) = [b for b in d.dispatched if b["conv"] == "root"]
    assert "1 BLOCKER · 2 MAJOR · 0 MINOR" in wake["text"]
    (ev,) = [e for e in d.hub.events if e.get("type") == "delegate.report"]
    assert ev["findings"] == {"blocker": 1, "major": 2, "minor": 0}


def test_no_findings_no_line(tmp_path: Path) -> None:
    assert WakeMixin._report_findings({"outcome": "success"}) is None
    assert WakeMixin._format_findings_line({"outcome": "success"}) == ""


# ── E4a/c/d: team ──────────────────────────────────────────────────────


def _fm(**kw: Any) -> Dict[str, Any]:
    return {"id": "rev", "title": "R", "client": "claude-code", "model": "opus", **kw}


def test_can_be_validation() -> None:
    validate_member(_fm(can_be=["reviewer", "tester"]))
    validate_member(_fm())  # optional
    with pytest.raises(TeamValidationError):
        validate_member(_fm(can_be=["merger"]))
    with pytest.raises(TeamValidationError):
        validate_member(_fm(can_be="reviewer"))


def test_can_be_round_trips_through_the_card() -> None:
    text = serialise_member(_fm(can_be=["reviewer"]), "# R\n")
    fm, _ = split_member_file(text)
    assert fm["can_be"] == ["reviewer"]


def test_optional_seeds_are_not_auto_added(tmp_path: Path) -> None:
    store = TeamStore(_Paths(tmp_path))
    assert store.seed_defaults() == len(BASE_TEAM)
    store.ensure_canonical_members()
    store.migrate_to_single_agent()
    assert sorted(store.ids()) == sorted(BASE_TEAM)
    for mid in ("planner", "reviewer", "tester"):
        fm, _ = split_member_file(OPTIONAL_SEED_FILES[mid])
        validate_member(fm)
        assert fm["can_be"]


def test_optional_seed_on_request_and_survives_migration(tmp_path: Path) -> None:
    store = TeamStore(_Paths(tmp_path))
    store.seed_defaults()
    out = store.team_seed_optional(["reviewer", "tester", "bogus"])
    assert out["written"] == ["reviewer", "tester"]
    assert {s["id"] for s in out["skipped"]} == {"bogus"}
    assert store.team_seed_optional(["reviewer"])["written"] == []  # never overwrites
    # `tester` is a retired v29 seed id; the opt-in v40 card must survive.
    assert store.migrate_to_single_agent()["archived"] == []
    assert store.exists("tester")


def test_a01_body_upgrades_only_when_shipped(tmp_path: Path) -> None:
    v38 = team_mod._SHIPPED_ARCHITECT_BODIES
    assert "f7393c8127132ad19a98a844b75a68b7" in v38
    assert "self-approval" in A01_BODY and "conform --target" in A01_BODY
    assert "conformance.yaml" in A01_BODY and "reviewer" in A01_BODY

    store = TeamStore(_Paths(tmp_path))
    store.seed_defaults()
    f = store._path("a01")
    fm, _ = split_member_file(f.read_text())
    old = "# Architect Agent\n\nshipped v38 stand-in\n"
    # Pretend the on-disk body is a shipped one: patch the digest set.
    import hashlib

    digest = hashlib.md5(old.strip().encode()).hexdigest()
    team_mod._SHIPPED_ARCHITECT_BODIES = frozenset(v38 | {digest})
    try:
        f.write_text(serialise_member(fm, old))
        assert body_is_shipped(old)
        store.ensure_canonical_members()
        assert split_member_file(f.read_text())[1].strip() == A01_BODY.strip()
        # An edited card is the operator's and is left alone.
        f.write_text(serialise_member(fm, "# Mine\n\nmy own rules\n"))
        store.ensure_canonical_members()
        assert "my own rules" in f.read_text()
    finally:
        team_mod._SHIPPED_ARCHITECT_BODIES = v38


# ── E1: /conformance over a stub evaluator ─────────────────────────────


_RESULT = {
    "edition": 40,
    "evaluated_as": 40,
    "preview": False,
    "components": [
        {
            "id": "daemon",
            "claimed": "L3",
            "met": "L1",
            "incomplete": ["R-REV-3"],
            "capabilities": [],
            "unknown_capabilities": [],
            "results": [{"rule": "R-REV-3", "state": "fail"}],
        }
    ],
    "admission": [{"rule": "R-X", "verdict": "would-deny"}],
    "errors": [],
}


@pytest.fixture
def stub_conform(monkeypatch):
    calls: List[Any] = []
    mod = types.ModuleType("conform")

    def evaluate(root, method, target=None):
        calls.append((root, method, target))
        return dict(_RESULT)

    mod.evaluate = evaluate
    mod.public_projection = lambda r: r
    monkeypatch.setitem(sys.modules, "conform", mod)
    return calls


def _cache_standard(d: _D) -> None:
    (d.paths.runtime / "standard.json").write_text(
        json.dumps({"version": "40.0.0", "method": {"edition": 40, "rules": []}})
    )


def test_conformance_claimed_vs_met(tmp_path: Path, stub_conform) -> None:
    d = _D(tmp_path)
    _cache_standard(d)
    code, body = d.conformance({"target": "40"})
    assert code == 200, body
    assert body["components"] == [
        {"id": "daemon", "claimed": "L3", "met": "L1", "incomplete": ["R-REV-3"]}
    ]
    assert body["admission"] == _RESULT["admission"]
    assert (
        body["edition"] == 40
        and body["evaluated_as"] == 40
        and body["preview"] is False
    )
    assert body["standard_source"] == "cache"
    root, method, target = stub_conform[0]
    assert (
        Path(root) == tmp_path
        and method == {"edition": 40, "rules": []}
        and target == 40
    )


def test_conformance_full_has_per_rule_results(tmp_path: Path, stub_conform) -> None:
    d = _D(tmp_path)
    _cache_standard(d)
    code, body = d.conformance({"full": "1"})
    assert code == 200
    assert body["components"][0]["results"] == [{"rule": "R-REV-3", "state": "fail"}]
    assert stub_conform[0][2] is None


def test_conformance_bad_target(tmp_path: Path, stub_conform) -> None:
    assert _D(tmp_path).conformance({"target": "forty"})[0] == 400


def test_conformance_without_evaluator_is_503(tmp_path: Path, monkeypatch) -> None:
    import conformsvc

    monkeypatch.setattr(conformsvc, "_conform_module", lambda: None)
    code, body = _D(tmp_path).conformance({})
    assert code == 503 and body["error"] == "conform-unavailable"


def test_conformance_env_override(tmp_path: Path, stub_conform, monkeypatch) -> None:
    src = tmp_path / "std.json"
    src.write_text(json.dumps({"method": {"edition": 40, "from": "env"}}))
    monkeypatch.setenv("MESHKORE_STANDARD_JSON", str(src))
    code, body = _D(tmp_path).conformance({})
    assert code == 200 and body["standard_source"] == "env"
    assert stub_conform[0][1] == {"edition": 40, "from": "env"}


# ── live: wired, private, advertised ───────────────────────────────────


def test_live_routes_are_private_and_advertised(daemon) -> None:
    assert daemon.get("/conformance").status_code == 401
    assert daemon.get("/approvals").status_code == 401
    assert daemon.post("/approvals", json={}).status_code == 401
    feats = daemon.get("/health").json()["features"]
    assert "conformance" in feats and "approvals" in feats
    r = daemon.post(
        "/approvals",
        json={
            "change_digest": ["abc1234"],
            "scope": ["x"],
            "approver_principal": "owner",
        },
        headers=daemon.auth,
    )
    assert r.status_code == 201, r.text
    assert r.json()["unbound_commits"] == ["abc1234"]
    listed = daemon.get("/approvals", headers=daemon.auth).json()["approvals"]
    assert [a["id"] for a in listed] == [r.json()["id"]]
    opt = daemon.post("/team/optional", json={}, headers=daemon.auth)
    assert opt.status_code == 200 and opt.json()["available"] == [
        "planner",
        "reviewer",
        "tester",
    ]
