"""Endpoint warranty — every route the daemon dispatches is (a) acknowledged
and (b) provably wired.

This is the safety net that makes the daemon-architecture-v2 route split
(routes.py → routes_get.py / routes_post.py) trustworthy, and a standing
guard against silent 404 regressions as new endpoints ship.

Three layers:

1. **Static extraction** — parse the three dispatch files (routes_get.py,
   routes_post.py, routes.py) and collect EVERY route pattern: exact
   matches (``p == "/x"``) and prefix/suffix matches
   (``p.startswith`` / ``p.endswith``). This is the source of truth.

2. **Completeness guard** (`test_no_unacknowledged_routes` /
   `test_no_stale_acknowledgements`) — the set of patterns each EXERCISE
   entry declares it covers, plus the GUARD_ONLY set, must EQUAL the
   statically-extracted set. Add a route to the daemon without covering
   it here → red. Delete a route and forget to drop its test → red.

3. **Live exercise** (`test_route_wired`) — spin up a real daemon and hit
   each route with a concrete request, asserting it is NOT the no-handler
   fall-through (``404 {"error": "not found"}``). A resource-missing 404
   (e.g. ``{"error": "unknown run"}``) still proves the handler ran.

GUARD_ONLY holds the two routes that are unsafe to invoke live:
``/shutdown`` (would stop the test daemon — we prove its own auth gate
instead) and ``/self-update`` (would fetch + swap the bundle over the
network). Both are still required to exist in source by the guard.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Set, Tuple

import pytest

from conftest import Daemon

DAEMON_DIR = Path(__file__).resolve().parents[1]
ROUTE_FILES = ["routes_get.py", "routes_post.py", "routes.py"]

Pattern = Tuple[str, str]  # (kind, literal) — kind ∈ {"==","startswith","endswith"}


def _extract_routes(path: Path) -> Set[Pattern]:
    """Every route literal compared against the local var ``p`` in one file."""
    tree = ast.parse(path.read_text())
    out: Set[Pattern] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            parts = [node.left, *node.comparators]
            names = {p.id for p in parts if isinstance(p, ast.Name)}
            if "p" in names:
                for c in parts:
                    if isinstance(c, ast.Constant) and isinstance(c.value, str):
                        out.add(("==", c.value))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            tgt = node.func.value
            if (
                isinstance(tgt, ast.Name)
                and tgt.id == "p"
                and node.func.attr in ("startswith", "endswith")
            ):
                for a in node.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        out.add((node.func.attr, a.value))
    return out


def _all_source_routes() -> Set[Pattern]:
    routes: Set[Pattern] = set()
    for fn in ROUTE_FILES:
        routes |= _extract_routes(DAEMON_DIR / fn)
    return routes


ALL_SOURCE_ROUTES = _all_source_routes()


# ── Live exercise table ──────────────────────────────────────────────────
# Each entry: (method, path, send_auth, covers). `covers` is the set of
# source patterns this single request proves wired — one request can cover
# a startswith prefix AND an endswith suffix (e.g. POST /agent-types/x/pause
# satisfies both ("startswith","/agent-types/") and ("endswith","/pause")).
EXERCISE = [
    # ── GET, exact ──
    ("GET", "/health", False, {("==", "/health")}),
    ("GET", "/state", False, {("==", "/state")}),
    ("GET", "/info", False, {("==", "/info")}),
    ("GET", "/agents", False, {("==", "/agents")}),
    ("GET", "/clients", False, {("==", "/clients")}),
    ("GET", "/config/providers", True, {("==", "/config/providers")}),
    ("POST", "/config/providers", True, {("==", "/config/providers")}),
    ("GET", "/storage/usage", False, {("==", "/storage/usage")}),
    ("GET", "/chat/snapshot", True, {("==", "/chat/snapshot")}),
    ("GET", "/chat/convs", True, {("==", "/chat/convs")}),
    ("GET", "/chat/archives", True, {("==", "/chat/archives")}),
    ("GET", "/runs", True, {("==", "/runs")}),
    ("GET", "/quota", True, {("==", "/quota")}),
    ("GET", "/roadmap/live", False, {("==", "/roadmap/live")}),
    ("GET", "/credentials", True, {("==", "/credentials")}),
    ("GET", "/log", True, {("==", "/log")}),
    ("GET", "/context", True, {("==", "/context")}),
    ("GET", "/knowledge", True, {("==", "/knowledge")}),
    ("GET", "/links", True, {("==", "/links")}),
    ("GET", "/workflows", True, {("==", "/workflows")}),
    ("GET", "/protocols", True, {("==", "/protocols")}),
    ("GET", "/cron/list", True, {("==", "/cron/list")}),
    # ── Standard §20 (v19) — file snapshots (DAH1) ──
    # GET list on an empty tree → 200 {buckets: []}; GET of an unknown bucket
    # → 404 {"error": "unknown snapshot bucket"} — a resource-404, not the
    # unknown-route fall-through, so it proves the handler ran.
    ("GET", "/snapshots", True, {("==", "/snapshots")}),
    ("GET", "/snapshots/__probe__", True, {("startswith", "/snapshots/")}),
    # ── Standard v40 §29 / §36.4 — conformance + approvals ──
    # /conformance answers 200, or 503 conform-/standard-unavailable on a
    # build or machine without the evaluator or the standard: never the
    # fall-through. /approvals lists records (200 {approvals: []}).
    ("GET", "/conformance", True, {("==", "/conformance")}),
    ("GET", "/approvals", True, {("==", "/approvals")}),
    ("GET", "/debug/tail", True, {("==", "/debug/tail")}),
    ("GET", "/reload", True, {("==", "/reload")}),
    ("GET", "/auth/challenge?nonce=probe", False, {("==", "/auth/challenge")}),
    # ── GET, prefix / suffix ──
    ("GET", "/state/cluster", True, {("startswith", "/state/")}),
    ("GET", "/docs/INDEX.md", True, {("startswith", "/docs/")}),
    ("GET", "/modules/daemon/README.md", True, {("startswith", "/modules/")}),
    ("GET", "/tasks/T1.md", True, {("startswith", "/tasks/")}),
    ("GET", "/log/2099-01-01.md", True, {("startswith", "/log/")}),
    ("GET", "/context/overview.md", True, {("startswith", "/context/")}),
    ("GET", "/knowledge/overview", True, {("startswith", "/knowledge/")}),
    (
        "GET",
        "/initiative/alpha/activity",
        True,
        {("startswith", "/initiative/"), ("endswith", "/activity")},
    ),
    ("GET", "/runs/__probe__", True, {("startswith", "/runs/")}),
    ("GET", "/initiative/walls", True, {("==", "/initiative/walls")}),
    ("GET", "/credentials/portal-token", True, {("startswith", "/credentials/")}),
    ("GET", "/chat/conv/general/meta", True, {("startswith", "/chat/conv/")}),
    ("GET", "/chat/uploads/2099-01-01/x.png", True, {("startswith", "/chat/uploads/")}),
    # /verify/shot with no ?path → 400 (proves wired without serving a file)
    ("GET", "/verify/shot", True, {("==", "/verify/shot")}),
    ("GET", "/links/__probe__", True, {("startswith", "/links/")}),
    # ── jobs-and-links (JL-1 jobs / JL-4 bookmarks) ──
    # GET /jobs on an empty registry → 200 {jobs: []}; GET of an unknown id →
    # 404 {"error": "unknown job"} (a resource-404, not the fall-through).
    ("GET", "/jobs", True, {("==", "/jobs")}),
    ("GET", "/jobs/__probe__", True, {("startswith", "/jobs/")}),
    ("GET", "/links/bookmarks", True, {("startswith", "/links/bookmarks")}),
    ("GET", "/workflows/__probe__", True, {("startswith", "/workflows/")}),
    ("GET", "/protocols/__probe__", True, {("startswith", "/protocols/")}),
    # ── POST, exact (auth → reaches the route table past the global gate) ──
    ("POST", "/chat/dispatch", True, {("==", "/chat/dispatch")}),
    ("POST", "/chat/cancel", True, {("==", "/chat/cancel")}),
    ("POST", "/chat/delegate", True, {("==", "/chat/delegate")}),
    ("POST", "/chat/amend", True, {("==", "/chat/amend")}),
    ("POST", "/chat/progress", True, {("==", "/chat/progress")}),
    ("POST", "/chat/archive", True, {("==", "/chat/archive")}),
    ("POST", "/chat/unarchive", True, {("==", "/chat/unarchive")}),
    ("POST", "/debug/log", True, {("==", "/debug/log")}),
    ("POST", "/messages", True, {("==", "/messages")}),
    ("POST", "/runs", True, {("==", "/runs")}),
    ("POST", "/tasks", True, {("==", "/tasks")}),
    ("POST", "/agents", True, {("==", "/agents")}),
    ("POST", "/workers", True, {("==", "/workers")}),
    ("POST", "/version/next", True, {("==", "/version/next")}),
    ("POST", "/initiative/reorder", True, {("==", "/initiative/reorder")}),
    # /verify with no spec.url → 400 (proves wired without launching a browser)
    ("POST", "/verify", True, {("==", "/verify")}),
    # /fs/pick-folder with no prompt → 400 (proves wired without opening a dialog)
    ("POST", "/fs/pick-folder", True, {("==", "/fs/pick-folder")}),
    # CCA1 — finish with no code → 400 (no CLI started); cancel/forget are
    # no-ops on a clean machine; status reads only.
    (
        "POST",
        "/clients/claude-code/login/finish",
        True,
        {("==", "/clients/claude-code/login/finish")},
    ),
    (
        "POST",
        "/clients/claude-code/login/cancel",
        True,
        {("==", "/clients/claude-code/login/cancel")},
    ),
    # ── POST, prefix / suffix ──
    (
        "POST",
        "/agent-types/custom/pause",
        True,
        {("startswith", "/agent-types/"), ("endswith", "/pause")},
    ),
    ("POST", "/agent-types/custom/unpause", True, {("endswith", "/unpause")}),
    ("POST", "/quota/claude-code/auto/pause", True, {("startswith", "/quota/")}),
    (
        "POST",
        "/tasks/T1/transition",
        True,
        {("endswith", "/transition")},
    ),
    ("POST", "/tasks/T1/dispatch", True, {("endswith", "/dispatch")}),
    ("POST", "/tasks/T1/cancel", True, {("endswith", "/cancel")}),
    (
        "POST",
        "/cron/__probe__/trigger",
        True,
        {("startswith", "/cron/"), ("endswith", "/trigger")},
    ),
    ("POST", "/chat/conv/general/queue", True, {("startswith", "/chat/conv/")}),
    # ENG1 — no client → 400 (proves wired without pinning anything)
    (
        "POST",
        "/chat/conv/general/engine",
        True,
        {("startswith", "/chat/conv/"), ("endswith", "/engine")},
    ),
    ("POST", "/runs/__probe__/cancel", True, {("startswith", "/runs/")}),
    ("POST", "/links/__probe__", True, {("startswith", "/links/")}),
    # POST /jobs {} → 400 (`command` required); stop/restart/start of an
    # unknown id → 404; DELETE of an unknown id → 404. All prove "wired".
    ("POST", "/jobs", True, {("==", "/jobs")}),
    (
        "POST",
        "/jobs/__probe__/stop",
        True,
        {("startswith", "/jobs/"), ("endswith", "/stop")},
    ),
    ("POST", "/jobs/__probe__/restart", True, {("endswith", "/restart")}),
    ("POST", "/jobs/__probe__/start", True, {("endswith", "/start")}),
    ("DELETE", "/jobs/__probe__", True, {("startswith", "/jobs/")}),
    ("POST", "/links/bookmarks/__probe__", True, {("startswith", "/links/bookmarks")}),
    (
        "DELETE",
        "/links/bookmarks/__probe__",
        True,
        {("startswith", "/links/bookmarks")},
    ),
    ("POST", "/admission/__probe__", True, {("startswith", "/admission/")}),
    ("POST", "/credentials/probecred", True, {("startswith", "/credentials/")}),
    # §20 create with no `paths` → 400, and DELETE of an unknown bucket → 404.
    ("POST", "/snapshots", True, {("==", "/snapshots")}),
    ("DELETE", "/snapshots/__probe__", True, {("startswith", "/snapshots/")}),
    # v40 — POST /approvals {} → 400 approver_principal required (wired).
    ("POST", "/approvals", True, {("==", "/approvals")}),
    # v40 §38 — POST /team/optional {} → 200 {available: [...]} (no write).
    ("POST", "/team/optional", True, {("==", "/team/optional")}),
    # ── DC-5 (daemon-centralized) — global /projects API ──
    # GET no-auth (boot discovery); POST {} → 400 path-required; DELETE of an
    # unknown id → 404 unknown-project. All prove "wired" (none is the
    # unknown-route fall-through).
    ("GET", "/projects", False, {("==", "/projects")}),
    ("POST", "/projects", True, {("==", "/projects")}),
    ("DELETE", "/projects/__probe__", True, {("startswith", "/projects/")}),
    # ── master-copilot (CPL-2) — machine remote-control token ──
    # GET is portal-gated → returns 200 {token} (test boot mints one) or 404
    # remote_token_absent; DELETE returns 200 {deleted}; rotate returns 200
    # {token}. None is the no-handler fall-through. GET ordered before DELETE so
    # the shared per-test daemon still has a token when GET runs.
    ("GET", "/remote/token", True, {("==", "/remote/token")}),
    ("POST", "/remote/token/rotate", True, {("==", "/remote/token/rotate")}),
    ("DELETE", "/remote/token", True, {("==", "/remote/token")}),
    # ── ORC2 (orchestrator-that-plans) — the execution queue ──
    # GET is public (same class as /state); POST {} → 400 (initiatives must
    # be a list). Both prove wired.
    ("GET", "/roadmap/queue", False, {("==", "/roadmap/queue")}),
    ("POST", "/roadmap/queue", True, {("==", "/roadmap/queue")}),
    # RUN-1 — stage the queue + start the Orchestrator. POST {} on the test
    # cluster (nothing active/next) → 409 "nothing to run": wired, no spawn.
    ("POST", "/roadmap/run", True, {("==", "/roadmap/run")}),
    # ── agent-team (ATM9/ATM5) — /team surface ──
    # GET no-auth (read-only, like /agents); GET /team/<id> unknown → 404
    # resource (not the no-handler fall-through). POST /team {} → 400 (model
    # mandatory); POST /team/draft {} → 400 (raw_text required); PATCH/DELETE
    # of an unknown id → 404 resource. All prove "wired".
    ("GET", "/team", False, {("==", "/team")}),
    ("GET", "/team/__probe__", False, {("startswith", "/team/")}),
    ("POST", "/team", True, {("==", "/team")}),
    ("POST", "/team/draft", True, {("==", "/team/draft")}),
    ("PATCH", "/team/__probe__", True, {("startswith", "/team/")}),
    ("DELETE", "/team/__probe__", True, {("startswith", "/team/")}),
    # ── team-external-gateway (TEG-1/2/4) ──
    # POST ask is gated by the MEMBER token (not portal) → no-auth probe hits
    # its own 401 (proves wired). Rotate is portal-gated → unknown member 404
    # resource. Requests poll: no bearer → 401. Card: unknown member → 404
    # resource ({"error": "unknown team member …"}, not the fall-through).
    ("POST", "/team/__probe__/ask", False, {("endswith", "/ask")}),
    (
        "POST",
        "/team/__probe__/token/rotate",
        True,
        {("endswith", "/token/rotate")},
    ),
    # TMR3 — duplicate a member card; unknown id → 404 resource (wired).
    ("POST", "/team/__probe__/duplicate", True, {("endswith", "/duplicate")}),
    ("GET", "/team/requests/__probe__", False, {("startswith", "/team/requests/")}),
    (
        "GET",
        "/team/__probe__/.well-known/agent.json",
        False,
        {("endswith", "/.well-known/agent.json")},
    ),
]

# Routes that exist in source but must NOT be invoked live (destructive).
# Still required to be present by the completeness guard.
GUARD_ONLY = {
    ("==", "/shutdown"): "would stop the test daemon — auth gate proven separately",
    ("==", "/self-update"): "would fetch + swap the bundle over the network",
    (
        "==",
        "/auth/local-token",
    ): "origin-gated local auto-unlock — exercised in test_local_token.py",
    (
        "==",
        "/clients/claude-code/login/start",
    ): "starts the real Claude Code sign-in — test_claudeauth.py",
    (
        "==",
        "/clients/claude-code/auth/forget",
    ): "would drop the machine's stored token — test_claudeauth.py",
    (
        "==",
        "/clients/claude-code/auth",
    ): "runs the real `claude auth status` — test_claudeauth.py",
}

_EXERCISED = set().union(*(c for _, _, _, c in EXERCISE)) if EXERCISE else set()
_COVERED = _EXERCISED | set(GUARD_ONLY)


# ── Layer 2: completeness guard ─────────────────────────────────────────


def test_no_unacknowledged_routes() -> None:
    """Every route the daemon dispatches must be covered here. A new
    ``p == "/foo"`` in routes_*.py with no EXERCISE/GUARD_ONLY entry → red."""
    missing = ALL_SOURCE_ROUTES - _COVERED
    assert not missing, (
        "These routes exist in source but are not exercised or guard-listed in "
        f"test_route_coverage.py: {sorted(missing)}"
    )


def test_no_stale_acknowledgements() -> None:
    """Every covered pattern must still exist in source — delete a route,
    and its now-orphaned test entry trips this."""
    stale = _COVERED - ALL_SOURCE_ROUTES
    assert not stale, (
        "These patterns are covered in test_route_coverage.py but no longer "
        f"exist in source: {sorted(stale)}"
    )


# ── Layer 3: live exercise ──────────────────────────────────────────────


def _is_no_handler(r) -> bool:
    """True only for the dispatch fall-through ``404 {"error":"unknown route"}``.
    A resource-missing 404 (unknown run / protocol / credential / missing file,
    all ``{"error":"not found"}``) is NOT a no-handler — the route ran, it just
    had nothing to return. The two were disambiguated in the route split so this
    test can tell "route absent" from "resource absent"."""
    if r.status_code != 404:
        return False
    try:
        return r.json().get("error") == "unknown route"
    except Exception:
        return False


# Force a fresh connection per request: some handlers reject early (e.g. a
# 400 before reading the JSON body), leaving the body undrained — on a reused
# keep-alive socket that would misframe the NEXT request. The cockpit always
# sends bodies its handlers read, so this only bites synthetic probes.
_NO_KEEPALIVE = {"Connection": "close"}


@pytest.mark.parametrize(
    "method,path",
    [(m, p) for (m, p, _a, _c) in EXERCISE],
    ids=[f"{m} {p}" for (m, p, _a, _c) in EXERCISE],
)
def test_route_wired(daemon: Daemon, method: str, path: str) -> None:
    """Each route dispatches to a handler (not the no-handler fall-through)."""
    send_auth = next(a for (m, p, a, _c) in EXERCISE if m == method and p == path)
    headers = {**_NO_KEEPALIVE, **(daemon.auth if send_auth else {})}
    body = {} if method == "POST" else None
    r = daemon.client.request(
        method, daemon.base + path, headers=headers, json=body, timeout=10.0
    )
    assert not _is_no_handler(r), (
        f"{method} {path} hit the no-handler fall-through (404 not found) — "
        "the route is not wired"
    )


def test_shutdown_route_is_gated_not_invoked(daemon: Daemon) -> None:
    """/shutdown is matched before the global POST auth gate, so an
    unauthenticated POST proves the route exists (its own auth check fires →
    401) WITHOUT actually stopping the daemon."""
    r = daemon.client.post(
        daemon.base + "/shutdown", headers=_NO_KEEPALIVE, json={}, timeout=10.0
    )
    assert r.status_code == 401, (
        f"expected 401 from unauth /shutdown, got {r.status_code}"
    )
    # The route exists (its own auth gate fired) without reaching shutdown
    # logic — the daemon process must still be alive and answering.
    assert daemon.proc.poll() is None, "daemon exited after unauth /shutdown probe"
    assert daemon.get("/health").status_code == 200
