"""`meshkore conform` (daemon/conform.py) — the reference evaluator (§29).

Two halves:

* The evaluator's own conformance suite (§29.2): every rule in
  ``standard.json#method.rules`` has ``conform_fixtures/<RULE>/{pass,fail,na,
  infra}.json``, each materialised into a tmp project (an edition-42 file
  tree imported with the project tool's ``migrate --apply``) and classified
  exactly.
* Semantics the fixtures can't express one rule at a time: strict levels,
  pinned edition, admission verdicts, unknown capabilities, exceptions, the
  public projection, and the data-only guarantee (no subprocess, no socket).
"""

from __future__ import annotations

import base64
import functools
import hashlib
import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

DAEMON = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DAEMON))

import conform  # noqa: E402
from crypto_ed25519 import ed25519_publickey, ed25519_sign  # noqa: E402

STANDARD_JSON = DAEMON.parent / "api" / "edge" / "src" / "standard" / "standard.json"
FIXTURES = Path(__file__).resolve().parent / "conform_fixtures"
CASES = ("pass", "fail", "na", "infra")

if not STANDARD_JSON.is_file():  # the daemon repo checked out alone
    pytest.skip(
        "standard.json (api/edge/src/standard) not present", allow_module_level=True
    )

TOOL = STANDARD_JSON.parent / "tools" / "meshkore.py"
METHOD = conform.load_method(STANDARD_JSON)
RULE_IDS = [r["id"] for r in METHOD["rules"]]


# ── fixture materialisation ──────────────────────────────────────────────


@functools.lru_cache(maxsize=None)
def _keypair(runner_id: str):
    seed = hashlib.sha256(b"meshkore-conform-fixture:" + runner_id.encode()).digest()
    return seed, ed25519_publickey(seed)


@functools.lru_cache(maxsize=None)
def _sign(payload: bytes, runner_id: str) -> str:
    seed, pub = _keypair(runner_id)
    return base64.b64encode(ed25519_sign(payload, seed, pub)).decode()


def _signed(record: Dict[str, Any], signer: Optional[str]) -> Dict[str, Any]:
    rec = dict(record)
    if signer:
        rec["signature"] = _sign(conform._cf_canonical(rec), signer)
    return rec


def _subst(text: str) -> str:
    out = text
    while "{{pubkey:" in out:
        start = out.index("{{pubkey:")
        end = out.index("}}", start)
        rid = out[start + 9 : end]
        out = out[:start] + _keypair(rid)[1].hex() + out[end + 2 :]
    return out


@functools.lru_cache(maxsize=None)
def _tool():
    spec = importlib.util.spec_from_file_location("meshkore_tool_fixtures", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SV = ".meshkore/STANDARD_VERSION"


def materialise(root: Path, fixture: Dict[str, Any]) -> Path:
    """Write the fixture as an edition-42 tree, import it with the project
    tool (`migrate --apply`), then restore a STANDARD_VERSION the fixture
    names itself (the import pins 43)."""
    tree: Dict[str, Any] = {}
    if fixture.get("base", True):
        tree.update(json.loads((FIXTURES / "_base.json").read_text())["tree"])
    tree.update(fixture.get("tree", {}))
    _write_tree(root, tree)
    _block_index(root / ".meshkore" / "context" / "_index.yaml")
    (root / ".meshkore").mkdir(parents=True, exist_ok=True)
    tool = _tool()
    # every top-level fixture path is project data (method.files_note), so
    # the importer maps all of them, not only the names it knows by default
    tool.KNOWN_TOP = tool.KNOWN_TOP | {
        rel.split("/")[1]
        for rel in tree
        if rel.startswith(".meshkore/") and rel.count("/") >= 1
    }
    code, res = tool.call(root, ["migrate", "--apply", "--allow-dirty"])
    assert code == 0, res
    own = fixture.get("tree", {})
    if SV in own:
        sv = root / SV
        if own[SV] is None:
            sv.unlink(missing_ok=True)
        else:
            sv.write_text(own[SV])
    return root


def _block_index(p: Path) -> None:
    """The tool's importer reads block-style YAML only: re-emit the fixture's
    flow-style context index (`- {id: …}`) as block mappings. An index that
    does not parse is left as written (the importer then maps no node)."""
    if not p.is_file():
        return
    try:
        nodes = conform._cf_parse_yaml(p.read_text()).get("nodes")
    except conform._CfInfra:
        return
    if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        return
    out = ["nodes:"]
    for n in nodes:
        for i, (k, v) in enumerate(n.items()):
            out.append(("  - " if i == 0 else "    ") + f"{k}: {json.dumps(str(v))}")
    p.write_text("\n".join(out) + "\n")


def _write_tree(root: Path, tree: Dict[str, Any]) -> None:
    for rel, val in tree.items():
        if val is None:
            continue
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(val, str):
            p.write_text(_subst(val))
        elif "base64" in val:
            p.write_bytes(base64.b64decode(val["base64"]))
        elif "evidence" in val:
            p.write_text(
                json.dumps(_signed(val["evidence"], val.get("sign_with")), indent=1)
            )
        else:
            raise AssertionError(f"unknown tree value shape for {rel}")


def _component(res: Dict[str, Any], cid: str = "core") -> Dict[str, Any]:
    return next(c for c in res["components"] if c["id"] == cid)


def _rule(res: Dict[str, Any], rid: str, cid: str = "core") -> Dict[str, Any]:
    for c in res["components"]:
        if c["id"] == cid:
            for r in c["results"]:
                if r["rule"] == rid:
                    return r
    for a in res["admission"]:
        if a["rule"] == rid and a["component"] == cid:
            return a
    raise AssertionError(f"{rid} not reported for {cid}")


# ── the conformance suite ────────────────────────────────────────────────


def test_every_rule_has_its_four_fixtures() -> None:
    """Registry and fixtures can't drift: one dir per rule, four cases each,
    and no orphan fixture dir for a rule the registry no longer has."""
    dirs = {p.name for p in FIXTURES.iterdir() if p.is_dir()}
    assert set(RULE_IDS) <= dirs, sorted(set(RULE_IDS) - dirs)
    assert dirs <= set(RULE_IDS), sorted(dirs - set(RULE_IDS))
    for rid in RULE_IDS:
        for case in CASES:
            f = FIXTURES / rid / f"{case}.json"
            assert f.is_file(), f
            fx = json.loads(f.read_text())
            assert {"description", "capabilities_note", "tree", "expect"} <= set(fx), f
            if fx["expect"] == "impossible":
                assert fx.get("reason"), f"{f}: impossible case without a reason"


@pytest.mark.parametrize("rid,case", [(r, c) for r in RULE_IDS for c in CASES])
def test_fixture_classified_exactly(tmp_path: Path, rid: str, case: str) -> None:
    fx = json.loads((FIXTURES / rid / f"{case}.json").read_text())
    if fx["expect"] == "impossible":
        pytest.skip(f"{rid}/{case}: {fx['reason']}")
    root = materialise(tmp_path, fx)
    res = conform.evaluate(root, METHOD)
    got = _rule(res, rid, fx.get("component", "core"))
    assert got["state"] == fx["expect"], f"{rid}/{case}: {got}"
    for mod in fx.get("expect_modifiers", []):
        assert mod in got["modifiers"], (
            f"{rid}/{case}: modifier {mod!r} missing in {got}"
        )


# ── semantics ────────────────────────────────────────────────────────────

BASE_TREE = json.loads((FIXTURES / "_base.json").read_text())["tree"]
DECL_HEAD = 'standard: 43\nrunners:\n  - id: runner-1\n    public_key: "{{pubkey:runner-1}}"\ncomponents:\n'


def _fx(tree: Dict[str, Any]) -> Dict[str, Any]:
    return {"tree": tree}


def _load(name: str, case: str) -> Dict[str, Any]:
    return json.loads((FIXTURES / name / f"{case}.json").read_text())["tree"]


def _l1_tree() -> Dict[str, Any]:
    """A tree whose `core` passes every L1 rule (merged from the pass fixtures)."""
    tree: Dict[str, Any] = {}
    for rid in ("R-CTX-1", "R-CAT-1", "R-CRI-1", "R-CLO-3"):
        tree.update(_load(rid, "pass"))
    tree.update(_load("R-VIEW-1", "pass"))
    tree.update(_load("R-CAT-5", "pass"))
    tree[".meshkore/context/_index.yaml"] += (
        '  - {id: project.criteria, parent: project, title: "Criteria", desc: "Rules in force", load: pinned, src: context/criteria.md}\n'
    )
    tree[".meshkore/conformance.yaml"] = (
        DECL_HEAD
        + "  - id: core\n    capabilities: []\n    target: L2\n"
        + "source_roots: [src/]\n"
    )
    return tree


def test_l1_met_and_l2_incomplete(tmp_path: Path) -> None:
    res = conform.evaluate(materialise(tmp_path, _fx(_l1_tree())), METHOD)
    core = _component(res)
    bad = [
        r
        for r in core["results"]
        if METHOD_LEVEL[r["rule"]] in ("L0", "L1")
        and r["state"] not in conform._CF_OK + ("deprecated",)
    ]
    assert not bad, bad
    assert core["met"] == "L1"
    assert (
        core["incomplete"] == "L2"
    )  # L2 rules lack evidence → not-assessed, none failed
    assert core["claimed"] == "L2"
    assert any("HR-18" in n for n in core["notes"])
    assert any("L4 ineligible" in n for n in core["notes"])


METHOD_LEVEL = {r["id"]: r.get("level") for r in METHOD["rules"]}


def test_strict_a_failed_rule_withholds_without_incomplete(tmp_path: Path) -> None:
    tree = _l1_tree()
    tree[".meshkore/context/orphan.md"] = "# lost\n"  # R-CTX-3 fails
    core = _component(conform.evaluate(materialise(tmp_path, _fx(tree)), METHOD))
    assert core["met"] == "L0"
    assert core["incomplete"] is None


def test_l4_ineligible_without_operates_service(tmp_path: Path) -> None:
    res = conform.evaluate(materialise(tmp_path, _fx({})), METHOD)
    core = _component(res)
    assert core["met"] == "L0"
    assert any("L4 ineligible" in n for n in core["notes"])
    # every L4 rule is not-applicable for a component without operates-service
    l4 = [r for r in core["results"] if METHOD_LEVEL[r["rule"]] == "L4"]
    assert l4 and all(r["state"] == "not-applicable" for r in l4)


def test_l4_never_met_by_inapplicability(tmp_path: Path, monkeypatch) -> None:
    """Even if every L0-L3 rule passed, no operates-service → met stops at L3."""
    ctx_results = {
        r["id"]: {"rule": r["id"], "state": "passed", "modifiers": [], "detail": ""}
        for r in METHOD["rules"]
        if r.get("kind") == "level"
    }
    ctx = conform._CfCtx(tmp_path, METHOD)
    notes: list = []
    met, inc = conform._cf_levels(
        ctx, {"id": "x", "capabilities": []}, ctx_results, notes
    )
    assert (met, inc) == ("L3", None)
    met, inc = conform._cf_levels(
        ctx, {"id": "x", "capabilities": ["operates-service"]}, ctx_results, []
    )
    assert met == "L4"


def test_unknown_capabilities_withhold(tmp_path: Path) -> None:
    tree = {".meshkore/conformance.yaml": DECL_HEAD + "  - id: core\n    target: L1\n"}
    core = _component(conform.evaluate(materialise(tmp_path, _fx(tree)), METHOD))
    assert core["unknown_capabilities"] is True
    tst4 = _rule({"components": [core], "admission": []}, "R-TST-4")
    assert tst4["state"] == "not-assessed"
    assert "unknown" in tst4["detail"]
    # rules with applies_if: true are still evaluated
    assert _rule({"components": [core], "admission": []}, "R-L0-1")["state"] == "passed"


def test_empty_capabilities_is_an_answer(tmp_path: Path) -> None:
    core = _component(conform.evaluate(materialise(tmp_path, _fx({})), METHOD))
    assert core["unknown_capabilities"] is False and core["capabilities"] == []
    assert (
        _rule({"components": [core], "admission": []}, "R-TST-4")["state"]
        == "not-applicable"
    )


def test_pinned_39_reports_layout_only(tmp_path: Path) -> None:
    root = materialise(tmp_path, _fx({".meshkore/STANDARD_VERSION": "39\n"}))
    res = conform.evaluate(root, METHOD)
    assert (
        res["edition"] == 39 and res["evaluated_as"] == 39 and res["preview"] is False
    )
    core = _component(res)
    assert [r["rule"] for r in core["results"]] == ["R-L0-1"]
    assert res["admission"] == []
    assert core["met"] == "L0"


def test_target_40_on_pinned_39_is_a_preview(tmp_path: Path) -> None:
    root = materialise(tmp_path, _fx({".meshkore/STANDARD_VERSION": "39\n"}))
    res = conform.evaluate(root, METHOD, target=40)
    assert res["preview"] is True and res["evaluated_as"] == 40 and res["edition"] == 39
    core = _component(res)
    assert len(core["results"]) == sum(
        1 for r in METHOD["rules"] if r["kind"] == "level"
    )
    assert all("preview" in r["modifiers"] for r in core["results"])


def test_target_equal_to_pin_is_not_a_preview(tmp_path: Path) -> None:
    res = conform.evaluate(materialise(tmp_path, _fx({})), METHOD, target=43)
    assert res["preview"] is False


@pytest.mark.parametrize("sv", [None, "26\n", "abc\n"])
def test_unsupported_editions(tmp_path: Path, sv: Optional[str]) -> None:
    res = conform.evaluate(
        materialise(tmp_path, _fx({".meshkore/STANDARD_VERSION": sv})), METHOD
    )
    assert res["unsupported"] is True
    assert any(e.startswith("unsupported") for e in res["errors"])
    core = _component(res)
    assert [r["rule"] for r in core["results"]] == ["R-L0-1"]
    assert core["results"][0]["state"] != "passed"
    assert core["met"] is None


def test_admission_would_deny_while_staged(tmp_path: Path) -> None:
    res = conform.evaluate(materialise(tmp_path, _fx({})), METHOD)
    adm = {a["rule"]: a for a in res["admission"]}
    assert (
        adm["ADM-1"]["state"] == "not-assessed"
        and adm["ADM-1"]["verdict"] == "would-deny"
    )
    assert adm["ADM-2"]["state"] == "not-applicable" and adm["ADM-2"]["verdict"] == "ok"


def test_admission_unknown_applicability_would_deny(tmp_path: Path) -> None:
    tree = {".meshkore/conformance.yaml": DECL_HEAD + "  - id: core\n"}
    res = conform.evaluate(materialise(tmp_path, _fx(tree)), METHOD)
    assert all(a["verdict"] == "would-deny" for a in res["admission"])


def test_admission_denies_once_required(tmp_path: Path) -> None:
    method = json.loads(json.dumps(METHOD))
    for r in method["rules"]:
        if r["id"] == "ADM-1":
            r["required_from"] = 40
    res = conform.evaluate(materialise(tmp_path, _fx(_load("ADM-1", "fail"))), method)
    adm = {a["rule"]: a for a in res["admission"]}
    assert adm["ADM-1"]["verdict"] == "deny"
    res = conform.evaluate(
        materialise(tmp_path / "ok", _fx(_load("ADM-1", "pass"))), method
    )
    assert {a["rule"]: a for a in res["admission"]}["ADM-1"]["verdict"] == "ok"


def _exc_tree(expires: str) -> Dict[str, Any]:
    return {
        ".meshkore/conformance.yaml": DECL_HEAD
        + "  - id: core\n    capabilities: []\n"
        + f'exceptions:\n  - rule: R-CTX-1\n    component: core\n    reason: "migrating"\n    approved_by: owner\n    expires: {expires}\n'
    }


def test_valid_exception_counts(tmp_path: Path, monkeypatch) -> None:
    import datetime

    monkeypatch.setattr(conform, "_cf_today", lambda: datetime.date(2026, 11, 20))
    core = _component(
        conform.evaluate(materialise(tmp_path, _fx(_exc_tree("2027-01-31"))), METHOD)
    )
    assert (
        _rule({"components": [core], "admission": []}, "R-CTX-1")["state"]
        == "exception"
    )


def test_expired_exception_ignored(tmp_path: Path, monkeypatch) -> None:
    import datetime

    monkeypatch.setattr(conform, "_cf_today", lambda: datetime.date(2026, 11, 20))
    core = _component(
        conform.evaluate(materialise(tmp_path, _fx(_exc_tree("2026-11-19"))), METHOD)
    )
    assert (
        _rule({"components": [core], "admission": []}, "R-CTX-1")["state"] == "failed"
    )


def test_prerequisite_not_passed_means_not_assessed(tmp_path: Path) -> None:
    core = _component(conform.evaluate(materialise(tmp_path, _fx({})), METHOD))
    r = _rule({"components": [core], "admission": []}, "R-CTX-3")
    assert r["state"] == "not-assessed" and "R-CTX-1" in r["detail"]


def test_cat2_without_source_roots_is_not_assessed(tmp_path: Path) -> None:
    tree = dict(_load("R-CAT-2", "pass"))
    tree[".meshkore/conformance.yaml"] = BASE_TREE[".meshkore/conformance.yaml"]
    core = _component(conform.evaluate(materialise(tmp_path, _fx(tree)), METHOD))
    r = _rule({"components": [core], "admission": []}, "R-CAT-2")
    assert r["state"] == "not-assessed" and "source_roots" in r["detail"]


def test_most_recent_trusted_record_wins(tmp_path: Path) -> None:
    fx = _load("ADM-1", "pass")
    rec = next(v for v in fx.values() if isinstance(v, dict) and "evidence" in v)
    newer = {
        "evidence": {
            **rec["evidence"],
            "result": "failed",
            "finished_at": "2026-11-02T00:00:00Z",
        },
        "sign_with": "runner-1",
    }
    tree = {**fx, ".meshkore/evidence/adm-1-newer.json": newer}
    res = conform.evaluate(materialise(tmp_path, _fx(tree)), METHOD)
    assert {a["rule"]: a for a in res["admission"]}["ADM-1"]["state"] == "failed"


def test_tampered_record_is_self_reported(tmp_path: Path) -> None:
    fx = dict(_load("R-SEC-1", "pass"))
    rel, val = next(
        (k, v) for k, v in fx.items() if isinstance(v, dict) and "evidence" in v
    )
    rec = _signed(val["evidence"], val.get("sign_with"))
    rec["inputs_digest"] = "sha256:tampered"
    fx[rel] = json.dumps(rec)
    root = materialise(tmp_path, _fx(fx))
    r = _rule(conform.evaluate(root, METHOD), "R-SEC-1")
    assert r["state"] == "not-assessed" and "self-reported" in r["modifiers"]


def test_public_projection_leaks_nothing(tmp_path: Path) -> None:
    tree = _exc_tree("2099-01-01")
    tree.update(_load("R-CAT-2", "pass"))
    tree[".meshkore/conformance.yaml"] = (
        _exc_tree("2099-01-01")[".meshkore/conformance.yaml"] + "source_roots: [src/]\n"
    )
    res = conform.evaluate(materialise(tmp_path, _fx(tree)), METHOD)
    pub = conform.public_projection(res)
    blob = json.dumps(pub)
    for leak in (
        "migrating",
        "owner",
        "src/",
        ".meshkore",
        "detail",
        "capabilities",
        "errors",
        str(tmp_path),
        "runner-1",
    ):
        assert leak not in blob, leak
    assert set(pub["components"][0]) == {
        "id",
        "claimed",
        "met",
        "incomplete",
        "results",
    }
    assert all(set(r) == {"rule", "state"} for r in pub["components"][0]["results"])
    assert all(
        set(a) == {"rule", "component", "state", "verdict"} for a in pub["admission"]
    )


def test_never_spawns_or_opens_sockets(tmp_path: Path, monkeypatch) -> None:
    tree = _l1_tree()
    tree[".meshkore/conformance.yaml"] += "exceptions: []\n"
    tree.update(_load("ADM-1", "pass"))
    tree.update(_load("R-REV-3", "pass"))
    root = materialise(tmp_path, _fx(tree))  # the importer runs git; conform must not

    def boom(*a, **k):
        raise AssertionError("conform must be data-only")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, boom)
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    import os

    monkeypatch.setattr(os, "system", boom)
    res = conform.evaluate(root, METHOD)
    assert _component(res)["met"] == "L1"


def test_cli_table_and_json(tmp_path: Path, capsys) -> None:
    root = materialise(tmp_path, _fx({}))
    assert conform._cf_main([str(root), "--standard", str(STANDARD_JSON)]) == 0
    out = capsys.readouterr().out
    assert "core" in out and "L0" in out
    assert (
        conform._cf_main([str(root), "--standard", str(STANDARD_JSON), "--public"]) == 0
    )
    pub = json.loads(capsys.readouterr().out)
    assert pub["components"][0]["id"] == "core"


def test_load_method_accepts_text_and_bare_method() -> None:
    text = STANDARD_JSON.read_text()
    assert conform.load_method(text)["rules"] == METHOD["rules"]
    assert conform.load_method({"rules": []}) == {"rules": []}
    with pytest.raises(ValueError):
        conform.load_method("{}")


def test_applies_if_expressions() -> None:
    a = conform._cf_applies
    assert a("true", None) is True
    assert a("has(x)", None) is None
    assert a("has(a) and has(b)", ["a"]) is False
    assert a("has(a) or has(b)", ["b"]) is True
    assert a("not has(a)", []) is True
    assert a("(has(a) or has(b)) and not has(c)", ["a", "c"]) is False
    with pytest.raises(ValueError):
        a("has(a) and", [])
