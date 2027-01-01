"""panel.py — what this machine shows at projects.meshkore.com.

Initiative `machine-services`, task MSV-5. The list of services (`services.py`)
is only reachable on this machine; the panel lets its owner read it from
anywhere, behind a passkey.

* **Nothing is sent until the owner asks.** `daemon.py panel` creates this
  machine's key in `<ledger>/panel.json` (0600), asks the panel for a one-time
  link and opens it in the browser. Without that file this module does nothing.
* **Outbound only.** The daemon calls the panel; an answer is never an order.
* **What leaves the machine** is `snapshot()` and nothing else: project and
  service names, phase, port, link, and whether it is always-on. Never commands,
  paths, notes, logs, errors, process ids or keys.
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
from typing import Any, Dict, Optional, Tuple

from constants import DAEMON_VERSION
from globalledger import GlobalLedger
from utils import _log

PANEL_URL = "https://projects.meshkore.com"
_TICK_SEC = 5.0
_MIN_GAP_SEC = 20.0
_BEAT_SEC = 300.0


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


def _page(s: Dict[str, Any]) -> Optional[str]:
    """The link of a service: its own, or the page it serves on this machine. A
    health path other than `/` is an endpoint, not a page."""
    if s.get("link"):
        return s["link"]
    h = s.get("health") or {}
    if s.get("port") and h.get("type") in ("http", "https") and h.get("path") == "/":
        return f"{h['type']}://localhost:{s['port']}/"
    return None


def snapshot(daemon: Any, salt: str) -> Dict[str, Any]:
    names = {
        str(p.get("id")): str(p.get("name") or p.get("id"))
        for p in daemon.global_ledger.load_projects().get("projects") or []
    }

    def ref(key: Optional[str]) -> Optional[str]:
        # A project id may come from a folder path, so ids leave as opaque tags.
        if not key:
            return None
        return hashlib.sha256(f"{salt}:{key}".encode()).hexdigest()[:20]

    def project(name: str) -> str:
        if name == "machine":
            return ""
        return names.get(name, name)

    rows = [
        {
            "key": ref(s["key"]),
            "name": s["name"],
            "project": project(s["project"]),
            "phase": s["phase"],
            "managed": s["kind"] == "managed",
            "always_on": s["always_on"],
            "port": s.get("port"),
            "parent": ref(s.get("parent")),
            "link": _page(s),
        }
        for s in daemon.services.list()["services"]
    ]
    return {
        "daemon": DAEMON_VERSION,
        "projects": [names[i] for i in daemon._registry.ids() if i in names],
        "services": rows,
    }


class PanelReporter:
    def __init__(self, daemon: Any) -> None:
        self.daemon = daemon
        self.path = _file(daemon.global_ledger.root)
        self._stop = threading.Event()
        self._sent: Optional[str] = None  # digest of the last report taken
        self._at = float("-inf")  # when we last tried
        self._wait = 0.0  # extra wait after a failure

    def start(self) -> None:
        threading.Thread(target=self._loop, name="panel", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(_TICK_SEC):
            try:
                self.tick()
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
        self._at = now
        if code == 200:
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


def panel_cli(action: str, root: Optional[Path] = None, open_page: bool = True) -> int:
    """`daemon.py panel [off]`. Works on the file alone; a running daemon sees it."""
    path = _file(root or GlobalLedger().root)
    cred = _load(path)
    if action == "off":
        if cred is None:
            print("This machine is not connected to the panel.")
            return 0
        code, answer = _call(cred, "DELETE", "/api/machine")
        if code not in (200, 401):
            print(
                f"Could not disconnect ({answer.get('error') or code}). Nothing changed."
            )
            return 1
        path.unlink(missing_ok=True)
        print("Disconnected: this machine and its data are gone from the panel.")
        return 0
    if cred is None:
        cred = {"machine_id": secrets.token_hex(12), "key": secrets.token_urlsafe(32)}
        if os.environ.get("MESHKORE_PANEL_URL"):
            cred["url"] = os.environ["MESHKORE_PANEL_URL"].rstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Created private: the key is never readable by others, not even briefly.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(cred) + "\n")
    code_word = secrets.token_urlsafe(32)
    status, answer = _call(
        cred,
        "POST",
        "/api/machine/pair",
        {"code_hash": hashlib.sha256(code_word.encode()).hexdigest()},
    )
    if status == 401:
        path.unlink(missing_ok=True)
        print("This machine had been removed from the panel. Run the command again.")
        return 1
    if status != 200:
        print(f"The panel did not answer ({answer.get('error') or status}). Try again.")
        return 1
    link = f"{cred.get('url') or PANEL_URL}/#code={code_word}"
    print(
        "Opening the panel: create your passkey there. The link works once, for 10 minutes."
    )
    if not open_page or not webbrowser.open(link):
        print(link)
    return 0
