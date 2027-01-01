"""panel.py — what this machine shows at projects.meshkore.com.

Initiative `machine-services`, task MSV-5. The list of services (`services.py`)
is only reachable on this machine; the panel lets its owner read it from
anywhere, behind a passkey.

* **Nothing is sent until the owner asks.** `daemon.py panel` creates this
  machine's key in `<ledger>/panel.json` (0600), asks the panel for a one-time
  link and opens it in the browser. Without that file this module does nothing.
* **Outbound only.** The daemon calls the panel, and an answer is not an order,
  with one exception (MSV-11): while an agent holds a service here, the daemon
  asks the panel whether the owner ended that handover. It can only say so by a
  handover's id; anything else in the answer is ignored. At worst it starts a
  service that was already defined and running before.
* **What leaves the machine** is `snapshot()` and nothing else: project and
  service names, phase, port, link, whether it is always-on, and which kind of
  agent, from which project, holds it. Never commands, paths, notes, logs,
  errors, process or session ids, an agent's reason, or keys.
* A report goes out when something changed (at most every `_MIN_GAP_SEC`), and
  every `_BEAT_SEC` so that the panel can tell "off" from "no news".
* The key is refused (401) once its owner removes the machine from the panel:
  the file is deleted and reporting ends until `panel` is run again.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from constants import DAEMON_VERSION
from globalledger import GlobalLedger
from services import project_names
from utils import _iso_now, _log

PANEL_URL = "https://projects.meshkore.com"
_TICK_SEC = 5.0
_MIN_GAP_SEC = 20.0
_BEAT_SEC = 300.0
_ORDERS_SEC = 10.0  # only while an agent holds something


def _file(ledger_root: Path) -> Path:
    return ledger_root / "panel.json"


def _load(path: Path) -> Optional[Dict[str, str]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(raw, dict) and raw.get("machine_id") and raw.get("key"):
        return raw
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None  # the key goes to the panel and nowhere else


_opener = urllib.request.build_opener(_NoRedirect)


def _call(
    cred: Dict[str, str], method: str, path: str, body: Any = None
) -> Tuple[int, Dict[str, Any]]:
    """→ (status, answer). Status 0: the panel could not be reached."""
    req = urllib.request.Request(
        (cred.get("url") or PANEL_URL) + path,
        method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={
            "User-Agent": f"meshcore-py/{DAEMON_VERSION} panel",
            "Content-Type": "application/json",
            "X-Machine-Id": cred["machine_id"],
            "Authorization": f"Bearer {cred['key']}",
        },
    )
    try:
        with _opener.open(req, timeout=15) as r:
            code, raw = r.status, r.read(65536)
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read(65536)
    except (OSError, ValueError) as e:
        return 0, {"error": type(e).__name__}
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    return code, data if isinstance(data, dict) else {}


def snapshot(daemon: Any, salt: str) -> Dict[str, Any]:
    names = project_names(daemon)

    def ref(key: Optional[str]) -> Optional[str]:
        # A project id may come from a folder path, so ids leave as opaque tags.
        if not key:
            return None
        return hashlib.sha256(f"{salt}:{key}".encode()).hexdigest()[:20]

    rows = [
        {
            "key": ref(s["key"]),
            "name": s["name"],
            "project": s["project_name"],
            "phase": s["phase"],
            "managed": s["kind"] == "managed",
            "always_on": s["always_on"],
            "port": s.get("port"),
            "parent": ref(s.get("parent")),
            "link": s["page"],
            "handover": _held(s.get("handover")),
        }
        for s in daemon.services.list()["services"]
    ]
    return {
        "daemon": DAEMON_VERSION,
        "projects": [names[i] for i in daemon._registry.ids() if i in names],
        "services": rows,
    }


def _held(h: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Who has it. Not why: the reason is the agent's own words."""
    keys = ("id", "agent", "project", "since", "holder")
    return {k: h[k] for k in keys} if h else None


def _names(v: Any) -> Optional[List[str]]:
    """The projects the owner put first at the panel. Names to sort by, no more."""
    if not isinstance(v, list):
        return None
    return [x[:80] for x in v[:200] if isinstance(x, str)]


class PanelReporter:
    def __init__(self, daemon: Any) -> None:
        self.daemon = daemon
        self.path = _file(daemon.global_ledger.root)
        self._stop = threading.Event()
        self._sent: Optional[str] = None  # digest of the last report taken
        self._at = float("-inf")  # when we last tried
        self._wait = 0.0  # extra wait after a failure
        self._status: Optional[int] = None  # of the last report
        self._reported: Optional[str] = None  # when the panel last took one
        self._asked_at = float("-inf")
        self._main: Optional[List[str]] = None  # the owner's main projects

    def start(self) -> None:
        threading.Thread(target=self._loop, name="panel", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(_TICK_SEC):
            for step in (self.orders, self.tick):
                try:
                    step()
                except Exception as e:  # noqa: BLE001 — the panel must never cost the daemon anything
                    _log(f"panel: {e}")

    def tick(self, now: Optional[float] = None) -> Optional[int]:
        """→ the status of the report sent, or None when none was due."""
        now = time.monotonic() if now is None else now
        cred = _load(self.path)
        if cred is None:
            self._sent, self._at, self._wait = None, float("-inf"), 0.0
            return None
        if now - self._at < self._wait:
            return None
        body = snapshot(self.daemon, cred["key"])
        digest = hashlib.sha256(
            (cred["machine_id"] + json.dumps(body, sort_keys=True)).encode("utf-8")
        ).hexdigest()
        if digest == self._sent and now - self._at < _BEAT_SEC:
            return None
        code, answer = _call(cred, "POST", "/api/machine/snapshot", body)
        self._at, self._status = now, code
        if code == 200:
            self._reported = _iso_now()
            self._main = _names(answer.get("main"))
            self._sent, self._wait = digest, _MIN_GAP_SEC
        elif code == 401:
            _log("panel: this machine was removed from the panel; reporting ends")
            self.path.unlink(missing_ok=True)
        elif code == 409:
            self._wait = _TICK_SEC * 2  # the link has not been opened yet
        else:
            self._wait = min(max(self._wait, _MIN_GAP_SEC) * 2, _BEAT_SEC)
            _log(f"panel: report failed ({code} {answer.get('error', '')})")
        return code

    def orders(self, now: Optional[float] = None) -> List[str]:
        """Handovers the owner ended at the panel → what came of each."""
        now = time.monotonic() if now is None else now
        held = self.daemon.services.handovers.ids()
        cred = _load(self.path) if held else None
        if cred is None or self._status != 200 or now - self._asked_at < _ORDERS_SEC:
            return []
        self._asked_at = now
        code, answer = _call(cred, "POST", "/api/machine/orders", {})
        rows = answer.get("orders") if code == 200 else None
        done = []
        for o in rows if isinstance(rows, list) else []:
            if not isinstance(o, dict) or not isinstance(o.get("id"), str):
                continue
            wanted = o.get("handover")
            key = held.get(wanted) if isinstance(wanted, str) else None
            result = "already_ended"
            if key is not None:
                _log(f"panel: the owner ended the handover of {key}")
                status, r = self.daemon.services.cancel(key, wanted)
                if status == 200:
                    result = "started" if r["started"] else "returned"
                    if r["wanted"] and not r["started"]:
                        result = "not_started"
            done.append(result)
            _call(
                cred,
                "POST",
                "/api/machine/orders/result",
                {"id": o["id"], "result": result},
            )
        if done:
            self._wait = 0.0  # the page is waiting to see it
        return done

    def state(self) -> Dict[str, Any]:
        on = _load(self.path) is not None
        return {
            "connected": on and self._status == 200,
            "waiting": on and self._status in (None, 409),
            "reported_at": self._reported if on else None,
            "url": PANEL_URL,
            "main": self._main if on else None,
        }


def connect(root: Path) -> Tuple[Optional[str], str]:
    """A one-time link that connects this machine, or adds a passkey to it.
    → (link, "") or (None, what went wrong)."""
    path = _file(root)
    cred = _load(path)
    if cred is None:
        cred = {"machine_id": secrets.token_hex(12), "key": secrets.token_urlsafe(32)}
        if os.environ.get("MESHKORE_PANEL_URL"):
            cred["url"] = os.environ["MESHKORE_PANEL_URL"].rstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Created private: the key is never readable by others, not even briefly.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(cred) + "\n")
    word = secrets.token_urlsafe(32)
    digest = hashlib.sha256(word.encode()).hexdigest()
    status, answer = _call(cred, "POST", "/api/machine/pair", {"code_hash": digest})
    if status == 401:
        path.unlink(missing_ok=True)
        return None, "This machine had been removed from the panel. Try again."
    if status != 200:
        return None, f"The panel did not answer ({answer.get('error') or status})."
    return f"{cred.get('url') or PANEL_URL}/#code={word}", ""


def disconnect(root: Path) -> str:
    """→ "" once this machine and its data are gone, or what went wrong."""
    path = _file(root)
    cred = _load(path)
    if cred is not None:
        code, answer = _call(cred, "DELETE", "/api/machine")
        if code not in (200, 401):
            return f"Could not disconnect ({answer.get('error') or code}). Nothing changed."
        path.unlink(missing_ok=True)
    return ""


def panel_cli(action: str, root: Optional[Path] = None, open_page: bool = True) -> int:
    """`daemon.py panel [off]`. Works on the file alone; a running daemon sees it."""
    root = root or GlobalLedger().root
    if action == "off":
        error = disconnect(root)
        print(error or "Disconnected: this machine is not in the panel.")
        return 1 if error else 0
    link, error = connect(root)
    if link is None:
        print(error)
        return 1
    print(
        "Opening the panel: create your passkey there. The link works once, for 10 minutes."
    )
    if not open_page or not webbrowser.open(link):
        print(link)
    return 0


def panel_http(daemon: Any, method: str, path: str) -> Tuple[int, Dict[str, Any]]:
    root = daemon.global_ledger.root
    if method == "GET" and path == "/panel":
        return 200, daemon.panel.state()
    if method == "POST" and path == "/panel/pair":
        link, error = connect(root)
        return (200, {"link": link}) if link else (502, {"error": error})
    if method == "DELETE" and path == "/panel":
        error = disconnect(root)
        return (502, {"error": error}) if error else (200, {"ok": True})
    return 404, {"error": "not found", "path": path}
