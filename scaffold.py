"""scaffold.py — `daemon.py init`: create a new MeshKore project.

The daemon owns first-boot scaffolding so a fresh project is correct by
construction. Since Standard v43 (§46) a project is its store: the daemon
places the standard's tool at `.meshkore/tool/meshkore.py` (a pinned build:
its sha256 must be one `storesvc.ST_TOOL_PINS` accepts), runs the tool's
`init`, and writes everything else through the same tool — the `cluster`
config row, the agent preamble and operator block, the two area modules, a
starter task and the base team — then renders the root agent files with the
tool's `render`.

Where the tool comes from: `MESHKORE_TOOL_SOURCE=<path>` names a local copy
(air-gapped machines, the test suite); otherwise it is downloaded from the
standard's published URL. Either way the bytes are checked against the pins
before anything is written.

`scaffold_cluster()` refuses (ScaffoldError) a folder that already has a
`project.db`, and a `.meshkore/` that still holds an unmigrated tree
(`public/cluster.yaml`): that one needs `meshkore.py migrate`, and creating a
store next to it would block the migration.

Layout written:

    .meshkore/STANDARD_VERSION, project.db, journal.db, tool/meshkore.py
    .meshkore/{credentials (0700), timeline}/
    CLAUDE.md, AGENTS.md, GEMINI.md      (the tool's `render`)
    .gitignore                           (repo root — local state)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Optional

from constants import PORT_RANGE
from nethttp import FetchError, fetch_bytes, fetch_text
from paths import Paths
from storesvc import ST_TOOL_PINS, store_config_set, store_init, store_json
from utils import _log

# The standard edition this daemon build targets. Used only as the OFFLINE
# fallback for the preamble text; the edition a new project is born at is the
# tool's own (it writes STANDARD_VERSION).
DEFAULT_STANDARD_VERSION = 43

_PREAMBLE_URL = "https://api.meshkore.com/v1/standard/agent-instructions.md"
TOOL_URL = "https://api.meshkore.com/v1/standard/tools/meshkore.py"
_FETCH_TIMEOUT = 8


class ScaffoldError(Exception):
    """Raised when init cannot proceed (already a project, unmigrated tree,
    no usable tool)."""


def slugify_id(name: str) -> str:
    """Map a display name to a cluster/module id matching the schema
    pattern ``^[a-z0-9-]{2,40}$``. Lowercases, replaces every run of
    non-[a-z0-9] with a single ``-``, trims leading/trailing ``-``,
    clamps to 40, and guarantees ≥2 chars (falls back to ``cluster``)."""
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    s = s[:40].strip("-")
    if len(s) < 2:
        s = "cluster"
    return s


def _preferred_port(slug: str) -> int:
    """Stable hash-derived port in PORT_RANGE, recorded as
    `architect.port`: the durable seed `_pick_port` uses on a from-scratch
    assignment. The cockpit identifies a project by id, not by port."""
    lo, hi = PORT_RANGE
    span = hi - lo + 1
    h = 0
    for ch in slug:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return lo + (h % span)


def _offline() -> bool:
    """Skip the best-effort network fetches. Honours `MESHKORE_OFFLINE`
    (air-gapped first boot) and `MESHKORE_DAEMON_NO_BOOT_UPDATE` (the
    hermetic flag the test suite sets)."""
    return bool(
        os.environ.get("MESHKORE_OFFLINE")
        or os.environ.get("MESHKORE_DAEMON_NO_BOOT_UPDATE")
    )


def _fetch(url: str) -> Optional[str]:
    if _offline():
        return None
    try:
        return fetch_text(url, label="init", timeout=_FETCH_TIMEOUT)
    except FetchError as e:
        _log(f"init: fetch {url} failed ({e}) — using offline fallback")
        return None


def _tool_bytes() -> bytes:
    """The standard's tool, from `MESHKORE_TOOL_SOURCE` or the published URL,
    accepted only when its sha256 is pinned."""
    src = os.environ.get("MESHKORE_TOOL_SOURCE", "").strip()
    if src:
        try:
            data = Path(src).expanduser().read_bytes()
        except OSError as e:
            raise ScaffoldError(f"MESHKORE_TOOL_SOURCE unreadable: {e}") from e
    elif _offline():
        raise ScaffoldError(
            "offline and no MESHKORE_TOOL_SOURCE — point it at a copy of "
            f"meshkore.py ({TOOL_URL})"
        )
    else:
        try:
            data = fetch_bytes(TOOL_URL, label="init", timeout=_FETCH_TIMEOUT)
        except FetchError as e:
            raise ScaffoldError(f"could not download the project tool: {e}") from e
    sha = hashlib.sha256(data).hexdigest()
    if sha not in ST_TOOL_PINS:
        raise ScaffoldError(
            f"project tool build {sha[:12]} is not one this daemon accepts"
        )
    return data


def _fallback_preamble() -> str:
    """Minimal preamble used only when the canonical fetch fails offline. The
    instructions renderer replaces it with the canonical text on its first
    refresh tick."""
    return (
        "# MeshKore — agent instructions (canonical preamble)\n\n"
        "> This is a placeholder. The daemon replaces it with the canonical\n"
        "> preamble from <https://meshkore.com/standard> on its next refresh.\n"
        "> Until then: this project follows the MeshKore standard\n"
        "> (<https://meshkore.com/standard>). Run\n"
        "> `python3 .meshkore/tool/meshkore.py base` before substantial work.\n"
        "\n"
        "## Privacy & publication (mandatory, §44–§45, v42)\n\n"
        "1. Write records generically: the decision, the rule and the test that\n"
        "   guards it, in plain technical language.\n"
        "2. No personal data, no attribution, no saga: no names, emails, home\n"
        "   paths, machine ids or IPs; roles and placeholders instead.\n"
        "3. Secrets only in the private project repo (`.meshkore/credentials/`);\n"
        "   a record names the file, never the value.\n"
        "4. Public repos get sanitised content only; run the pre-publish privacy\n"
        "   check before every push to one.\n"
        "5. Keep a clean repo root: docs, plans and reports go under `.meshkore/`.\n"
    )


def _refuse_existing(paths: Paths) -> None:
    if paths.project_db.exists():
        raise ScaffoldError(
            f"{paths.project_db} already exists — this folder is a project"
        )
    if (paths.meshkore / "public" / "cluster.yaml").exists():
        raise ScaffoldError(
            "this .meshkore/ holds an unmigrated tree — run "
            "`python3 meshkore.py migrate --apply` in the project instead"
        )


def scaffold_cluster(
    root: Path,
    name: str,
    description: Optional[str] = None,
    *,
    cluster_id: Optional[str] = None,
) -> Paths:
    """Create the project store under `root` and seed it. Returns the Paths."""
    paths = Paths(root)
    _refuse_existing(paths)
    name = (name or "").strip() or "My MeshKore Project"
    slug = slugify_id(cluster_id or name)
    desc = (description or "").strip() or f"Local-first MeshKore project — {name}."

    tool = _tool_bytes()
    paths.tool.parent.mkdir(parents=True, exist_ok=True)
    paths.tool.write_bytes(tool)
    for d in (paths.timeline_dir, paths.credentials):
        d.mkdir(parents=True, exist_ok=True)
    try:
        paths.credentials.chmod(0o700)
    except OSError:
        pass

    store_init(paths.root, slug)
    port = _preferred_port(slug)
    cluster = {
        "version": 1,
        "id": slug,
        "name": name,
        "type": "dev",
        "description": desc,
        # Informational: the cockpit reads the live endpoint from /health.
        "transport": {
            "protocol": "websocket",
            "endpoint": f"https://daemon.meshkore.com:{port}",
        },
        "storage": {"mode": "local"},
        # The durable seed for the sticky port registry (see _pick_port).
        "architect": {"port": port},
        "daemon": {
            "auto_update": True,
            "auto_update_source": "https://architect.meshkore.com/reference/cluster/scripts/daemon.py",
        },
    }
    store_config_set(
        paths.root, "cluster", json.dumps(cluster, indent=1, ensure_ascii=False)
    )
    preamble = _fetch(_PREAMBLE_URL) or _fallback_preamble()
    store_config_set(paths.root, "preamble", preamble.strip() + "\n")
    store_config_set(
        paths.root,
        "operator_block",
        f"# {name} — operator instructions\n\n{desc}\n\n"
        "Project-specific rules go here; the daemon only manages the preamble.\n",
    )
    store_json(
        paths.root,
        [
            "new",
            "modules",
            "id=project",
            "kind=area",
            "title=Project",
            "body=Cross-cutting work: deploy, docs, design, ops.\n",
        ],
    )
    store_json(
        paths.root,
        [
            "new",
            "tasks",
            "id=T1",
            "title=Hello, MeshKore",
            "status=backlog",
            "priority=medium",
            "module=general",
            "owner=unassigned",
            f"body=Starter task — replace me. Describe the first real piece of work for **{name}**.\n",
        ],
    )

    # The base team, and a bearer token for every member exposed externally
    # (the consultant). Tokens are credentials: they live in credentials/.
    from team import BASE_TEAM, TeamStore, seed_members
    from teamext import TeamTokenStore

    seed_members(paths.root, BASE_TEAM)
    TeamTokenStore(paths).ensure_for_external(TeamStore(paths))

    store_json(paths.root, ["render"])
    _write_gitignore(paths.root)
    _log(f"init: created project '{slug}' ({name}) under {paths.meshkore}")
    return paths


def _write_gitignore(root: Path) -> None:
    """Append the local-state deny-list to the repo-root .gitignore
    (idempotent — skips lines already present). Committed: STANDARD_VERSION,
    project.db, journal.db, assets/, tool/. Ignored: the derived and live
    databases, credentials, generated artifacts and the daemon's runtime."""
    block_header = "# MeshKore — local state (do not commit)"
    entries = [
        ".meshkore/cache.db*",
        ".meshkore/runtime.db*",
        ".meshkore/*.db-journal",
        ".meshkore/*.db-wal",
        ".meshkore/*.db-shm",
        ".meshkore/.edit/",
        ".meshkore/credentials/",
        ".meshkore/artifacts/",
        ".meshkore/.runtime/",
        ".meshkore/agents/",
        ".meshkore/timeline/",
        ".meshkore/queues/",
        ".meshkore/uploads/",
        ".meshkore/snapshots/",
        # scripts/ holds the downloaded daemon (auto-updates) + the loopback
        # TLS bundle (privkey is secret) — re-fetchable, never committed.
        ".meshkore/scripts/",
    ]
    gi = root / ".gitignore"
    existing = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    have = set(line.strip() for line in existing)
    add = [e for e in entries if e not in have]
    if not add:
        return
    out = list(existing)
    if out and out[-1].strip() != "":
        out.append("")
    out.append(block_header)
    out.extend(add)
    gi.write_text("\n".join(out) + "\n", encoding="utf-8")
