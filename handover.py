"""handover.py — a service lent to an agent for a while.

Initiative `machine-services`, task MSV-10. An agent that wants to run, restart
or replace a service itself would fight the supervisor: what it stops comes back,
and the port it takes is retried. So it TAKES the service first: the daemon stops
its own copy and leaves the service alone until it is given back.

* One holder per service, kept in `<ledger>/handovers.json` (0600) across
  restarts. A file of its own: an older daemon rewrites `services.json` with only
  the fields it knows.
* Always-on is paused, not lost.
* This is an agreement between agents of one user, not a lock against an
  attacker: any local process with the key could claim to be another session.
* **The holder's session** is followed by its process: the pid and the moment it
  started, so a reused pid is not mistaken for it. `alive`, `ended` or `unknown`.
  An idle session is alive. `ended` is only told, never acted on: a session can
  be resumed, and the operator decides. What Claude Code writes in
  `~/.claude/sessions` is not a published format, so when it is missing or
  unreadable the answer falls back to the process, or to `unknown`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from fsatomic import atomic_write_text
from utils import _iso_now

_CLAUDE_SESSIONS = Path.home() / ".claude" / "sessions"
_TEXT = {"agent": 40, "session": 128, "host_session": 128, "project": 80}


def _trim(v: Any, limit: int) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(v or "")).split())[:limit]


def started(pid: int) -> Optional[str]:
    """When this process started, "" when there is no such process, None when it
    could not be asked."""
    try:
        out = subprocess.run(
            ["/bin/ps", "-o", "lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=5,
            env={"LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return " ".join(out.stdout.split())


def claude_session(pid: int) -> Dict[str, Any]:
    """What Claude Code says about the session in this process, or {}."""
    try:
        raw = json.loads(
            (_CLAUDE_SESSIONS / f"{int(pid)}.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _resumed(rec: Dict[str, Any]) -> Optional[int]:
    """The process that carries this session now, if it is another one."""
    if not rec.get("session"):
        return None
    try:
        files = list(_CLAUDE_SESSIONS.glob("*.json"))
    except OSError:
        return None
    for f in files:
        if not f.stem.isdigit() or int(f.stem) == rec.get("pid"):
            continue
        s = claude_session(int(f.stem))
        if same_session(rec, s.get("sessionId"), s.get("hostSessionId")) and started(
            int(f.stem)
        ) == " ".join(str(s.get("procStart") or "-").split()):
            return int(f.stem)
    return None


def same_session(rec: Dict[str, Any], session: Any, host: Any = None) -> bool:
    return bool(
        (session and session == rec.get("session"))
        or (host and host == rec.get("host_session"))
    )


def holder_state(rec: Dict[str, Any]) -> str:
    pid = rec.get("pid")
    if not pid or not rec.get("pid_started"):
        return "unknown"
    now = started(pid)
    if now is None:
        return "unknown"
    if now == rec["pid_started"]:
        s = claude_session(pid)
        # Same process, another conversation (the earlier one was cleared).
        if s.get("sessionId") and not same_session(
            rec, s["sessionId"], s.get("hostSessionId")
        ):
            return "alive" if _resumed(rec) else "ended"
        return "alive"
    return "alive" if _resumed(rec) else "ended"


def port_holders(port: int) -> List[int]:
    try:
        out = subprocess.run(
            ["lsof", "-nP", "-t", f"-iTCP:{int(port)}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [int(x) for x in out.split() if x.isdigit()]


class Handovers:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self._data: Optional[Dict[str, Dict[str, Any]]] = None

    def _all(self) -> Dict[str, Dict[str, Any]]:
        if self._data is None:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))["handovers"]
            except FileNotFoundError:
                raw = {}
            except (OSError, ValueError, KeyError, TypeError) as e:
                # Starting what somebody holds would be worse than not starting.
                raise ValueError(f"fix {self.path} first: {e}") from e
            self._data = {k: v for k, v in raw.items() if isinstance(v, dict)}
        return self._data

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            return self._all().get(key)

    def ids(self) -> Dict[str, str]:
        """Handover id → service key."""
        with self.lock:
            return {v["id"]: k for k, v in self._all().items() if v.get("id")}

    def put(self, key: str, rec: Optional[Dict[str, Any]]) -> None:
        with self.lock:
            data = {k: v for k, v in self._all().items() if k != key}
            if rec is not None:
                data[key] = rec
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self.path,
                json.dumps({"version": 1, "handovers": data}, indent=2) + "\n",
            )
            os.chmod(self.path, 0o600)
            self._data = data

    @staticmethod
    def record(body: Dict[str, Any], resume: bool) -> Dict[str, Any]:
        rec: Dict[str, Any] = {k: _trim(body.get(k), n) for k, n in _TEXT.items()}
        rec["reason"] = _trim(body.get("reason"), 300)
        pid = body.get("pid")
        pid = pid if isinstance(pid, int) and not isinstance(pid, bool) else None
        rec["pid"] = pid if pid and pid > 1 else None
        rec["pid_started"] = (started(rec["pid"]) or None) if rec["pid"] else None
        rec.update(id=secrets.token_hex(8), since=_iso_now(), resume=resume)
        return rec

    @staticmethod
    def view(rec: Dict[str, Any]) -> Dict[str, Any]:
        """What others see: no session ids, no pid."""
        keys = ("id", "agent", "project", "reason", "since")
        return {**{k: rec.get(k) for k in keys}, "holder": holder_state(rec)}
