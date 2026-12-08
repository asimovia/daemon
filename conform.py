#!/usr/bin/env python3
"""conform.py — `meshkore conform`, the reference evaluator of Standard v40.

Standard §29 (conformance), §29.4 (evidence + trusted runner), §31 (context
index), §32 (catalog), §35, §36, §37.1 and §41.2 (pinned edition). The rule
registry is ``standard.json#method`` — this module never hard-codes the list
of rules, only HOW each data rule is checked.

DATA-ONLY, by construction (§29.4): it reads the project's data (project.db
rows, through the project tool loaded in-process — standard.json
``method.files_note``: a path under `.meshkore/` is the id of a records row)
and repository files beside the code. It never executes project code, never
runs the `checks:` commands of conformance.yaml, never opens a socket, never
spawns a process.
``tests/test_conform.py`` enforces that by making subprocess/socket raise.

Public API (the daemon's HTTP route depends on exactly this):

    evaluate(root, method, target=None) -> dict
    load_method(path_or_text) -> dict          # the `method` object
    public_projection(result) -> dict          # §29.5 public/conformance.json

CLI:  python3 conform.py <root> [--standard <standard.json>] [--target N]
                         [--json] [--public]

Bundle note: the daemon bundle is ONE flat namespace (see bundle.py), so every
private top-level name here carries the ``_cf`` prefix and the CLI entry point
is ``_cf_main`` — never ``main``.
"""

from __future__ import annotations

import base64
import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from crypto_ed25519 import ed25519_verify
from storesvc import (
    StoreError,
    ToolRefused,
    is_project,
    store_get,
    store_json,
    store_rows,
)
from yamlparse import _coerce, _split_top_level_commas, parse_simple_yaml

CONFORM_EVALUATOR_VERSION = "conform-1"

_CF_LEVELS = ["L0", "L1", "L2", "L3", "L4"]
_CF_OK = ("passed", "exception", "not-applicable")
_CF_MIN_EDITION = 27
_CF_NO_CHECK = "no data check in evaluator " + CONFORM_EVALUATOR_VERSION


class _CfInfra(Exception):
    """The rule could not be evaluated soundly (unparseable input, zero cases
    where at least one is expected). Always lands as not-assessed + `infra`,
    never as passed."""


def _cf_today() -> datetime.date:
    """Indirection so tests can pin the clock for exception expiry."""
    return datetime.date.today()


# ── reading files ────────────────────────────────────────────────────────


def _cf_read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise _CfInfra(f"{path.name}: not valid UTF-8")
    except OSError as e:
        raise _CfInfra(f"{path.name}: unreadable ({e.__class__.__name__})")


_CF_FLOW_ITEM = re.compile(r"^(\s*-\s+)(\{.*\})\s*$")
_CF_FLOW_TOKEN = re.compile(r"__cfflow(\d+)__")


def _cf_parse_yaml(text: str) -> Dict[str, Any]:
    """parse_simple_yaml plus flow mappings (`- {id: a, src: b}` items and
    `key: {a: 1}` values), which the context index and catalog cards use."""
    flows: List[str] = []
    lines = []
    for line in text.splitlines():
        m = _CF_FLOW_ITEM.match(line)
        if m:
            flows.append(m.group(2))
            line = f"{m.group(1)}__cfflow{len(flows) - 1}__"
        lines.append(line)
    try:
        data = parse_simple_yaml("\n".join(lines))
    except Exception as e:  # the subset parser fails loudly on odd shapes
        raise _CfInfra(f"YAML not parseable ({e.__class__.__name__})")
    return _cf_unflow(data, flows)


def _cf_unflow(v: Any, flows: List[str]) -> Any:
    if isinstance(v, dict):
        return {k: _cf_unflow(x, flows) for k, x in v.items()}
    if isinstance(v, list):
        return [_cf_unflow(x, flows) for x in v]
    if isinstance(v, str):
        m = _CF_FLOW_TOKEN.fullmatch(v.strip())
        if m:
            return _cf_flow(flows[int(m.group(1))])
        s = v.strip()
        if s.startswith("{") and s.endswith("}"):
            return _cf_flow(s)
    return v


def _cf_flow(s: str) -> Any:
    s = s.strip()
    if s.startswith("{") and s.endswith("}"):
        out: Dict[str, Any] = {}
        inner = s[1:-1].strip()
        for part in _split_top_level_commas(inner) if inner else []:
            k, sep, val = part.partition(":")
            if not sep:
                raise _CfInfra(f"flow mapping entry without ':' ({part.strip()!r})")
            out[str(_coerce(k.strip()))] = _cf_flow(val)
        return out
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_cf_flow(p) for p in _split_top_level_commas(inner)] if inner else []
    return _coerce(s)


def _cf_yaml_file(path: Path) -> Dict[str, Any]:
    return _cf_parse_yaml(_cf_read(path))


def _cf_json_text(text: str, name: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        raise _CfInfra(f"{name}: not valid JSON")


class _CfStore:
    """The project's `.meshkore/` data as the project tool serves it (§5.5):
    a path under `.meshkore/` is the id of a records row; context documents,
    decisions and initiatives are rows of their tables. Loaded in-process
    (storesvc), so reading it never spawns a process."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.present = is_project(root)
        self._ids: Optional[List[str]] = None

    def _call(self, fn: Callable[..., Any], *a: Any, **kw: Any) -> Any:
        try:
            return fn(self.root, *a, **kw)
        except (StoreError, ToolRefused) as e:
            raise _CfInfra(f"project store unreadable ({e})")

    def ids(self) -> List[str]:
        if self._ids is None:
            self._ids = (
                sorted(str(r["id"]) for r in self._call(store_rows, "records"))
                if self.present
                else []
            )
        return self._ids

    def has(self, rel: str) -> bool:
        return rel in self.ids()

    def text(self, rel: str) -> Optional[str]:
        """The body of records row `rel`, or None when there is none."""
        if not self.has(rel):
            return None
        return str(self._call(store_get, rel).get("body") or "")

    def yaml(self, rel: str) -> Optional[Dict[str, Any]]:
        text = self.text(rel)
        if text is None:
            return None
        try:
            return _cf_parse_yaml(text)
        except _CfInfra as e:
            raise _CfInfra(f"{rel}: {e}")

    def under(self, prefix: str, suffix: str) -> List[str]:
        return [i for i in self.ids() if i.startswith(prefix) and i.endswith(suffix)]

    def rows(self, table: str, **filters: str) -> List[Dict[str, Any]]:
        if not self.present:
            return []
        argv = ["query", table] + [f"{k}={v}" for k, v in filters.items()]
        return list(self._call(store_json, argv).get("results") or [])

    def row(self, ref: str) -> Dict[str, Any]:
        """One full row (columns, `extra`, body)."""
        return self._call(store_get, ref) or {}


def _cf_fields(row: Dict[str, Any]) -> Dict[str, Any]:
    """A row's fields as one mapping: its columns over its `extra`."""
    out = dict(row.get("extra") or {})
    out.update(
        {k: v for k, v in row.items() if k not in ("extra", "body", "table", "chars")}
    )
    return _cf_unflow(out, [])


def _cf_list(v: Any, what: str) -> List[Any]:
    """None → []; a list → itself; anything else is a malformed input."""
    if v is None:
        return []
    if not isinstance(v, list):
        raise _CfInfra(f"{what} is not a list")
    return v


def _cf_str_list(v: Any) -> List[str]:
    if v is None or v == "":
        return []
    if isinstance(v, list):
        return [str(x) for x in v if x not in (None, "")]
    return [str(v)]


def _cf_sections(body: str) -> Dict[str, str]:
    """Markdown heading text (lower-case) → the text under it."""
    out: Dict[str, str] = {}
    cur: Optional[str] = None
    buf: List[str] = []
    for line in body.splitlines():
        m = re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if m:
            if cur is not None:
                out.setdefault(cur, "\n".join(buf))
            cur, buf = m.group(1).strip().lower(), []
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        out.setdefault(cur, "\n".join(buf))
    return out


def _cf_section(sections: Dict[str, str], name: str) -> Optional[str]:
    name = name.lower()
    for k, v in sections.items():
        if k.startswith(name):
            return v
    return None


def _cf_table_rows(text: str) -> List[List[str]]:
    """Data rows of the first markdown table in `text` (header and the
    separator line dropped)."""
    rows = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("|")]
    rows = [r for r in rows if not re.fullmatch(r"\|[\s:|-]+\|?", r)]
    return [[c.strip() for c in r.strip("|").split("|")] for r in rows[1:]]


# ── the expression in `applies_if` ───────────────────────────────────────


def _cf_tokens(expr: str) -> List[str]:
    toks = re.findall(r"has\([a-z0-9-]+\)|\(|\)|[A-Za-z]+|\S", expr)
    return toks


def _cf_applies(expr: str, caps: Optional[List[str]]) -> Optional[bool]:
    """True / False, or None when the answer depends on undeclared
    capabilities (§29.1: an omitted capability is unknown)."""
    expr = (expr or "true").strip()
    if caps is None and "has(" in expr:
        return None
    toks = _cf_tokens(expr)
    pos = [0]
    capset = set(caps or [])

    def peek() -> Optional[str]:
        return toks[pos[0]] if pos[0] < len(toks) else None

    def take() -> str:
        t = peek()
        if t is None:
            raise ValueError("unexpected end of applies_if")
        pos[0] += 1
        return t

    def atom() -> bool:
        t = take()
        if t == "(":
            v = disj()
            if take() != ")":
                raise ValueError("unbalanced parenthesis")
            return v
        if t == "not":
            return not atom()
        if t == "true":
            return True
        if t == "false":
            return False
        m = re.fullmatch(r"has\(([a-z0-9-]+)\)", t)
        if m:
            return m.group(1) in capset
        raise ValueError(f"unknown token {t!r}")

    def conj() -> bool:
        v = atom()
        while peek() == "and":
            take()
            rhs = atom()
            v = v and rhs
        return v

    def disj() -> bool:
        v = conj()
        while peek() == "or":
            take()
            rhs = conj()
            v = v or rhs
        return v

    v = disj()
    if peek() is not None:
        raise ValueError(f"trailing token {peek()!r}")
    return v


def _cf_caps_in(expr: str) -> List[str]:
    return re.findall(r"has\(([a-z0-9-]+)\)", expr or "")


# ── keys and signatures ──────────────────────────────────────────────────


def _cf_bytes(v: Any, n: int) -> Optional[bytes]:
    """Decode a hex or base64 string of exactly `n` bytes, else None."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if re.fullmatch(r"[0-9a-fA-F]+", s) and len(s) == 2 * n:
        return bytes.fromhex(s)
    try:
        b = base64.b64decode(s, validate=True)
    except Exception:
        return None
    return b if len(b) == n else None


def _cf_canonical(record: Dict[str, Any]) -> bytes:
    """What a runner signs: the record minus `signature`, canonical JSON."""
    body = {k: v for k, v in record.items() if k != "signature"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


_CF_EVIDENCE_FIELDS = (
    "check_id",
    "check_definition_digest",
    "inputs_digest",
    "subject_digest",
    "component",
    "author_principal",
    "runner_id",
    "result",
    "started_at",
    "finished_at",
    "signature",
)


# ── evaluation context ───────────────────────────────────────────────────


class _CfCtx:
    def __init__(self, root: Path, method: Dict[str, Any]) -> None:
        self.root = root
        self.mk = root / ".meshkore"
        self.store = _CfStore(root)
        self.method = method
        self.errors: List[str] = []
        self.rules: Dict[str, Dict[str, Any]] = {
            r["id"]: r
            for r in method.get("rules", [])
            if isinstance(r, dict) and "id" in r
        }
        self.memo: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.cache: Dict[str, Any] = {}
        self.decl = self._load_decl()
        self.runners = self._load_runners()
        self.evidence = self._load_evidence()

    # declaration -------------------------------------------------------
    def _load_decl(self) -> Dict[str, Any]:
        try:
            d = self.store.yaml("conformance.yaml")
            if d is None:
                return {}
        except _CfInfra as e:
            self.errors.append(f"conformance.yaml: {e}")
            return {"__infra__": str(e)}
        return d if isinstance(d, dict) else {}

    def _load_runners(self) -> Dict[str, bytes]:
        out: Dict[str, bytes] = {}
        raw = self.decl.get("runners")
        if raw is None:
            return out
        if not isinstance(raw, list):
            self.errors.append("conformance.yaml: runners is not a list")
            return out
        for r in raw:
            if not isinstance(r, dict) or not r.get("id"):
                self.errors.append("conformance.yaml: a runner entry has no id")
                continue
            key = _cf_bytes(r.get("public_key"), 32)
            if key is None:
                self.errors.append(
                    f"conformance.yaml: runner {r.get('id')}: public_key is not a 32-byte hex/base64 key"
                )
                continue
            out[str(r["id"])] = key
        return out

    def _load_evidence(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            rels = self.store.under("evidence/", ".json")
        except _CfInfra as e:
            self.errors.append(f"evidence: {e}")
            return out
        for rel in rels:
            name = rel.rsplit("/", 1)[-1]
            try:
                v = _cf_json_text(self.store.text(rel) or "", name)
            except _CfInfra as e:
                self.errors.append(f"{rel}: {e}")
                self.cache.setdefault("evidence_bad", []).append(name)
                continue
            for rec in v if isinstance(v, list) else [v]:
                if isinstance(rec, dict):
                    out.append(rec)
                else:
                    self.errors.append(f"{rel}: a record is not an object")
        return out

    def trusted(self, rec: Dict[str, Any]) -> bool:
        """§29.4: a registered runner key + a protected-definition binding."""
        memo = self.cache.setdefault("trusted", {})
        if id(rec) not in memo:
            memo[id(rec)] = self._trusted(rec)
        return memo[id(rec)]

    def _trusted(self, rec: Dict[str, Any]) -> bool:
        if any(not rec.get(f) for f in _CF_EVIDENCE_FIELDS):
            return False
        key = self.runners.get(str(rec.get("runner_id")))
        sig = _cf_bytes(rec.get("signature"), 64)
        if key is None or sig is None:
            return False
        return ed25519_verify(key, _cf_canonical(rec), sig)

    def components(self) -> List[Dict[str, Any]]:
        if "components" not in self.cache:
            self.cache["components"] = self._components()
        return self.cache["components"]

    def _components(self) -> List[Dict[str, Any]]:
        raw = self.decl.get("components")
        out: List[Dict[str, Any]] = []
        if isinstance(raw, list):
            for c in raw:
                if isinstance(c, dict) and c.get("id"):
                    out.append(c)
                else:
                    self.errors.append("conformance.yaml: a component entry has no id")
        if not out:
            self.errors.append(
                "no components declared in conformance.yaml; the project "
                "was evaluated as one implicit component 'project' with unknown capabilities"
            )
            out = [{"id": "project"}]
        return out

    def once(self, key: str, fn: Callable[[], Any]) -> Any:
        """Cache a project-wide computation, including an infra failure."""
        if key not in self.cache:
            try:
                self.cache[key] = ("ok", fn())
            except _CfInfra as e:
                self.cache[key] = ("infra", e)
        kind, val = self.cache[key]
        if kind == "infra":
            raise _CfInfra(str(val))
        return val


# ── shared loaders (project-wide) ────────────────────────────────────────


def _cf_rel(ctx: _CfCtx, p: str) -> Path:
    s = str(p)
    return ctx.root / (s[2:] if s.startswith("./") else s)


def _cf_inventory(ctx: _CfCtx) -> Optional[List[Dict[str, Any]]]:
    """§35.1 test inventory: record `test-inventory.yaml` → `tests: [...]`."""

    def load() -> Optional[List[Dict[str, Any]]]:
        inv = ctx.store.yaml("test-inventory.yaml")
        if inv is None:
            return None
        tests = _cf_list(inv.get("tests"), "test-inventory.yaml tests")
        if any(not isinstance(t, dict) or not t.get("id") for t in tests):
            raise _CfInfra("test-inventory.yaml: an entry has no id")
        return tests

    return ctx.once("inventory", load)


def _cf_test_exists(ctx: _CfCtx, ref: str) -> bool:
    ref = ref.strip().strip("`")
    if not ref:
        return False
    try:
        inv = _cf_inventory(ctx) or []
    except _CfInfra:
        inv = []
    if any(str(t.get("id")) == ref for t in inv):
        return True
    path = ref.split("::", 1)[0]
    return bool(path) and _cf_rel(ctx, path).is_file()


def _cf_baseline(ctx: _CfCtx, name: str) -> set:
    """§35.7 protected baseline of identified debt: record
    `baselines/<name>.yaml` with `items: [...]`. Absent = empty."""

    def load() -> set:
        b = ctx.store.yaml(f"baselines/{name}.yaml")
        if b is None:
            return set()
        return {
            str(x) for x in _cf_list(b.get("items"), f"baselines/{name}.yaml items")
        }

    return ctx.once("baseline:" + name, load)


def _cf_cards(ctx: _CfCtx) -> Dict[str, Dict[str, Any]]:
    """Every catalog card: path from the project root → parsed card (records
    `catalog/*.yaml`, names starting with `_` excluded, plus any component's
    `catalog:` file beside the code)."""

    def load() -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        found: List[Tuple[str, Dict[str, Any]]] = []
        for rel in ctx.store.under("catalog/", ".yaml"):
            if "/" not in rel[len("catalog/") :] and not rel.rsplit("/", 1)[
                -1
            ].startswith("_"):
                found.append((".meshkore/" + rel, ctx.store.yaml(rel) or {}))
        for c in ctx.components():
            if c.get("catalog"):
                p = _cf_rel(ctx, c["catalog"])
                key = p.relative_to(ctx.root).as_posix()
                if p.is_file() and key not in dict(found):
                    found.append((key, _cf_yaml_file(p)))
        for key, card in found:
            if not isinstance(card.get("metadata", {}), dict) or not isinstance(
                card.get("spec", {}), dict
            ):
                raise _CfInfra(
                    f"{key.rsplit('/', 1)[-1]}: metadata/spec are not mappings"
                )
            out[key] = card
        return out

    return ctx.once("cards", load)


def _cf_card_name(card: Dict[str, Any]) -> Optional[str]:
    n = (card.get("metadata") or {}).get("name")
    return str(n) if n else None


def _cf_card_for(ctx: _CfCtx, comp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cards = _cf_cards(ctx)
    if comp.get("catalog"):
        p = _cf_rel(ctx, comp["catalog"])
        for rel, card in cards.items():
            if ctx.root / rel == p:
                return card
        return None
    for card in cards.values():
        if _cf_card_name(card) == str(comp["id"]):
            return card
    return None


def _cf_spec(card: Dict[str, Any]) -> Dict[str, Any]:
    return card.get("spec") or {}


def _cf_flows(ctx: _CfCtx) -> Optional[List[Dict[str, Any]]]:
    def load() -> Optional[List[Dict[str, Any]]]:
        doc = ctx.store.yaml("catalog/_flows.yaml")
        if doc is None:
            return None
        flows = _cf_list(doc.get("flows"), "_flows.yaml flows")
        if any(not isinstance(f, dict) for f in flows):
            raise _CfInfra("_flows.yaml: a flow is not a mapping")
        return flows

    return ctx.once("flows", load)


_CF_CRIT_LINE = re.compile(r"^\s*[-*]\s+\*\*(CRIT-[A-Za-z0-9._-]+?)(?=[\s·*])")


def _cf_criteria(ctx: _CfCtx) -> Optional[Dict[str, Any]]:
    """§36.1 criteria: context docs `context/criteria` and `context/criteria/*`.
    None when there is no criteria document."""

    def load() -> Optional[Dict[str, Any]]:
        ids = sorted(
            str(r["id"])
            for r in ctx.store.rows("docs", kind="context")
            if r["id"] == "context/criteria"
            or str(r["id"]).startswith("context/criteria/")
        )
        if not ids:
            return None
        crits: List[Dict[str, Any]] = []
        contradictions: List[List[str]] = []
        has_section = False
        for doc_id in ids:
            text = str(ctx.store.row(doc_id).get("body") or "")
            for line in text.splitlines():
                m = _CF_CRIT_LINE.match(line)
                if not m:
                    continue
                since = re.search(r"since\s+(\d{4}-\d{2}-\d{2})", line)
                tm = re.search(r"·\s*tests?\s+(.+?)(?:\s+·|$)", line)
                tests = []
                if tm:
                    tests = [
                        t.strip().strip("`")
                        for t in re.split(r"[,\s]+", tm.group(1))
                        if t.strip().strip("`")
                        and t.strip().lower() not in ("none", "—", "-", "n/a")
                    ]
                crits.append(
                    {
                        "id": m.group(1),
                        "since": since.group(1) if since else None,
                        "tests": tests,
                    }
                )
            sec = _cf_section(_cf_sections(text), "contradictions")
            if sec is not None:
                has_section = True
                contradictions += [
                    r
                    for r in _cf_table_rows(sec)
                    if any(c not in ("", "—", "-") for c in r)
                ]
        if not crits:
            raise _CfInfra("criteria files contain zero CRIT- lines")
        return {
            "crits": crits,
            "contradictions": contradictions,
            "has_section": has_section,
        }

    return ctx.once("criteria", load)


def _cf_initiatives(ctx: _CfCtx) -> List[Dict[str, Any]]:
    def load() -> List[Dict[str, Any]]:
        out = []
        for r in sorted(ctx.store.rows("initiatives"), key=lambda r: str(r["id"])):
            row = ctx.store.row(str(r["id"]))
            out.append(
                {
                    "file": f"{r['id']}.md",
                    "fm": _cf_fields(row),
                    "body": str(row.get("body") or ""),
                }
            )
        return out

    return ctx.once("initiatives", load)


_CF_DECISION_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*\.md$")


def _cf_decisions(ctx: _CfCtx) -> List[Dict[str, Any]]:
    def load() -> List[Dict[str, Any]]:
        out = []
        for r in sorted(
            ctx.store.rows("docs", kind="decision"), key=lambda r: str(r["id"])
        ):
            stem = str(r["id"]).rsplit("/", 1)[-1]
            if stem.lower() == "readme":
                continue
            row = ctx.store.row(str(r["id"]))
            fm = _cf_fields(row)
            fm.pop("id", None)
            out.append(
                {
                    "file": f"{stem}.md",
                    "id": stem,
                    "fm": fm,
                    "body": str(row.get("body") or ""),
                }
            )
        if not out:
            raise _CfInfra("zero decision docs (kind decision)")
        return out

    return ctx.once("decisions", load)


def _cf_json_dir(ctx: _CfCtx, sub: str, require: bool) -> List[Tuple[str, Any]]:
    def load() -> List[Tuple[str, Any]]:
        out = [
            (rel.rsplit("/", 1)[-1], _cf_json_text(ctx.store.text(rel) or "", rel))
            for rel in ctx.store.under(sub + "/", ".json")
        ]
        if require and not out:
            raise _CfInfra(f"zero records under {sub}/")
        return out

    return ctx.once("jsondir:" + sub, load)


# ── data checks ──────────────────────────────────────────────────────────
# Each returns (state, detail) or raises _CfInfra. Project-wide checks ignore
# `comp`. State is one of passed / failed / not-assessed.

_CfResult = Tuple[str, str]


def _cf_fail(problems: List[str], ok: str) -> _CfResult:
    if problems:
        more = f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""
        return "failed", "; ".join(problems[:5]) + more
    return "passed", ok


def _cf_chk_l0_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    """§2.1 layout: the pinned edition, project.db + journal.db, the project
    tool, and a `cluster` config row with an id. (`meshkore.py check` also
    inspects git wiring, which a data-only evaluator cannot run.)"""
    sv = ctx.mk / "STANDARD_VERSION"
    if not sv.is_file():
        return "failed", ".meshkore/STANDARD_VERSION is missing"
    raw = _cf_read(sv).strip()
    if not re.fullmatch(r"\d+", raw):
        raise _CfInfra(f"STANDARD_VERSION is not an integer ({raw[:20]!r})")
    if int(raw) < _CF_MIN_EDITION:
        return (
            "failed",
            f"edition {raw} is unsupported (< {_CF_MIN_EDITION}); re-apply the layout",
        )
    missing = [
        rel
        for rel in ("project.db", "journal.db", "tool/meshkore.py")
        if not (ctx.mk / rel).is_file()
    ]
    if missing:
        return (
            "failed",
            "layout incomplete: missing .meshkore/" + ", .meshkore/".join(missing),
        )
    try:
        cluster = _cf_json_text(
            str(ctx.store.row("cluster").get("body") or "{}"), "config cluster"
        )
    except _CfInfra as e:
        return "failed", str(e)
    if not isinstance(cluster, dict) or not cluster.get("id"):
        return "failed", "config `cluster` has no id"
    return "passed", f"edition {raw}, project.db layout present"


def _cf_ctx_index(ctx: _CfCtx) -> List[Dict[str, Any]]:
    """§3.5 context map: the node/parent/load columns of the docs table."""

    def load() -> List[Dict[str, Any]]:
        return [
            {
                "id": str(r.get("node")),
                "parent": r.get("parent") or "",
                "title": r.get("title") or "",
                "doc": str(r["id"]),
                "kind": r.get("kind"),
                "load": r.get("load"),
            }
            for r in ctx.store.rows("docs")
            if r.get("node")
        ]

    return ctx.once("ctx_index", load)


def _cf_chk_ctx_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    nodes = _cf_ctx_index(ctx)
    if not nodes:
        return "failed", "no docs row carries a context-map node"
    ids = {n["id"] for n in nodes}
    problems = [
        f"{n['id']}: parent {n['parent']!r} does not resolve"
        for n in nodes
        if n["parent"] and n["parent"] not in ids
    ]
    return _cf_fail(problems, f"{len(nodes)} nodes resolve")


def _cf_chk_ctx_3(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    docs = sorted(str(r["id"]) for r in ctx.store.rows("docs", kind="context"))
    if not docs:
        raise _CfInfra("zero context docs to reach")
    mapped = {n["doc"] for n in _cf_ctx_index(ctx)}
    orphans = [d for d in docs if d not in mapped]
    return _cf_fail(
        [f"unreachable: {d}" for d in orphans], f"{len(docs)} context docs reachable"
    )


def _cf_card_or_fail(
    ctx: _CfCtx, comp: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[_CfResult]]:
    card = _cf_card_for(ctx, comp)
    if card is None:
        return None, ("failed", f"no catalog card for component {comp['id']!r}")
    return card, None


def _cf_chk_cat_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    card, bad = _cf_card_or_fail(ctx, comp)
    if bad:
        return bad
    spec = _cf_spec(card)
    paths = _cf_str_list(spec.get("paths"))
    if not paths:
        raise _CfInfra("card declares zero paths")
    refs = list(paths)
    refs += [e.split(":", 1)[0] for e in _cf_str_list(spec.get("entry"))]
    for api in _cf_list(spec.get("providesApis"), "providesApis"):
        if isinstance(api, dict) and api.get("definition"):
            refs.append(str(api["definition"]).split("#", 1)[0])
    cfg = spec.get("config")
    if isinstance(cfg, dict) and cfg.get("definition"):
        refs.append(str(cfg["definition"]).split("#", 1)[0])
    fo = spec.get("failover")
    if isinstance(fo, dict):
        refs += _cf_str_list(fo.get("paths"))
    if spec.get("docs"):
        refs.append(str(spec["docs"]))
    missing = [r for r in refs if r and not _cf_rel(ctx, r).exists()]
    return _cf_fail(
        [f"does not resolve: {m}" for m in missing], f"{len(refs)} references resolve"
    )


def _cf_owns(prefix: str, rel: str) -> bool:
    prefix = prefix[2:] if prefix.startswith("./") else prefix
    if prefix.endswith("/"):
        return rel.startswith(prefix)
    return rel == prefix or rel.startswith(prefix + "/")


def _cf_chk_cat_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    roots = _cf_str_list(ctx.decl.get("source_roots"))
    if not roots:
        return (
            "not-assessed",
            "no source_roots declared in conformance.yaml; shipped source unknown",
        )

    def scan() -> List[str]:
        files: List[str] = []
        for r in roots:
            base = _cf_rel(ctx, r)
            if not base.is_dir():
                raise _CfInfra(f"source root {r!r} does not exist")
            for p in sorted(base.rglob("*")):
                rel = p.relative_to(ctx.root)
                if p.is_file() and not any(
                    part.startswith(".") or part in ("__pycache__", "node_modules")
                    for part in rel.parts
                ):
                    files.append(rel.as_posix())
        return files

    files = ctx.once("shipped", scan)
    if not files:
        raise _CfInfra("zero shipped source files under source_roots")
    owners = [
        (_cf_card_name(c) or rel, _cf_str_list(_cf_spec(c).get("paths")))
        for rel, c in _cf_cards(ctx).items()
    ]
    skip = _cf_str_list(ctx.decl.get("not_cataloged"))
    problems = []
    for f in files:
        if any(_cf_owns(s, f) for s in skip):
            continue
        who = [n for n, ps in owners if any(_cf_owns(p, f) for p in ps)]
        if not who:
            problems.append(f"unowned: {f}")
        elif len(who) > 1:
            problems.append(f"owned twice: {f} ({', '.join(who)})")
    return _cf_fail(problems, f"{len(files)} shipped files owned exactly once")


_CF_KINDS = ("external", "component", "system", "zone", "relay")


def _cf_ref_name(ref: str) -> str:
    k, sep, n = str(ref).partition(":")
    return n if sep and k.lower() in _CF_KINDS else str(ref)


def _cf_chk_cat_3(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    cards = _cf_cards(ctx)
    if not cards:
        raise _CfInfra("zero catalog cards")
    names: List[str] = []
    problems = []
    for rel, c in cards.items():
        n = _cf_card_name(c)
        if not n:
            problems.append(f"{rel}: no metadata.name")
            continue
        names.append(n)
        names += _cf_str_list((c.get("metadata") or {}).get("aliases"))
    dups = sorted({n for n in names if names.count(n) > 1})
    if dups:
        problems.append("names not unique: " + ", ".join(dups))
    known = set(names)
    for rel, c in cards.items():
        spec, who = _cf_spec(c), _cf_card_name(c) or rel
        refs = _cf_str_list(spec.get("system")) + _cf_str_list(spec.get("dependsOn"))
        fo = spec.get("failover")
        if isinstance(fo, dict):
            refs += _cf_str_list(fo.get("standins"))
        problems += [
            f"{who}: {r!r} does not resolve"
            for r in refs
            if _cf_ref_name(r) not in known
        ]
    for f in _cf_flows(ctx) or []:
        for end in ("from", "to"):
            if _cf_ref_name(str(f.get(end) or "")) not in known:
                problems.append(f"flow {end} {f.get(end)!r} does not resolve")
    return _cf_fail(problems, f"{len(cards)} cards, names unique, references resolve")


def _cf_card_incomplete(card: Dict[str, Any]) -> List[str]:
    spec, meta = _cf_spec(card), card.get("metadata") or {}
    missing = []
    if not meta.get("description"):
        missing.append("description")
    for f in ("owner", "lifecycle", "docs"):
        if not spec.get(f):
            missing.append(f)
    if not _cf_str_list(spec.get("paths")):
        missing.append("paths")
    if "providesApis" not in spec and "consumesApis" not in spec:
        missing.append("providesApis|consumesApis")
    for f in ("data", "emits"):
        if f not in spec:
            missing.append(f)
    fo = spec.get("failover")
    if not isinstance(fo, dict) or not fo.get("mode"):
        missing.append("failover.mode")
    return missing


def _cf_chk_cat_4(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    card, bad = _cf_card_or_fail(ctx, comp)
    if bad:
        return bad
    name = _cf_card_name(card) or str(comp["id"])
    base = _cf_baseline(ctx, "catalog-incomplete")
    missing = _cf_card_incomplete(card)
    if missing and name not in base:
        return (
            "failed",
            f"card incomplete ({', '.join(missing)}) and not in baselines/catalog-incomplete.yaml",
        )
    if not missing and name in base:
        return (
            "failed",
            "card is complete but still listed in baselines/catalog-incomplete.yaml (paid debt must leave)",
        )
    return (
        "passed",
        "card complete" if not missing else "incomplete card is identified debt",
    )


def _cf_chk_cat_6(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    card, bad = _cf_card_or_fail(ctx, comp)
    if bad:
        return bad
    fo = _cf_spec(card).get("failover")
    mode = fo.get("mode") if isinstance(fo, dict) else None
    if not mode:
        return "failed", "failover.mode not declared"
    if str(mode) == "none":
        return "passed", "failover.mode is none"
    inv = _cf_inventory(ctx)
    if inv is None:
        return "failed", "no test inventory (record test-inventory.yaml)"
    names = {str(comp["id"]), _cf_card_name(card)}
    hits = [
        t
        for t in inv
        if t.get("technique") == "fault"
        and names & set(_cf_str_list(t.get("components")))
    ]
    if not hits:
        return (
            "failed",
            f"failover.mode {mode} but no fault-technique test covers the component",
        )
    return "passed", f"{len(hits)} fault test(s) cover the component"


def _cf_chk_cat_7(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    card, bad = _cf_card_or_fail(ctx, comp)
    if bad:
        return bad

    def writes(c: Dict[str, Any]) -> Tuple[List[str], Any]:
        data = _cf_spec(c).get("data")
        if data is None or data == [] or data == "":
            return [], None
        if not isinstance(data, dict):
            raise _CfInfra(f"{_cf_card_name(c)}: data is neither a mapping nor []")
        return [str(x) for x in _cf_list(data.get("writes"), "data.writes")], data.get(
            "writerEnforcement"
        )

    mine, enforcement = writes(card)
    if not mine:
        return "passed", "the component declares no writes"
    problems = []
    if not enforcement:
        problems.append("writes declared without writerEnforcement")
    me = _cf_card_name(card)
    for c in _cf_cards(ctx).values():
        if _cf_card_name(c) == me:
            continue
        shared = sorted(set(mine) & set(writes(c)[0]))
        if shared:
            problems.append(f"{', '.join(shared)} also written by {_cf_card_name(c)}")
    return _cf_fail(
        problems, f"single writer of {', '.join(mine)}, enforced by {enforcement}"
    )


def _cf_chk_view_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    private = sorted(
        n
        for n in (
            _cf_card_name(c)
            for c in _cf_cards(ctx).values()
            if _cf_spec(c).get("visibility") == "private"
        )
        if n
    )
    outs: List[str] = []
    views = ctx.store.yaml("views.yaml")
    if views is not None:
        for v in _cf_list(views.get("views"), "views.yaml views"):
            if not isinstance(v, dict) or not v.get("out"):
                raise _CfInfra("views.yaml: a view has no out")
            filt = v.get("filter") if isinstance(v.get("filter"), dict) else {}
            if filt.get("visibility") == "public":
                outs.append(str(v["out"]))
    if ctx.store.has("public/conformance.json"):
        outs.append(".meshkore/public/conformance.json")
    problems = []
    for o in outs:
        rec = o[len(".meshkore/") :] if o.startswith(".meshkore/") else None
        text = ctx.store.text(rec) if rec else None
        if text is None:
            p = _cf_rel(ctx, o)
            if not p.is_file():
                raise _CfInfra(f"public view {o!r} is not generated")
            text = _cf_read(p)
        problems += [
            f"{o} names private {n!r}"
            for n in private
            if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text)
        ]
    return _cf_fail(
        problems, f"{len(outs)} public projection(s) free of private elements"
    )


def _cf_chk_cri_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    cr = _cf_criteria(ctx)
    if cr is None:
        return (
            "failed",
            "no criteria document (context/criteria or context/criteria/*)",
        )
    ids = [c["id"] for c in cr["crits"]]
    problems = []
    dups = sorted({i for i in ids if ids.count(i) > 1})
    if dups:
        problems.append("duplicate ids: " + ", ".join(dups))
    for c in cr["crits"]:
        if not c["since"]:
            problems.append(f"{c['id']}: no 'since <date>'")
        problems += [
            f"{c['id']}: cited test {t!r} does not exist"
            for t in c["tests"]
            if not _cf_test_exists(ctx, t)
        ]
    return _cf_fail(problems, f"{len(ids)} criteria, unique and dated")


def _cf_chk_cri_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    cr = _cf_criteria(ctx)
    if cr is None:
        return "failed", "no criteria document"
    if not cr["has_section"]:
        return "failed", "criteria have no Contradictions section"
    if cr["contradictions"]:
        return "failed", f"{len(cr['contradictions'])} open contradiction(s)"
    return "passed", "Contradictions table is empty"


def _cf_chk_cri_3(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    cr = _cf_criteria(ctx) or {"crits": []}
    base = _cf_baseline(ctx, "untested-criteria")
    untested = {c["id"] for c in cr["crits"] if not c["tests"]}
    problems = [
        f"{i}: untested and not identified debt" for i in sorted(untested - base)
    ]
    problems += [
        f"{i}: in baselines/untested-criteria.yaml but not an untested criterion"
        for i in sorted(base - untested)
    ]
    return _cf_fail(problems, f"{len(untested)} untested criteria, all identified debt")


def _cf_chk_tst_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    inv = _cf_inventory(ctx)
    if inv is None:
        return "failed", "no test inventory (record test-inventory.yaml)"
    if not inv:
        raise _CfInfra("test inventory has zero entries")
    bad = [
        str(t["id"])
        for t in inv
        if t.get("determinism") == "nondeterministic" and t.get("gate") is True
    ]
    return _cf_fail(
        [f"nondeterministic test in the gate: {b}" for b in bad],
        f"{len(inv)} tests, none nondeterministic in the gate",
    )


def _cf_chk_tst_3(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    cr = _cf_criteria(ctx) or {"crits": []}
    base = _cf_baseline(ctx, "untested-criteria")
    problems = [
        f"{c['id']}: cites no existing test and is not identified debt"
        for c in cr["crits"]
        if not any(_cf_test_exists(ctx, t) for t in c["tests"]) and c["id"] not in base
    ]
    return _cf_fail(
        problems, f"{len(cr['crits'])} criteria cite a test or are identified debt"
    )


def _cf_chk_tst_4(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    inv = ctx.store.yaml(f"risk/{comp['id']}.yaml")
    if inv is None:
        return "failed", f"no risk inventory (record risk/{comp['id']}.yaml)"
    risks = _cf_list(inv.get("risks"), "risks")
    if not risks:
        return "failed", "risk inventory is empty"
    return "passed", f"{len(risks)} risk(s) inventoried"


def _cf_chk_evd_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    if ctx.cache.get("evidence_bad"):
        raise _CfInfra(
            "unparseable evidence file(s): " + ", ".join(ctx.cache["evidence_bad"])
        )
    raw = ctx.decl.get("runners")
    if not isinstance(raw, list) or not raw:
        return "failed", "no trusted runner registered in conformance.yaml runners"
    if len(ctx.runners) != len(raw):
        return "failed", "a registered runner has no valid ed25519 public key"
    return (
        "passed",
        f"{len(ctx.runners)} trusted runner(s); evidence is accepted only signed by them",
    )


_CF_LANE_RANK = {"low": 0, "medium": 1, "high": 2}
_CF_LANES = ["fast", "standard", "programme"]
_CF_FACTORS = (
    "exposure",
    "privilege",
    "data_class",
    "compatibility",
    "blast_radius",
    "reversibility",
)


def _cf_chk_lane_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    inits = _cf_initiatives(ctx)
    if not inits:
        raise _CfInfra("zero initiatives")
    problems = []
    for i in inits:
        fm, who = i["fm"], i["fm"].get("id") or i["file"]
        lane = fm.get("lane")
        if lane not in _CF_LANES:
            problems.append(
                f"{who}: no lane recorded"
                if not lane
                else f"{who}: unknown lane {lane!r}"
            )
            continue
        risk = fm.get("risk") if isinstance(fm.get("risk"), dict) else {}
        rank = max(_CF_LANE_RANK.get(str(risk.get(f, "high")), 2) for f in _CF_FACTORS)
        if _CF_LANES.index(lane) < rank and not fm.get("lane_approved_by"):
            problems.append(
                f"{who}: lane {lane} below computed {_CF_LANES[rank]} without an owner approval"
            )
    return _cf_fail(problems, f"{len(inits)} initiatives record a consistent lane")


def _cf_chk_rev_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    reviews = _cf_json_dir(ctx, "reviews", require=True)
    problems, n = [], 0
    for name, rv in reviews:
        if not isinstance(rv, dict) or not isinstance(rv.get("findings", []), list):
            raise _CfInfra(f"reviews/{name}: findings is not a list")
        for f in rv.get("findings", []):
            if not isinstance(f, dict):
                raise _CfInfra(f"reviews/{name}: a finding is not an object")
            if (
                str(f.get("severity", "")).upper() in ("BLOCKER", "MAJOR")
                and f.get("status") == "closed"
            ):
                n += 1
                if not _cf_test_exists(ctx, str(f.get("test") or "")):
                    problems.append(
                        f"{name}:{f.get('id')}: closed without an existing test"
                    )
                if not f.get("negative_control"):
                    problems.append(
                        f"{name}:{f.get('id')}: closed without a negative control"
                    )
    return _cf_fail(
        problems,
        f"{n} closed BLOCKER/MAJOR finding(s), each with a test and a negative control",
    )


def _cf_chk_rev_3(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    approvals = _cf_json_dir(ctx, "approvals", require=True)
    problems = []
    for name, a in approvals:
        if not isinstance(a, dict):
            raise _CfInfra(f"approvals/{name}: not an object")
        authors = _cf_str_list(a.get("author_principals")) + _cf_str_list(
            a.get("author_principal")
        )
        approver = a.get("approver_principal")
        if not approver:
            problems.append(f"{name}: no approver_principal")
        elif not authors:
            problems.append(f"{name}: no author principal recorded")
        elif str(approver) in authors:
            problems.append(f"{name}: self-approval by {approver}")
    return _cf_fail(problems, f"{len(approvals)} approval(s), all independent")


_CF_ADR_STATUS = ("proposed", "accepted", "superseded", "rejected")
_CF_ADR_SECTIONS = (
    "context and problem",
    "considered options",
    "decision outcome",
    "consequences",
    "confirmation",
)


def _cf_chk_adr_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    decs = _cf_decisions(ctx)
    by_id = {d["id"]: d for d in decs}
    problems = []
    for d in decs:
        fm, who = d["fm"], d["file"]
        if not _CF_DECISION_NAME.match(d["file"]):
            problems.append(f"{who}: name is not <yyyy-mm-dd>-<slug>.md")
        if fm.get("status") not in _CF_ADR_STATUS:
            problems.append(f"{who}: status {fm.get('status')!r} invalid")
        if not fm.get("date"):
            problems.append(f"{who}: no date")
        if not _cf_str_list(fm.get("deciders")):
            problems.append(f"{who}: no deciders")
        secs = _cf_sections(d["body"])
        problems += [
            f"{who}: missing section {s!r}"
            for s in _CF_ADR_SECTIONS
            if _cf_section(secs, s) is None
        ]
        for old in _cf_str_list(fm.get("supersedes")):
            o = by_id.get(old)
            if o is None:
                problems.append(f"{who}: supersedes unknown {old!r}")
            elif (
                d["id"] not in _cf_str_list(o["fm"].get("superseded_by"))
                or o["fm"].get("status") != "superseded"
            ):
                problems.append(f"{who}: supersede link to {old} not mirrored")
        for new in _cf_str_list(fm.get("superseded_by")):
            n = by_id.get(new)
            if n is None or d["id"] not in _cf_str_list(n["fm"].get("supersedes")):
                problems.append(f"{who}: superseded_by {new!r} not mirrored")
    return _cf_fail(problems, f"{len(decs)} decision record(s) follow the schema")


def _cf_chk_adr_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    acc = [d for d in _cf_decisions(ctx) if d["fm"].get("status") == "accepted"]
    if not acc:
        raise _CfInfra(
            "zero accepted decision records (status-keyed check needs ≥ 1 case)"
        )
    problems = []
    for d in acc:
        conf = _cf_section(_cf_sections(d["body"]), "confirmation") or ""
        dated = re.search(r"\b\d{4}-\d{2}-\d{2}\b", conf)
        tested = any(_cf_test_exists(ctx, t) for t in re.findall(r"`([^`]+)`", conf))
        if not (dated or tested):
            problems.append(
                f"{d['file']}: Confirmation names no existing test and no dated live check"
            )
    return _cf_fail(problems, f"{len(acc)} accepted decision(s) confirmed")


def _cf_chk_aud_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    files = [r for r in ctx.store.under("audits/", ".yaml") if r.count("/") == 1]
    problems, n = [], 0
    for rel in files:
        a = ctx.store.yaml(rel) or {}
        name = rel.rsplit("/", 1)[-1]
        points = _cf_list(a.get("points"), f"{rel} points")
        replies = _cf_list(a.get("replies"), f"{rel} replies")
        answered = {
            str(r.get("id"))
            for r in replies
            if isinstance(r, dict)
            and str(r.get("verdict", "")).upper() in ("A", "Q", "R")
        }
        n += len(points)
        problems += [
            f"{name}: point {pt} has no A/Q/R reply row"
            for pt in points
            if str(pt) not in answered
        ]
    if not files:
        return "passed", "no audit on file"
    return _cf_fail(problems, f"{n} audit point(s), each with a reply row")


def _cf_chk_clo_1(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    inits = _cf_initiatives(ctx)
    if not inits:
        raise _CfInfra("zero initiatives")
    problems = [f"{i['file']}: no id" for i in inits if not i["fm"].get("id")]
    ids = [str(i["fm"]["id"]).lower() for i in inits if i["fm"].get("id")]
    dups = sorted({x for x in ids if ids.count(x) > 1})
    if dups:
        problems.append("duplicate initiative ids: " + ", ".join(dups))
    return _cf_fail(problems, f"{len(inits)} initiative ids unique")


def _cf_chk_clo_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    decs = _cf_decisions(ctx)
    ids = {str(i["fm"].get("id")) for i in _cf_initiatives(ctx) if i["fm"].get("id")}
    problems = []
    for d in decs:
        ini = d["fm"].get("initiative")
        if not ini:
            problems.append(f"{d['file']}: cites no initiative")
        elif str(ini) not in ids:
            problems.append(f"{d['file']}: initiative {ini!r} does not exist")
    return _cf_fail(problems, f"{len(decs)} decision(s) cite an existing initiative")


def _cf_chk_clo_3(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    done = [i for i in _cf_initiatives(ctx) if i["fm"].get("status") == "done"]
    if not done:
        raise _CfInfra(
            "zero initiatives with status done (status-keyed check needs ≥ 1 case)"
        )
    problems = []
    for i in done:
        sec = _cf_section(_cf_sections(i["body"]), "closure")
        if sec is None:
            problems.append(f"{i['fm'].get('id') or i['file']}: no Closure section")
            continue
        rows = {r[0].strip() for r in _cf_table_rows(sec) if r}
        missing = [str(n) for n in range(1, 10) if str(n) not in rows]
        if missing:
            problems.append(
                f"{i['fm'].get('id') or i['file']}: closure rows missing: {', '.join(missing)}"
            )
    return _cf_fail(problems, f"{len(done)} done initiative(s) carry rows 1-9")


def _cf_chk_obs_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    flows = _cf_flows(ctx)
    if flows is None:
        return "failed", "no flows record (catalog/_flows.yaml)"
    if not flows:
        raise _CfInfra("zero flows")
    base = _cf_baseline(ctx, "uncaptured-flows")
    uncaptured = {
        f"{f.get('from')}->{f.get('to')}" for f in flows if f.get("captured") is False
    }
    problems = [
        f"uncaptured flow {k} is not identified debt" for k in sorted(uncaptured - base)
    ]
    problems += [
        f"{k} is in baselines/uncaptured-flows.yaml but captured or gone"
        for k in sorted(base - uncaptured)
    ]
    return _cf_fail(
        problems,
        f"{len(flows)} flows; {len(uncaptured)} uncaptured, all identified debt",
    )


def _cf_chk_rel_2(ctx: _CfCtx, comp: Dict[str, Any]) -> _CfResult:
    policy = ctx.store.yaml(f"release/{comp['id']}.yaml")
    if policy is None:
        return "failed", f"no release policy (record release/{comp['id']}.yaml)"
    canary = policy.get("canary")
    if canary is None:
        return "failed", "no canary declared"
    if not isinstance(canary, dict):
        raise _CfInfra("canary is not a mapping")
    problems = []
    if not _cf_str_list(canary.get("slis")):
        problems.append("canary declares no SLIs")
    if not canary.get("observation_period"):
        problems.append("canary declares no observation_period")
    return _cf_fail(problems, "canary SLIs and observation period declared")


_CF_DATA_CHECKS: Dict[str, Callable[[_CfCtx, Dict[str, Any]], _CfResult]] = {
    "R-L0-1": _cf_chk_l0_1,
    "R-CTX-1": _cf_chk_ctx_1,
    "R-CTX-3": _cf_chk_ctx_3,
    "R-CAT-1": _cf_chk_cat_1,
    "R-CAT-2": _cf_chk_cat_2,
    "R-CAT-3": _cf_chk_cat_3,
    "R-CAT-4": _cf_chk_cat_4,
    "R-CAT-6": _cf_chk_cat_6,
    "R-CAT-7": _cf_chk_cat_7,
    "R-VIEW-2": _cf_chk_view_2,
    "R-CRI-1": _cf_chk_cri_1,
    "R-CRI-2": _cf_chk_cri_2,
    "R-CRI-3": _cf_chk_cri_3,
    "R-TST-2": _cf_chk_tst_2,
    "R-TST-3": _cf_chk_tst_3,
    "R-TST-4": _cf_chk_tst_4,
    "R-EVD-1": _cf_chk_evd_1,
    "R-LANE-1": _cf_chk_lane_1,
    "R-REV-1": _cf_chk_rev_1,
    "R-REV-3": _cf_chk_rev_3,
    "R-ADR-1": _cf_chk_adr_1,
    "R-ADR-2": _cf_chk_adr_2,
    "R-AUD-1": _cf_chk_aud_1,
    "R-CLO-1": _cf_chk_clo_1,
    "R-CLO-2": _cf_chk_clo_2,
    "R-CLO-3": _cf_chk_clo_3,
    "R-OBS-2": _cf_chk_obs_2,
    "R-REL-2": _cf_chk_rel_2,
    # R-DIS-3 (append-only acknowledgement log) needs history, not a tree:
    # it is an evidence rule in the registry (check: evidence).
    # Not a data check.
}


# ── rule evaluation ──────────────────────────────────────────────────────


def _cf_res(
    rid: str, state: str, detail: str, modifiers: Optional[List[str]] = None
) -> Dict[str, Any]:
    return {
        "rule": rid,
        "state": state,
        "modifiers": list(modifiers or []),
        "detail": detail,
    }


def _cf_exception(ctx: _CfCtx, rid: str, cid: str) -> Optional[Dict[str, Any]]:
    raw = ctx.decl.get("exceptions")
    for e in raw if isinstance(raw, list) else []:
        if (
            not isinstance(e, dict)
            or e.get("rule") != rid
            or str(e.get("component")) != cid
        ):
            continue
        if not (e.get("reason") and e.get("approved_by") and e.get("expires")):
            continue  # an exception without reason, authority and expiry is not one
        try:
            exp = datetime.date.fromisoformat(str(e["expires"]))
        except ValueError:
            continue
        if exp >= _cf_today():
            return e
    return None


def _cf_evidence_state(ctx: _CfCtx, rule: Dict[str, Any], cid: str) -> Dict[str, Any]:
    rid = rule["id"]
    recs = [
        r
        for r in ctx.evidence
        if (r.get("check_id") == rid or r.get("rule") == rid)
        and str(r.get("component")) == cid
    ]
    if not recs:
        return _cf_res(rid, "not-assessed", "no evidence record")
    trusted = [r for r in recs if ctx.trusted(r)]
    if not trusted:
        return _cf_res(
            rid,
            "not-assessed",
            f"{len(recs)} record(s), none signed by a registered runner; self-reported evidence never satisfies a {rule.get('stage')}-stage rule",
            ["self-reported"],
        )
    best = max(trusted, key=lambda r: str(r.get("finished_at")))
    result = best.get("result")
    if result == "passed":
        return _cf_res(
            rid,
            "passed",
            f"trusted record by {best.get('runner_id')} at {best.get('finished_at')}",
        )
    if result == "failed":
        return _cf_res(
            rid,
            "failed",
            f"trusted record by {best.get('runner_id')} at {best.get('finished_at')} reports failed",
        )
    return _cf_res(rid, "not-assessed", f"trusted record reports {result!r}", ["infra"])


def _cf_state(ctx: _CfCtx, comp: Dict[str, Any], rid: str) -> Dict[str, Any]:
    key = (str(comp["id"]), rid)
    if key in ctx.memo:
        return ctx.memo[key]
    ctx.memo[key] = _cf_res(rid, "not-assessed", "prerequisite cycle", ["infra"])
    ctx.memo[key] = res = _cf_compute(ctx, comp, rid)
    return res


def _cf_caps(comp: Dict[str, Any]) -> Optional[List[str]]:
    if "capabilities" not in comp:
        return None
    return _cf_str_list(comp.get("capabilities"))


def _cf_compute(ctx: _CfCtx, comp: Dict[str, Any], rid: str) -> Dict[str, Any]:
    rule = ctx.rules.get(rid)
    if rule is None:
        return _cf_res(rid, "not-assessed", "rule not in the registry", ["infra"])
    cid = str(comp["id"])
    try:
        app = _cf_applies(str(rule.get("applies_if", "true")), _cf_caps(comp))
    except ValueError as e:
        return _cf_res(rid, "not-assessed", f"applies_if not evaluable: {e}", ["infra"])
    if app is False:
        return _cf_res(
            rid, "not-applicable", f"applies_if {rule.get('applies_if')} is false"
        )
    exc = _cf_exception(ctx, rid, cid)
    if exc is not None:
        return _cf_res(
            rid,
            "exception",
            f"exception approved by {exc.get('approved_by')} until {exc.get('expires')}",
        )
    if app is None:
        return _cf_res(
            rid, "not-assessed", "capabilities not declared: applicability unknown"
        )
    for pre in rule.get("prerequisites") or []:
        ps = _cf_state(ctx, comp, pre)["state"]
        if ps not in _CF_OK:
            return _cf_res(rid, "not-assessed", f"prerequisite {pre} is {ps}")
    if rule.get("check") == "evidence":
        return _cf_evidence_state(ctx, rule, cid)
    fn = _CF_DATA_CHECKS.get(rid)
    if fn is None:
        return _cf_res(rid, "not-assessed", _CF_NO_CHECK)
    if ctx.decl.get("__infra__") and rid != "R-L0-1":
        return _cf_res(rid, "not-assessed", "conformance.yaml unreadable", ["infra"])
    try:
        state, detail = fn(ctx, comp)
    except _CfInfra as e:
        return _cf_res(rid, "not-assessed", str(e), ["infra"])
    return _cf_res(rid, state, detail)


def _cf_level_of(rule: Dict[str, Any]) -> Optional[str]:
    lv = rule.get("level")
    return lv if lv in _CF_LEVELS else None


def _cf_levels(
    ctx: _CfCtx,
    comp: Dict[str, Any],
    results: Dict[str, Dict[str, Any]],
    notes: List[str],
) -> Tuple[Optional[str], Optional[str]]:
    """(met, incomplete). Strict earning (§29.1); staging never matters."""
    caps = _cf_caps(comp)
    by_level: Dict[str, List[Dict[str, Any]]] = {lv: [] for lv in _CF_LEVELS}
    for rid, res in results.items():
        lv = _cf_level_of(ctx.rules[rid])
        if lv and res["state"] != "deprecated":  # §11.3: reported, never gating
            by_level[lv].append(res)
    l4_ok = caps is not None and "operates-service" in caps
    if not l4_ok:
        notes.append(
            "L4 ineligible: requires has(operates-service)"
            if caps is not None
            else "L4 eligibility unknown: capabilities not declared"
        )
    met: Optional[str] = None
    for lv in _CF_LEVELS:
        if lv == "L4" and not l4_ok:
            return met, None
        rs = by_level[lv]
        if not rs:
            return met, None  # nothing evaluated at this level (pinned edition)
        if all(r["state"] in _CF_OK for r in rs):
            met = lv
            continue
        if not any(r["state"] == "failed" for r in rs):
            return met, lv
        return met, None
    return met, None


def evaluate(
    root: Path, method: Dict[str, Any], target: Optional[int] = None
) -> Dict[str, Any]:
    """Evaluate the project at `root` against the rule registry `method`
    (standard.json#method). Data-only. See the module docstring."""
    root = Path(root)
    ctx = _CfCtx(root, method)
    method_ed = int(method.get("edition") or 40)

    pinned: Optional[int] = None
    svp = root / ".meshkore" / "STANDARD_VERSION"
    if svp.is_file():
        raw = svp.read_bytes().decode("utf-8", "replace").strip()
        if re.fullmatch(r"\d+", raw):
            pinned = int(raw)
    unsupported = pinned is None or pinned < _CF_MIN_EDITION
    if unsupported:
        ctx.errors.append(
            f"unsupported: pinned edition {pinned if pinned is not None else 'missing'} (< {_CF_MIN_EDITION}); "
            "only the layout rule is reported"
        )
    decl_std = ctx.decl.get("standard")
    if decl_std is not None and pinned is not None and decl_std != pinned:
        ctx.errors.append(
            f"conformance.yaml standard {decl_std} differs from STANDARD_VERSION {pinned}"
        )

    if target is not None:
        evaluated_as = int(target)
        if evaluated_as > method_ed:
            ctx.errors.append(
                f"target {evaluated_as} is newer than this registry (edition {method_ed})"
            )
            evaluated_as = method_ed
    else:
        evaluated_as = pinned if pinned is not None else method_ed
        if evaluated_as > method_ed:
            ctx.errors.append(
                f"pinned edition {evaluated_as} is newer than this registry (edition {method_ed})"
            )
            evaluated_as = method_ed
    preview = target is not None and (pinned is None or evaluated_as > pinned)

    def selected(r: Dict[str, Any]) -> bool:
        if r["id"] == "R-L0-1":
            return True
        if unsupported:
            return False
        return int(r.get("since") or 0) <= evaluated_as

    rules = [
        r
        for r in method.get("rules", [])
        if isinstance(r, dict) and r.get("id") and selected(r)
    ]
    out: Dict[str, Any] = {
        "edition": pinned,
        "evaluated_as": evaluated_as,
        "preview": preview,
        "unsupported": unsupported,
        "evaluator": CONFORM_EVALUATOR_VERSION,
        "components": [],
        "admission": [],
        "errors": ctx.errors,
    }
    known_caps = set(method.get("capabilities") or [])
    for comp in ctx.components():
        cid = str(comp["id"])
        caps = _cf_caps(comp)
        for c in caps or []:
            if known_caps and c not in known_caps:
                ctx.errors.append(f"component {cid}: unknown capability {c!r}")
        results: Dict[str, Dict[str, Any]] = {}
        for r in rules:
            dep = r.get("deprecated")
            if dep is not None and int(dep) <= evaluated_as:
                results[r["id"]] = _cf_res(
                    r["id"],
                    "deprecated",
                    str(r.get("deprecation_note") or f"deprecated at edition {dep}"),
                )
                continue
            res = dict(_cf_state(ctx, comp, r["id"]))
            res["modifiers"] = list(res["modifiers"]) + (["preview"] if preview else [])
            if r.get("kind") == "admission":
                req = r.get("required_from")
                enforced = req is not None and int(req) <= evaluated_as
                verdict = (
                    "ok"
                    if res["state"] in _CF_OK
                    else ("deny" if enforced else "would-deny")
                )
                out["admission"].append(
                    {
                        "rule": r["id"],
                        "component": cid,
                        "state": res["state"],
                        "verdict": verdict,
                        "modifiers": res["modifiers"],
                        "detail": res["detail"],
                    }
                )
            else:
                results[r["id"]] = res
        notes: List[str] = []
        met, incomplete = _cf_levels(ctx, comp, results, notes)
        claimed = comp.get("target")
        claimed = str(claimed) if claimed in _CF_LEVELS else None
        if claimed and (
            met is None or _CF_LEVELS.index(claimed) > _CF_LEVELS.index(met)
        ):
            notes.append(f"claims {claimed} but meets {met or 'nothing'} (HR-18)")
        out["components"].append(
            {
                "id": cid,
                "claimed": claimed,
                "met": met,
                "incomplete": incomplete,
                "capabilities": caps or [],
                "unknown_capabilities": caps is None,
                "notes": notes,
                "results": list(results.values()),
            }
        )
    return out


def public_projection(result: Dict[str, Any]) -> Dict[str, Any]:
    """§29.5 public/conformance.json: component ids, levels, rule ids and
    states. No paths, commands, details, capabilities or exception texts."""
    return {
        "edition": result.get("edition"),
        "evaluated_as": result.get("evaluated_as"),
        "preview": bool(result.get("preview")),
        "components": [
            {
                "id": c.get("id"),
                "claimed": c.get("claimed"),
                "met": c.get("met"),
                "incomplete": c.get("incomplete"),
                "results": [
                    {"rule": r.get("rule"), "state": r.get("state")}
                    for r in c.get("results", [])
                ],
            }
            for c in result.get("components", [])
        ],
        "admission": [
            {
                "rule": a.get("rule"),
                "component": a.get("component"),
                "state": a.get("state"),
                "verdict": a.get("verdict"),
            }
            for a in result.get("admission", [])
        ],
    }


def load_method(path_or_text: Any) -> Dict[str, Any]:
    """The `method` object from a standard.json given as a dict, its JSON
    text (e.g. fetched by the caller from the canonical URL — this module
    never fetches), or a local path. Accepts the whole standard.json or the
    bare method object."""
    if isinstance(path_or_text, dict):
        data = path_or_text
    else:
        s = str(path_or_text)
        data = json.loads(
            s if s.lstrip().startswith("{") else Path(s).read_text(encoding="utf-8")
        )
    method = data.get("method", data)
    if not isinstance(method, dict) or not isinstance(method.get("rules"), list):
        raise ValueError("not a MeshKore standard.json: no method.rules[]")
    return method


def _cf_default_standard() -> Optional[Path]:
    here = Path(__file__).resolve().parent
    for cand in (
        here / "standard.json",
        here.parent / "api" / "edge" / "src" / "standard" / "standard.json",
    ):
        if cand.is_file():
            return cand
    return None


def _cf_main(argv: List[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        prog="meshkore conform", description="Data-only MeshKore conformance evaluator."
    )
    ap.add_argument("root", help="project root (the folder that holds .meshkore/)")
    ap.add_argument(
        "--standard", help="path to standard.json (default: the copy beside the daemon)"
    )
    ap.add_argument(
        "--target", type=int, help="evaluate as this edition (a preview, never a level)"
    )
    ap.add_argument("--json", action="store_true", help="print the full result as JSON")
    ap.add_argument(
        "--public", action="store_true", help="print only the public projection (JSON)"
    )
    a = ap.parse_args(argv)
    std = Path(a.standard) if a.standard else _cf_default_standard()
    if std is None:
        print(
            "conform: no standard.json found; pass --standard <path>", file=sys.stderr
        )
        return 2
    res = evaluate(Path(a.root), load_method(std), a.target)
    if a.json or a.public:
        print(
            json.dumps(
                public_projection(res) if a.public else res,
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    head = f"edition {res['edition']} · evaluated as {res['evaluated_as']}" + (
        " · PREVIEW" if res["preview"] else ""
    )
    print(head)
    print(f"{'component':<24} {'claimed':<8} {'met':<8} incomplete")
    for c in res["components"]:
        print(
            f"{c['id']:<24} {c['claimed'] or '-':<8} {c['met'] or '-':<8} {c['incomplete'] or ''}"
        )
    denies = [a for a in res["admission"] if a["verdict"] != "ok"]
    for d in denies:
        print(
            f"admission {d['rule']} · {d['component']}: {d['verdict']} ({d['state']})"
        )
    for e in res["errors"]:
        print(f"! {e}")
    return 0


if __name__ == "__main__":
    sys.exit(_cf_main(sys.argv[1:]))
