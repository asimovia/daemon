"""debuglog.py — DebugLog — the debug.jsonl ring stream.

Extracted from utils.py (daemon-architecture-v2 Phase 3d). Verbatim move;
imported back where used."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from timeutil import _iso_now
from utils import _debug_redact


class DebugLog:
    """Append-only JSONL debug stream.

    Path: `.meshkore/.runtime/debug.jsonl`. Each line is one event:
        {"ts": "...", "src": "daemon|cockpit|agent", "lvl": "...",
         "tag": "...", "conv"?: ..., "agent_id"?: ..., "msg": "...",
         "data"?: { ... }}

    Retention: when the file exceeds `MAX_BYTES`, the writer reads it
    back, keeps only events whose `ts` falls within `RETAIN_SECS` of
    the current instant, and atomically rewrites the file. Worst-case
    trim cost: O(file_size) but bounded by MAX_BYTES.

    Thread-safe. Failures never raise — the daemon must keep running
    even if the log disk is full or read-only."""

    MAX_BYTES = 5 * 1024 * 1024  # 5 MB
    # LT-4 — 30 minutes was too short to diagnose anything that happened
    # while nobody was watching. A turn was killed at 02:00 and the
    # operator asked about it at 09:47: by then every debug event behind
    # it had been trimmed, and the only surviving evidence was the raw
    # daemon stdout. The byte cap still dominates on a busy day, so this
    # costs nothing there and buys a night's history on a quiet one.
    RETAIN_SECS = 12 * 60 * 60  # 12 h
    TRIM_CHECK_EVERY = 50  # check size every N appends, not every time

    def __init__(self, path: "Path") -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._writes_since_check = 0
        # Touch the file so subsequent appends never hit ENOENT mid-write.
        if not self.path.exists():
            try:
                self.path.write_text("", encoding="utf-8")
            except OSError:
                pass
        # py-1.10.21 — Trim once on boot. A long-running daemon that
        # writes < TRIM_CHECK_EVERY events between restarts (low-traffic
        # day) was leaving the file with stale head events that
        # predated the rolling window by hours. One trim at startup
        # gives the operator a clean window immediately.
        with self._lock:
            self._maybe_trim_locked()

    def emit(
        self,
        *,
        tag: str,
        msg: str = "",
        lvl: str = "info",
        src: str = "daemon",
        conv: Optional[str] = None,
        agent_id: Optional[str] = None,
        project: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        rec: Dict[str, Any] = {
            "ts": _iso_now(),
            "src": src,
            "lvl": lvl,
            "tag": tag,
            "msg": msg,
        }
        # centralized/multi-project — which project this entry belongs to (from
        # the X-MeshKore-Project header on cockpit posts, or the daemon's
        # request context). Lets the ONE centralized debug stream be filtered
        # per project (GET /debug/tail?project=<id>).
        if project:
            rec["project"] = project
        if conv:
            rec["conv"] = conv
        if agent_id:
            rec["agent_id"] = agent_id
        if data:
            # Best-effort redaction. Token-like values get masked.
            rec["data"] = _debug_redact(data)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError:
                return
            self._writes_since_check += 1
            if self._writes_since_check >= self.TRIM_CHECK_EVERY:
                self._writes_since_check = 0
                self._maybe_trim_locked()

    def _maybe_trim_locked(self) -> None:
        # py-1.10.21 — Trim by EITHER size OR age. The original code
        # only checked size, so on low-traffic days the file kept
        # events from 2-3 hours ago even though the convention says
        # "30 min rolling window". We now also inspect the first line
        # cheaply: if it's older than RETAIN_SECS we know the head is
        # stale and read the full file to rewrite.
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        cutoff = time.time() - self.RETAIN_SECS
        need_trim = size > self.MAX_BYTES
        if not need_trim:
            # Cheap age probe: read just the first non-empty line.
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                            ts_str = str(rec.get("ts") or "")
                            norm = (
                                ts_str[:-1] + "+00:00"
                                if ts_str.endswith("Z")
                                else ts_str
                            )
                            head_ts = datetime.fromisoformat(norm).timestamp()
                            if head_ts < cutoff:
                                need_trim = True
                        except (ValueError, TypeError):
                            pass
                        break
            except OSError:
                return
        if not need_trim:
            return
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        kept: List[str] = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            ts_str = ""
            try:
                rec = json.loads(line)
                ts_str = rec.get("ts") or ""
            except (ValueError, TypeError):
                continue
            try:
                # ts ends with Z; strptime via fromisoformat after Z→+00:00.
                norm = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
                if datetime.fromisoformat(norm).timestamp() >= cutoff:
                    kept.append(line)
            except (ValueError, TypeError):
                continue
        new_blob = "\n".join(kept) + ("\n" if kept else "")
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            tmp.write_text(new_blob, encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            return

    def tail(
        self,
        *,
        last_secs: int = 300,
        tags: Optional[set[str]] = None,
        min_level: str = "debug",
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Return (events, retained_secs). `retained_secs` is the
        actual age of the oldest event still on disk — useful to detect
        when the operator asked for a window wider than retention."""
        levels = {"debug": 0, "info": 1, "warn": 2, "error": 3}
        min_rank = levels.get(min_level.lower(), 0)
        cutoff = time.time() - max(1, last_secs)
        out: List[Dict[str, Any]] = []
        oldest_ts: Optional[float] = None
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return out, 0
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except (ValueError, TypeError):
                continue
            ts_str = str(rec.get("ts") or "")
            try:
                norm = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
                ts = datetime.fromisoformat(norm).timestamp()
            except (ValueError, TypeError):
                continue
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
            if ts < cutoff:
                continue
            if tags and rec.get("tag") not in tags:
                continue
            if levels.get(str(rec.get("lvl") or "info"), 1) < min_rank:
                continue
            out.append(rec)
        retained = int(time.time() - oldest_ts) if oldest_ts else 0
        return out, retained


# ── HTTP surfaces ────────────────────────────────────────────────────────
#
# Audit 2026-09-27 — `/debug/tail` and `/debug/log` were ~70 lines inline in
# the routers, the only code in the daemon that parsed the debug query
# grammar or shaped a cockpit event into `emit()`. Both live here now and
# return `(code, body)`; the routers know the two paths and nothing else.


def debug_tail_http(q: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """`GET /debug/tail?last=<secs>&tag=a,b&level=<lvl>&project=<id>`."""
    from utils import debug_enabled, get_debug_log

    if not debug_enabled():
        return 200, {"events": [], "retained_secs": 0}
    try:
        last_secs = int(q.get("last") or "300")
    except ValueError:
        last_secs = 300
    tag_csv = (q.get("tag") or "").strip()
    tags = set(t for t in tag_csv.split(",") if t) or None
    events, retained = get_debug_log().tail(
        last_secs=last_secs,
        tags=tags,
        min_level=(q.get("level") or "debug").lower(),
    )
    # centralized/multi-project — one debug stream, sliced per project.
    proj = (q.get("project") or "").strip()
    if proj:
        events = [e for e in events if e.get("project") == proj]
    return 200, {
        "events": events,
        "retained_secs": retained,
        "window_secs": last_secs,
        "generated_at": _iso_now(),
    }


def debug_ingest_http(
    body: Any, header_project: Optional[str]
) -> Tuple[int, Dict[str, Any]]:
    """`POST /debug/log` — cockpit events into the shared debug stream.

    Body is `{events: [...]}` or a single event. Each event is tagged with
    the project it names, else the request's `X-MeshKore-Project`."""
    from utils import debug_enabled, get_debug_log

    if not debug_enabled():
        return 503, {"error": "debug stream not ready"}
    events = body.get("events") if isinstance(body, dict) else None
    if not isinstance(events, list):
        events = [body] if isinstance(body, dict) else []
    accepted = 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        conv = ev.get("conv")
        agent_id = ev.get("agent_id")
        project = ev.get("project") or header_project
        get_debug_log().emit(
            tag=str(ev.get("tag") or "log")[:64],
            msg=str(ev.get("msg") or "")[:4000],
            lvl=str(ev.get("lvl") or "info"),
            src="cockpit",
            conv=(str(conv) if conv else None),
            agent_id=(str(agent_id) if agent_id else None),
            project=(str(project) if project else None),
            data=ev.get("data") if isinstance(ev.get("data"), dict) else None,
        )
        accepted += 1
    return 200, {"accepted": accepted}
