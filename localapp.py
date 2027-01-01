"""localapp.py — the key a local app uses to see and drive this machine's services.

Initiative `machine-services`, task MSV-4. The menu bar app needs the services
and nothing else, so it does not get the portal token (chats, credentials,
agents, every project). `<ledger>/local-app.json` (0600) says where the daemon
listens and holds a key that opens only `allowed()`:

* read the services and the panel's state;
* start, stop, restart and always-on, for services that are already defined;
* take a service, give it back, or end somebody's hold on it (`handover.py`);
* connect this machine to the panel, and disconnect it.

It cannot define or delete a service: a definition is a command, and choosing
commands stays with the portal token.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any, Optional

_DRIVE_RE = re.compile(
    r"^/services/[^?#]+/(start|stop|restart|always-on|take|release|cancel|replace)$"
)


def allowed(method: str, path: str) -> bool:
    if method == "GET":
        return path in ("/services", "/panel") or path.startswith("/services/")
    if method == "POST":
        return path == "/panel/pair" or bool(_DRIVE_RE.match(path))
    return method == "DELETE" and path == "/panel"


class LocalAppKey:
    def __init__(self, ledger_root: Path) -> None:
        self.path = ledger_root / "local-app.json"
        self._key: Optional[str] = None

    def publish(self, port: int, tls: bool) -> None:
        """Once the port is ours. The key outlives restarts; the address may not."""
        try:
            self._key = (
                str(json.loads(self.path.read_text(encoding="utf-8"))["key"]) or None
            )
        except (OSError, ValueError, KeyError, TypeError):
            self._key = None
        self._key = self._key or secrets.token_urlsafe(32)
        body = {"port": port, "tls": tls, "key": self._key}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(body) + "\n")
        os.replace(tmp, self.path)

    def opens(self, presented: Any, method: str, path: str) -> bool:
        return bool(
            self._key
            and presented
            and allowed(method, path)
            and hmac.compare_digest(
                str(presented).encode("utf-8"), self._key.encode("utf-8")
            )
        )
