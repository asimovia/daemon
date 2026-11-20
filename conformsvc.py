"""conformsvc.py — `GET /conformance` (Standard v40 §29).

Runs the reference evaluator (`conform.evaluate`) over the current project
root and answers, per component, what level it CLAIMS against what it has
MET. The evaluator is data-only (§29.4): it reads files and evidence
records. The daemon never runs a component's `checks:` commands and never
executes project code to answer this — checks run in an isolated runner,
never under the daemon's identity.

The rule registry is the published standard's `method` block. It is read
from a cached copy of `standard.json` under `.meshkore/.runtime/` and
refreshed from `https://api.meshkore.com/v1/standard.json` when the copy is
older than `STANDARD_CACHE_TTL_SEC`; a failed refresh falls back to the
stale copy rather than to nothing. `MESHKORE_STANDARD_JSON=<path>` points
the daemon at a local file instead (the standard's own repo, offline work).

`conform` is imported lazily: the endpoint answers 503 `conform-unavailable`
on a build that does not ship the evaluator, instead of failing to boot.

Mixin on the Daemon: needs `self.paths` (`root`, `runtime`).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple

from nethttp import fetch_bytes
from utils import _log

STANDARD_JSON_URL = "https://api.meshkore.com/v1/standard.json"
STANDARD_CACHE_NAME = "standard.json"
STANDARD_CACHE_TTL_SEC = 6 * 3600


def _conform_module() -> Optional[Any]:
    """The evaluator, wherever this build has it: an importable `conform`
    module (source tree, tests), or — in the single-file bundle, where
    sibling imports are stripped — its functions in the flat namespace."""
    mod = sys.modules.get("conform")
    if mod is None:
        try:
            import conform as mod  # type: ignore[no-redef]  # noqa: F811
        except ImportError:
            mod = None
    if mod is not None and callable(getattr(mod, "evaluate", None)):
        return mod
    g = globals()
    if callable(g.get("evaluate")) and callable(g.get("public_projection")):
        return SimpleNamespace(
            evaluate=g["evaluate"], public_projection=g["public_projection"]
        )
    return None


class ConformanceMixin:
    # ── the rule registry ──────────────────────────────────────────────
    def _standard_cache_path(self) -> Path:
        return self.paths.runtime / STANDARD_CACHE_NAME

    @staticmethod
    def _method_of(doc: Any) -> Optional[Dict[str, Any]]:
        if isinstance(doc, dict) and isinstance(doc.get("method"), dict):
            return doc["method"]
        return None

    def _standard_method(self) -> Tuple[Optional[Dict[str, Any]], str]:
        """(method block, source) — source is `env`, `cache`, `fetched`,
        `stale-cache` or the reason there is none."""
        override = os.environ.get("MESHKORE_STANDARD_JSON", "").strip()
        if override:
            try:
                doc = json.loads(Path(override).read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                return None, f"MESHKORE_STANDARD_JSON unreadable: {e}"
            m = self._method_of(doc)
            return (m, "env") if m else (None, "MESHKORE_STANDARD_JSON has no method")

        cache = self._standard_cache_path()
        cached: Optional[Dict[str, Any]] = None
        fresh = False
        try:
            cached = self._method_of(json.loads(cache.read_text(encoding="utf-8")))
            fresh = (time.time() - cache.stat().st_mtime) < STANDARD_CACHE_TTL_SEC
        except (OSError, ValueError):
            cached = None
        if cached is not None and fresh:
            return cached, "cache"

        try:
            raw = fetch_bytes(STANDARD_JSON_URL, label="conformance", timeout=8.0)
            doc = json.loads(raw.decode("utf-8"))
            m = self._method_of(doc)
            if m is not None:
                try:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache.with_suffix(".json.tmp")
                    tmp.write_bytes(raw)
                    tmp.replace(cache)
                except OSError as e:
                    _log(f"conformance: standard cache write failed: {e}")
                return m, "fetched"
            reason = "published standard.json has no method block"
        except Exception as e:  # noqa: BLE001 — FetchError, decode, JSON
            reason = f"standard.json fetch failed: {e}"
        if cached is not None:
            return cached, "stale-cache"
        return None, reason

    # ── the endpoint ───────────────────────────────────────────────────
    def conformance(
        self, query: Optional[Dict[str, str]] = None
    ) -> Tuple[int, Dict[str, Any]]:
        """`GET /conformance[?target=<edition>][&full=1]`."""
        q = query or {}
        target: Optional[int] = None
        raw_target = str(q.get("target") or "").strip()
        if raw_target:
            try:
                target = int(raw_target)
            except ValueError:
                return 400, {"error": "target must be an edition number"}
        full = str(q.get("full") or "").strip().lower() in ("1", "true", "yes")

        conform = _conform_module()
        if conform is None:
            return 503, {
                "error": "conform-unavailable",
                "hint": "this daemon build does not ship the reference evaluator",
            }
        method, source = self._standard_method()
        if method is None:
            return 503, {"error": "standard-unavailable", "detail": source}
        try:
            result = conform.evaluate(Path(self.paths.root), method, target)
        except Exception as e:  # noqa: BLE001 — an evaluator bug is a 500, not a crash
            _log(f"conformance: evaluator raised: {e}")
            return 500, {"error": "evaluator-failed", "detail": str(e)[:300]}
        if not isinstance(result, dict):
            return 500, {"error": "evaluator-failed", "detail": "non-object result"}

        if full:
            return 200, {**result, "standard_source": source}
        components = [
            {
                "id": c.get("id"),
                "claimed": c.get("claimed"),
                "met": c.get("met"),
                "incomplete": c.get("incomplete"),
            }
            for c in (result.get("components") or [])
            if isinstance(c, dict)
        ]
        return 200, {
            "edition": result.get("edition"),
            "evaluated_as": result.get("evaluated_as"),
            "preview": result.get("preview"),
            "components": components,
            "admission": result.get("admission") or [],
            "errors": result.get("errors") or [],
            "standard_source": source,
        }
