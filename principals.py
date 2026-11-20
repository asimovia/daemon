"""principals.py — Standard v40 §29.4 principals + §36.4/§38 approvals.

Two halves of one rule (§38 I-1): an independent approval is bound to an
authenticated principal, and the approver can never be the author of a
commit in the digest it approves.

**Author principal.** When `chat_delegate` hands a brief to a member, the
daemon records `author_principal = "<member>@<child conv>"` on the request
and on the child's conv meta. That per-member session — not a commit
trailer, which any agent can type — is who produced the change. When the
member's ⟦report⟧ names commits (`commits: [sha, …]`, or the older single
`commit`), each sha is bound to that principal in an append-only ledger:

    .meshkore/.runtime/principals.jsonl   {"sha","principal","conv","at"}

Runtime state, gitignored: it is what THIS machine's daemon witnessed.

**Approvals.** `POST /approvals {change_digest, scope, approver_principal}`
resolves the digest (a sha list, or `"<base>..<head>"` through a read-only
`git rev-list`), looks every commit up in the ledger and refuses with
`409 self-approval` when the approver is bound to any of them. Otherwise it
writes the approval record to `.meshkore/approvals/<id>.json` — committed
project data, the file the evaluator's R-REV-3 reads — and returns 201.
Commits nobody is bound to are allowed but reported as `unbound_commits`:
the daemon says what it could not check instead of pretending it did.

Mixin on the Daemon: needs `self.paths` (`root`, `runtime`), the conv-meta
accessors (`_conv_meta_load`, `_conv_meta_write_all`, `_delegation_lock`)
and, optionally, `self.hub`.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fsatomic import atomic_write_json
from utils import _iso_now, _log

PRINCIPALS_LEDGER = "principals.jsonl"
APPROVALS_DIRNAME = "approvals"
MAX_DIGEST_COMMITS = 2000
MAX_SCOPE_PATHS = 500

_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_REV_RE = re.compile(r"^[A-Za-z0-9._/~^@{}-]{1,200}$")


def author_principal(member: str, conv: str) -> str:
    """The §29.4 author principal of a member session."""
    return f"{member}@{conv}"


def report_commits(report: Optional[Dict[str, Any]]) -> List[str]:
    """Every sha a ⟦report⟧ names: `commits: [...]` plus the legacy single
    `commit`. Lower-cased, de-duplicated, order kept; non-shas dropped."""
    r = report or {}
    raw: List[Any] = []
    if isinstance(r.get("commits"), list):
        raw.extend(r["commits"])
    elif isinstance(r.get("commits"), str):
        raw.append(r["commits"])
    if r.get("commit"):
        raw.append(r["commit"])
    out: List[str] = []
    for x in raw:
        s = str(x or "").strip().lower()
        if _SHA_RE.match(s) and s not in out:
            out.append(s)
    return out


def _same_commit(a: str, b: str) -> bool:
    """Full and abbreviated spellings of one sha match each other."""
    return a.startswith(b) or b.startswith(a)


class PrincipalsMixin:
    # ── paths ──────────────────────────────────────────────────────────
    def _principals_ledger_path(self) -> Path:
        return self.paths.runtime / PRINCIPALS_LEDGER

    def _approvals_dir(self) -> Path:
        meshkore = getattr(self.paths, "meshkore", None) or (
            self.paths.root / ".meshkore"
        )
        return Path(meshkore) / APPROVALS_DIRNAME

    # ── git (read-only) ────────────────────────────────────────────────
    def _git_ro(self, *args: str) -> Optional[str]:
        """Run a read-only git query in the project root; None on failure.
        Never runs project code: rev-parse / rev-list only."""
        try:
            out = subprocess.run(
                ["git", "-C", str(self.paths.root), *args],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        return out.stdout

    def _full_sha(self, sha: str) -> str:
        """Expand an abbreviated sha when the project is a git repo that
        knows it; otherwise keep it as given."""
        got = self._git_ro("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
        full = (got or "").strip().lower()
        return full if _SHA_RE.match(full) else sha

    # ── author principal (recorded at delegation) ──────────────────────
    def _record_author_principal(self, conv: str, principal: str) -> None:
        """Stamp `author_principal` on the child conv meta. Same lock and
        writer the delegation ledger uses, so it never races a brief."""
        try:
            with self._delegation_lock():
                self._conv_meta_cache = None
                all_meta = self._conv_meta_load() or {}
                entry = dict(all_meta.get(conv) or {})
                if entry.get("author_principal") == principal:
                    return
                entry["author_principal"] = principal
                all_meta[conv] = entry
                self._conv_meta_write_all(all_meta, conv)
        except Exception as e:  # noqa: BLE001 — never fail a delegation over it
            _log(f"principals: could not record author principal on {conv}: {e}")

    def _conv_author_principal(self, conv: str) -> str:
        """The principal a conv's commits belong to: the one recorded at
        delegation, else `<member>@<conv>` for a conv bound to a member."""
        try:
            meta = (self._conv_meta_load() or {}).get(conv) or {}
        except Exception:  # noqa: BLE001
            return ""
        p = str(meta.get("author_principal") or "").strip()
        if p:
            return p
        member = str(meta.get("member") or "").strip()
        return author_principal(member, conv) if member else ""

    # ── the ledger ─────────────────────────────────────────────────────
    def _principal_bindings(self) -> List[Dict[str, Any]]:
        p = self._principals_ledger_path()
        out: List[Dict[str, Any]] = []
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            return out
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("sha") and row.get("principal"):
                out.append(row)
        return out

    def _principals_for(
        self, sha: str, bindings: Optional[List[Dict[str, Any]]] = None
    ) -> List[str]:
        rows = self._principal_bindings() if bindings is None else bindings
        found: List[str] = []
        for r in rows:
            if _same_commit(str(r["sha"]).lower(), sha.lower()):
                p = str(r["principal"])
                if p not in found:
                    found.append(p)
        return found

    def _principal_bind_report(
        self, conv: str, report: Optional[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Bind every commit the report names to the conv's principal.
        Append-only; a sha already bound to the same principal is skipped.
        Returns the rows written."""
        shas = report_commits(report)
        if not shas:
            return []
        principal = self._conv_author_principal(conv)
        if not principal:
            _log(
                f"principals: {conv} reported {len(shas)} commit(s) but has no "
                "author principal — not bound"
            )
            return []
        existing = self._principal_bindings()
        rows: List[Dict[str, Any]] = []
        for sha in shas:
            full = self._full_sha(sha)
            if principal in self._principals_for(full, existing):
                continue
            rows.append(
                {"sha": full, "principal": principal, "conv": conv, "at": _iso_now()}
            )
        if not rows:
            return []
        p = self._principals_ledger_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r, sort_keys=True) + "\n")
        except OSError as e:
            _log(f"principals: ledger append failed: {e}")
            return []
        _log(f"principals: bound {len(rows)} commit(s) to {principal}")
        return rows

    # ── approvals ──────────────────────────────────────────────────────
    def _resolve_change_digest(self, raw: Any) -> Tuple[Optional[List[str]], str]:
        """`[sha, …]` or `"<base>..<head>"` → (full shas, error)."""
        if isinstance(raw, list):
            shas: List[str] = []
            for x in raw:
                s = str(x or "").strip().lower()
                if not _SHA_RE.match(s):
                    return None, f"not a commit sha: {str(x)[:80]!r}"
                full = self._full_sha(s)
                if full not in shas:
                    shas.append(full)
            if not shas:
                return None, "change_digest is empty"
            return shas[:MAX_DIGEST_COMMITS], ""
        if isinstance(raw, str) and ".." in raw:
            if "..." in raw:
                return None, "use a two-dot range <base>..<head>"
            base, _, head = raw.strip().partition("..")
            if not (_REV_RE.match(base) and _REV_RE.match(head)):
                return None, "range ends must be plain revisions"
            if base.startswith("-") or head.startswith("-"):
                return None, "range ends must be plain revisions"
            out = self._git_ro("rev-list", f"{base}..{head}", "--")
            if out is None:
                return None, f"git could not resolve {raw!r} in the project root"
            shas = [s.strip().lower() for s in out.splitlines() if s.strip()]
            if not shas:
                return None, f"{raw!r} contains no commits"
            return shas[:MAX_DIGEST_COMMITS], ""
        if isinstance(raw, str) and _SHA_RE.match(raw.strip().lower()):
            return [self._full_sha(raw.strip().lower())], ""
        return None, 'change_digest must be a list of shas or "<base>..<head>"'

    @staticmethod
    def _clean_scope(raw: Any) -> Tuple[Optional[List[str]], str]:
        if not isinstance(raw, list) or not raw:
            return None, "scope must be a non-empty list of repo-relative paths"
        out: List[str] = []
        for x in raw[:MAX_SCOPE_PATHS]:
            s = str(x or "").strip().replace("\\", "/")
            if not s or s.startswith("/") or ".." in s.split("/"):
                return None, f"scope path must be repo-relative: {str(x)[:80]!r}"
            if s not in out:
                out.append(s)
        return out, ""

    def approval_create(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """`POST /approvals` — see the module docstring."""
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        approver = str(body.get("approver_principal") or "").strip()
        if not approver:
            return 400, {"error": "approver_principal required"}
        shas, err = self._resolve_change_digest(body.get("change_digest"))
        if shas is None:
            return 400, {"error": "bad-change-digest", "detail": err}
        scope, err = self._clean_scope(body.get("scope"))
        if scope is None:
            return 400, {"error": "bad-scope", "detail": err}

        bindings = self._principal_bindings()
        authors: List[str] = []
        unbound: List[str] = []
        authored_by_approver: List[str] = []
        for sha in shas:
            ps = self._principals_for(sha, bindings)
            if not ps:
                unbound.append(sha)
            if approver in ps:
                authored_by_approver.append(sha)
            for p in ps:
                if p not in authors:
                    authors.append(p)
        if authored_by_approver:
            return 409, {
                "error": "self-approval",
                "approver_principal": approver,
                "authored_commits": authored_by_approver,
                "hint": (
                    "the approver authored a commit in this digest (§38 I-1). "
                    "Approval must come from a different principal — a fresh "
                    "reviewer session or the owner."
                ),
            }

        now = datetime.now(timezone.utc)
        aid = f"ap-{now.strftime('%Y%m%d')}-{secrets.token_hex(3)}"
        record = {
            "change_digest": shas,
            "scope": scope,
            "author_principals": sorted(authors),
            "approver_principal": approver,
            "at": _iso_now(),
        }
        d = self._approvals_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
            atomic_write_json(d / f"{aid}.json", record, sort_keys=True)
        except OSError as e:
            return 500, {"error": f"could not write approval: {e}"}
        rel = f".meshkore/{APPROVALS_DIRNAME}/{aid}.json"
        hub = getattr(self, "hub", None)
        if hub is not None:
            try:
                hub.broadcast(
                    {
                        "type": "approval.created",
                        "id": aid,
                        "approver_principal": approver,
                        "commits": len(shas),
                        "ts": record["at"],
                    }
                )
            except Exception:  # noqa: BLE001
                pass
        _log(f"approvals: {aid} by {approver} over {len(shas)} commit(s)")
        return 201, {
            "ok": True,
            "id": aid,
            "path": rel,
            "approval": record,
            "unbound_commits": unbound,
        }

    def approval_list(self) -> Tuple[int, Dict[str, Any]]:
        """`GET /approvals` — every record, newest first."""
        d = self._approvals_dir()
        out: List[Dict[str, Any]] = []
        try:
            files = sorted(d.glob("*.json"))
        except OSError:
            files = []
        for f in files:
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict):
                out.append({"id": f.stem, **rec})
        out.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
        return 200, {"approvals": out}
