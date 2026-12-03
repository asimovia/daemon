"""Agent-CLI instructions renderer (Standard §17, v18+).

py-1.14.7 (ADI-01) — closes the gap where §17 mandated the daemon keep
the per-CLI instruction files in sync but no code actually did it, so
`CLAUDE.md` / `AGENTS.md` / `GEMINI.md` drifted behind the canonical
preamble (the snapshots item §20 never reached them; field-confirmed
2026-06-13).

Two responsibilities, both idempotent:

1. **Preamble refresh** (`refresh_from_remote`). Fetches the canonical
   preamble at ``https://meshkore.com/standard/agent-instructions.md``
   and overwrites the ``MESHKORE_PREAMBLE`` block of
   ``.meshkore/public/AGENT_INSTRUCTIONS.md`` IN PLACE — the
   operator's ``OPERATOR_CONTENT`` block is preserved byte-for-byte.
   Driven on the existing VersionWatcher tick (30 min), independent of
   the ``auto_update`` opt-out (preamble freshness is not a code
   upgrade).

2. **Per-CLI render** (`render_targets`). Mirrors
   ``AGENT_INSTRUCTIONS.md`` into the well-known root files each CLI
   auto-loads. Driven by a 3 s mtime watch on the source (so an
   operator edit fans out within seconds) and called once at boot
   (heals any drift left by an older daemon). The two v19+ targets
   (`.cursor/rules/meshkore.mdc`, `.clinerules`) are written only when
   the cluster's ``STANDARD_VERSION`` is ≥ 19.

Zero daemon coupling beyond ``Paths`` + ``Hub`` — same shape as the
registries in ``registries.py``. daemon.py re-imports
``AgentInstructionsRenderer``."""

from __future__ import annotations

import threading
from typing import List, Optional, Tuple

from hub import Hub
from nethttp import FetchError, fetch_head_bytes, fetch_text
from paths import Paths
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

# REL2 — these are marker PREFIXES used to FIND the blocks; scaffold.py
# holds the full marker LINES it WRITES. They shared four names in the flat
# bundle namespace, so whichever module was inlined last redefined the
# other's markers — a prefix matcher holding a full line, or a writer
# emitting a truncated marker.
_PREAMBLE_BEGIN_PREFIX = (
    "<!-- MESHKORE_PREAMBLE_BEGIN"  # marker PREFIX (line carries an em-dash note)
)
_PREAMBLE_END_LINE = "<!-- MESHKORE_PREAMBLE_END -->"
_OPERATOR_BEGIN_PREFIX = "<!-- OPERATOR_CONTENT_BEGIN"
_OPERATOR_END_LINE = "<!-- OPERATOR_CONTENT_END -->"

# (filename, audience label, min STANDARD_VERSION that mandates it).
# Standard §17.2 render-targets table. Paths are repo-root-relative.
_TARGETS: Tuple[Tuple[str, str, int], ...] = (
    ("CLAUDE.md", "Claude Code (Anthropic).", 18),
    ("AGENTS.md", "Codex / Aider / general convention.", 18),
    ("GEMINI.md", "Gemini CLI (Google).", 18),
    (".cursor/rules/meshkore.mdc", "Cursor (Anysphere).", 19),
    (".clinerules", "Cline (VSCode extension).", 19),
)


def _render_header(audience: str) -> str:
    return (
        "<!-- Auto-rendered from .meshkore/public/AGENT_INSTRUCTIONS.md per\n"
        "     MeshKore standard §17 (v18+). Edit the source, not this file.\n"
        f"     Audience: {audience} -->\n\n"
    )


class AgentInstructionsRenderer:
    """Keeps the §17 per-CLI files in sync with AGENT_INSTRUCTIONS.md,
    and the AGENT_INSTRUCTIONS.md preamble in sync with the standard."""

    POLL_SEC = 3.0
    _FETCH_TIMEOUT = 8

    def __init__(self, paths: Paths, hub: "Hub") -> None:
        self.paths = paths
        self.hub = hub
        self._stop = threading.Event()
        self._mtime: Optional[float] = None
        # Standard-version drift state (py-1.14.8). Detect-and-surface
        # only — the daemon NEVER auto-applies the structural catch-up
        # (folder/schema migrations from the CHANGELOG); that stays
        # LLM/operator work per Standard §11. We seed the local number
        # synchronously so /health is meaningful before the first tick;
        # `latest` fills in on the first VersionWatcher poll.
        self.local_standard_version: Optional[int] = self._read_local_standard_version()
        self.latest_standard_version: Optional[int] = None
        self.standard_drift: bool = False
        # Boot sync: bring the per-CLI files up to date with whatever
        # AGENT_INSTRUCTIONS.md currently says (heals drift left by an
        # older daemon that lacked this loop). Remote preamble refresh
        # happens on the first VersionWatcher tick.
        try:
            self.render_targets(broadcast=False)
        except Exception as e:
            _log(f"instructions-renderer: boot render failed: {e}")
        threading.Thread(target=self._watch_loop, daemon=True).start()

    # ── source / paths ──────────────────────────────────────────────
    @property
    def _source(self):
        return self.paths.public / "AGENT_INSTRUCTIONS.md"

    def _read_local_standard_version(self) -> Optional[int]:
        try:
            return int(
                (self.paths.meshkore / "STANDARD_VERSION")
                .read_text(encoding="utf-8")  # GH1-WINBOOT: cp1252 locale
                .strip()
            )
        except Exception:
            return None

    def _standard_version(self) -> int:
        """Local STANDARD_VERSION as an int (0 if unreadable) — used to
        gate the v19 render targets."""
        return self._read_local_standard_version() or 0

    def shutdown(self) -> None:
        self._stop.set()

    # ── local render (source → per-CLI files) ───────────────────────
    def _watch_loop(self) -> None:
        while not self._stop.wait(self.POLL_SEC):
            try:
                mt = self._source.stat().st_mtime
            except OSError:
                continue
            if mt == self._mtime:
                continue
            try:
                self.render_targets(broadcast=True)
            except Exception as e:
                _log(f"instructions-renderer: render failed: {e}")

    def render_targets(self, broadcast: bool = True) -> List[str]:
        """Write the per-CLI files from AGENT_INSTRUCTIONS.md. Idempotent:
        a target whose content already matches is skipped (no disk churn,
        no WS spam). Returns the list of files actually (re)written."""
        try:
            body = self._source.read_text(encoding="utf-8")  # GH1-WINBOOT
            self._mtime = self._source.stat().st_mtime
        except OSError:
            return []
        std_ver = self._standard_version()
        written: List[str] = []
        for rel, audience, min_ver in _TARGETS:
            if std_ver and std_ver < min_ver:
                continue  # not yet mandated for this cluster's standard version
            content = _render_header(audience) + body
            dest = self.paths.root / rel
            try:
                if (
                    dest.exists() and dest.read_text(encoding="utf-8") == content
                ):  # GH1-WINBOOT
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")  # GH1-WINBOOT
                written.append(rel)
            except OSError as e:
                _log(f"instructions-renderer: write {rel} failed: {e}")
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

    def _bootstrap_source(self, remote: str) -> Optional[str]:
        """Create `.meshkore/public/AGENT_INSTRUCTIONS.md` for a project that
        never had one, adopting the root `CLAUDE.md` as OPERATOR_CONTENT.

        Returns the new source text, or None when it cannot be written. The
        adopted body has any previous auto-render header stripped — a file
        rendered by an older daemon would otherwise get its header nested
        inside its own content."""
        operator = ""
        adopted = False
        try:
            legacy = self.paths.root / "CLAUDE.md"
            if legacy.is_file():
                body = legacy.read_text(encoding="utf-8")  # GH1-WINBOOT
                # Drop a previous render header (it is re-added by render_targets).
                if body.lstrip().startswith("<!-- Auto-rendered from"):
                    end = body.find("-->")
                    if end >= 0:
                        body = body[end + 3 :]
                # Drop a previously rendered preamble, keeping only what the
                # operator wrote below it.
                e = body.find(_PREAMBLE_END_LINE)
                if e >= 0:
                    body = body[e + len(_PREAMBLE_END_LINE) :]
                b = body.find(_OPERATOR_BEGIN_PREFIX)
                if b >= 0:
                    body = body[body.find("\n", b) + 1 :]
                    x = body.find(_OPERATOR_END_LINE)
                    if x >= 0:
                        body = body[:x]
                operator = body.strip()
                adopted = bool(operator)
        except OSError:
            operator = ""
        if not operator:
            operator = (
                "# "
                + (getattr(self.paths.root, "name", "") or "this project")
                + "\n\nProject-specific rules go here. This block is yours — the "
                "daemon never rewrites it.\n"
            )
        text = (
            f"{_PREAMBLE_BEGIN_PREFIX} — managed by the daemon, do not hand-edit -->\n\n"
            f"{remote.strip()}\n\n"
            f"{_PREAMBLE_END_LINE}\n\n"
            f"{_OPERATOR_BEGIN_PREFIX} — this is your project. Edit freely. -->\n\n"
            f"{operator}\n\n"
            f"{_OPERATOR_END_LINE}\n"
        )
        try:
            self._source.parent.mkdir(parents=True, exist_ok=True)
            self._source.write_text(text, encoding="utf-8")  # GH1-WINBOOT
        except OSError as e:
            _log(f"instructions-renderer: bootstrap failed: {e}")
            return None
        _log(
            "instructions-renderer: created AGENT_INSTRUCTIONS.md "
            f"({'adopted CLAUDE.md' if adopted else 'placeholder'} as OPERATOR_CONTENT)"
        )
        return text

    # ── remote refresh (standard → source preamble block) ───────────
    def refresh_from_remote(self) -> bool:
        """Fetch the canonical preamble and overwrite the
        MESHKORE_PREAMBLE block of AGENT_INSTRUCTIONS.md in place,
        preserving OPERATOR_CONTENT. Returns True if the source changed
        (a render is triggered by the mtime watch / inline call)."""
        remote = self._fetch_canonical()
        if not remote:
            return False
        # PRIV-2 — never replace the preamble with one that lost a required
        # section (a truncated fetch, a bad deploy): keep the previous block.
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
        try:
            text = self._source.read_text(encoding="utf-8")  # GH1-WINBOOT
        except OSError:
            # HD-11 — SELF-HEAL. A project adopted without a scaffold has no
            # AGENT_INSTRUCTIONS.md at all, so §17 never engaged for it: its
            # CLAUDE.md is whatever a human typed, wired to nothing, and no
            # preamble refresh can ever reach it. Measured 2026-09-14: four of
            # the seven projects on this machine were in exactly that state.
            # Adopt the existing CLAUDE.md (if any) as the OPERATOR_CONTENT —
            # that IS the operator's project-specific rules, which is what the
            # block is for — so the render below reproduces their file with the
            # canonical preamble above it and loses nothing.
            if self._bootstrap_source(remote) is None:
                return False
            return True
        b = text.find(_PREAMBLE_BEGIN_PREFIX)
        e = text.find(_PREAMBLE_END_LINE)
        if b < 0 or e < 0 or e < b:
            _log(
                "instructions-renderer: AGENT_INSTRUCTIONS.md missing preamble markers — skip"
            )
            return False
        begin_line_end = text.find("\n", b)
        if begin_line_end < 0:
            return False
        begin_marker_line = text[
            b:begin_line_end
        ]  # keep the exact marker (em-dash note)
        end_line_end = text.find("\n", e)
        if end_line_end < 0:
            end_line_end = len(text)
        suffix = text[
            end_line_end:
        ]  # from END marker's newline onward (operator block)
        new_block = (
            f"{begin_marker_line}\n\n{remote.strip(chr(10))}\n\n{_PREAMBLE_END_LINE}"
        )
        new_text = text[:b] + new_block + suffix
        if new_text == text:
            return False
        try:
            self._source.write_text(new_text, encoding="utf-8")  # GH1-WINBOOT
        except OSError as e:
            _log(f"instructions-renderer: preamble write failed: {e}")
            return False
        _log("instructions-renderer: preamble refreshed from standard")
        try:
            self.hub.broadcast({"type": "agent_instructions.preamble_refreshed"})
        except Exception:
            pass
        # Render now so the per-CLI files don't wait for the next 3 s poll.
        try:
            self.render_targets(broadcast=True)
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
            sections = data["agent_instructions"]["required_agent_file_sections"]["sections"]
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
