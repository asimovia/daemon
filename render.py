"""Agent-instructions keeper (Standard §17 + §46).

The root agent files (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`) are rendered by
the project tool (`meshkore.py render`) from two config rows of the store:
`preamble` (the standard's canonical text) and `operator_block` (the
project's own rules). The daemon keeps them true:

1. **Render** — once at boot and whenever either config row changes (a 3 s
   poll of their revisions), it runs the tool's `render`. Idempotent: the
   tool only writes a file whose content differs.

2. **Preamble refresh** (`refresh_from_remote`) — fetches the canonical
   preamble and, when it differs, writes it to the `preamble` row and
   renders. Driven on the VersionWatcher tick (30 min), independent of the
   `auto_update` opt-out (preamble freshness is not a code upgrade). A
   fetched preamble missing a required section is refused (PRIV-2).

3. **Standard drift** — compares `.meshkore/STANDARD_VERSION` with the
   published edition and surfaces it; never migrates anything.

daemon.py re-imports ``AgentInstructionsRenderer``."""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Tuple

from hub import Hub
from nethttp import FetchError, fetch_head_bytes, fetch_text
from paths import Paths
from storesvc import store_config_get, store_config_set, store_json, store_rows
from utils import _log

# platform-v2: the standard is consumed from the always-on API, not the public
# website — a marketing-site redeploy can no longer break the preamble refresh
# or drift detection. The human-readable standard still lives on the web.
CANONICAL_PREAMBLE_URL = "https://api.meshkore.com/v1/standard/agent-instructions.md"
STANDARD_VERSION_URL = "https://api.meshkore.com/v1/standard/version"
_PREAMBLE_STANDARD_JSON_URL = "https://api.meshkore.com/v1/standard.json"

# PRIV-2 (standard v42, §17.7, HR-28) — the sections every rendered agent
# file must carry, matched as case-insensitive substrings. The live list is
# `standard.json#agent_instructions.required_agent_file_sections`; this copy
# (v42) is used when that fetch fails.
_REQUIRED_SECTION_MARKERS: Tuple[str, ...] = (
    "Privacy & publication",
    "Commit attribution",
    "Initiative-anchored",
    "Logs (§6)",
    "clean repo root",
)


def missing_required_sections(preamble: str, markers) -> List[str]:
    """Markers absent from `preamble` (case-insensitive), in order."""
    low = preamble.lower()
    out: List[str] = []
    for m in markers:
        if m and m.lower() not in low and m not in out:
            out.append(m)
    return out


_RENDER_KEYS = ("preamble", "operator_block")


class AgentInstructionsRenderer:
    """Keeps the root agent files rendered from the store, and the store's
    preamble in sync with the standard."""

    POLL_SEC = 3.0
    _FETCH_TIMEOUT = 8

    def __init__(self, paths: Paths, hub: "Hub") -> None:
        self.paths = paths
        self.hub = hub
        self._stop = threading.Event()
        self._revs: Optional[Dict[str, Any]] = None
        # Standard-version drift state (py-1.14.8). Detect-and-surface
        # only. We seed the local number synchronously so /health is
        # meaningful before the first tick; `latest` fills in on the first
        # VersionWatcher poll.
        self.local_standard_version: Optional[int] = self._read_local_standard_version()
        self.latest_standard_version: Optional[int] = None
        self.standard_drift: bool = False
        # Boot sync: heal any drift between the store and the root files.
        try:
            self._revs = self._config_revs()
            self.render(broadcast=False)
        except Exception as e:
            _log(f"instructions-renderer: boot render failed: {e}")
        threading.Thread(target=self._watch_loop, daemon=True).start()

    def _read_local_standard_version(self) -> Optional[int]:
        try:
            return int(
                (self.paths.meshkore / "STANDARD_VERSION")
                .read_text(encoding="utf-8")  # GH1-WINBOOT: cp1252 locale
                .strip()
            )
        except Exception:
            return None

    def shutdown(self) -> None:
        self._stop.set()

    # ── render (store → root files) ─────────────────────────────────
    def _config_revs(self) -> Dict[str, Any]:
        return {
            r["id"]: r.get("rev")
            for r in store_rows(self.paths.root, "config")
            if r.get("id") in _RENDER_KEYS
        }

    def _watch_loop(self) -> None:
        while not self._stop.wait(self.POLL_SEC):
            try:
                revs = self._config_revs()
            except Exception:  # noqa: BLE001 — best-effort poll
                continue
            if revs == self._revs:
                continue
            self._revs = revs
            try:
                self.render(broadcast=True)
            except Exception as e:
                _log(f"instructions-renderer: render failed: {e}")

    def render(self, broadcast: bool = True) -> List[str]:
        """The tool's `render`. Returns the files it actually (re)wrote."""
        written = list(store_json(self.paths.root, ["render"]).get("written") or [])
        if written:
            _log(f"instructions-renderer: rendered {', '.join(written)}")
            if broadcast:
                try:
                    self.hub.broadcast(
                        {"type": "agent_instructions.rendered", "files": written}
                    )
                except Exception:
                    pass
        return written

    # ── remote refresh (standard → `preamble` config row) ───────────
    def refresh_from_remote(self) -> bool:
        """Fetch the canonical preamble and store it as the `preamble`
        config row when it differs, then render. Returns True if the row
        changed."""
        remote = self._fetch_canonical()
        if not remote:
            return False
        # PRIV-2 — never replace the preamble with one that lost a required
        # section (a truncated fetch, a bad deploy): keep the previous one.
        missing = missing_required_sections(remote, self._required_markers())
        if missing:
            _log(
                "instructions-renderer: canonical preamble lacks required "
                f"section(s) {missing} — keeping the previous block"
            )
            try:
                self.hub.broadcast(
                    {"type": "agent_instructions.missing_section", "missing": missing}
                )
            except Exception:
                pass
            return False
        text = remote.strip() + "\n"
        if (store_config_get(self.paths.root, "preamble") or "") == text:
            return False
        store_config_set(self.paths.root, "preamble", text)
        _log("instructions-renderer: preamble refreshed from standard")
        try:
            self.hub.broadcast({"type": "agent_instructions.preamble_refreshed"})
        except Exception:
            pass
        # Render now so the root files don't wait for the next poll.
        try:
            self._revs = self._config_revs()
            self.render(broadcast=True)
        except Exception:
            pass
        return True

    # ── standard-version drift (detect + surface only) ──────────────
    def check_standard_drift(self) -> bool:
        """Compare the cluster's pinned STANDARD_VERSION against the
        published one. Detect-and-surface ONLY: logs + emits a
        `standard.drift` WS event on the transition into drift, and
        keeps `/health.standard` current. Does NOT bump STANDARD_VERSION
        and does NOT apply structural migrations — that catch-up is
        LLM/operator work per Standard §11 (a daemon rewriting the
        folder layout unattended is how clusters break)."""
        local = self._read_local_standard_version()
        self.local_standard_version = local
        latest = self._fetch_standard_version()
        if latest is None:
            return self.standard_drift
        self.latest_standard_version = latest
        drift = local is not None and latest > local
        if drift and not self.standard_drift:
            _log(
                f"standard-drift: cluster at v{local}, latest v{latest} — "
                f"structural catch-up needed (Standard §11; instructions already auto-refreshed)"
            )
            try:
                self.hub.broadcast(
                    {"type": "standard.drift", "local": local, "latest": latest}
                )
            except Exception:
                pass
        self.standard_drift = drift
        return drift

    def _fetch_standard_version(self) -> Optional[int]:
        try:
            head = fetch_head_bytes(
                STANDARD_VERSION_URL,
                label="standard-drift",
                n=64,
                timeout=self._FETCH_TIMEOUT,
            )
            return int(head.decode("utf-8", errors="replace").strip())
        except (FetchError, ValueError) as e:
            _log(f"standard-drift: version fetch failed: {e}")
            return None

    def _required_markers(self) -> List[str]:
        """Required-section markers from the live standard, else the v42
        copy. A malformed answer counts as a failed fetch."""
        try:
            import json

            data = json.loads(
                fetch_text(
                    _PREAMBLE_STANDARD_JSON_URL,
                    label="instructions-renderer",
                    timeout=self._FETCH_TIMEOUT,
                )
            )
            sections = data["agent_instructions"]["required_agent_file_sections"][
                "sections"
            ]
            markers = [str(s["marker"]) for s in sections if s.get("marker")]
            if markers:
                return markers
        except Exception as e:  # noqa: BLE001 — fall back to the built-in list
            _log(f"instructions-renderer: required sections from built-in list ({e})")
        return list(_REQUIRED_SECTION_MARKERS)

    def _fetch_canonical(self) -> Optional[str]:
        try:
            return fetch_text(
                CANONICAL_PREAMBLE_URL,
                label="instructions-renderer",
                timeout=self._FETCH_TIMEOUT,
            )
        except FetchError as e:
            _log(f"instructions-renderer: canonical fetch failed: {e}")
            return None
