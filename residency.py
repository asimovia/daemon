"""residency.py — one daemon under launchd, never two (MSV-1).

`make install` gives the daemon a launchd job with KeepAlive. If a daemon is
already serving this home outside that job (started by hand, or detached by an
update from before MSV-1), the launchd copy cannot bind. It used to die with a
traceback and be started again every 10 s: 69 000 runs and a 190 MB log before
anyone noticed, while the real daemon ran with nobody to bring it back.

Now the launchd copy waits quietly and takes over when the other one ends."""

from __future__ import annotations

import http.client
import json
import os
import ssl
import sys
import time
from typing import Optional

from paths import Paths
from utils import _log

LAUNCHD_LABEL = "com.meshkore.daemon"
_STANDBY_POLL_SEC = 3.0
_STANDBY_MISSES = 3  # an update restarts the daemon in well under 9 s


def under_launchd() -> bool:
    """Are we launchd's own child? The variable alone is not enough: every
    process a launchd daemon starts inherits it."""
    return (
        os.environ.get("XPC_SERVICE_NAME") == LAUNCHD_LABEL
        and hasattr(os, "getppid")
        and os.getppid() == 1
    )


def serving_daemon(port: int, timeout: float = 2.0) -> Optional[str]:
    """The version of the MeshKore daemon answering on this port, or None."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for conn in (
        http.client.HTTPSConnection("127.0.0.1", port, timeout=timeout, context=ctx),
        http.client.HTTPConnection("127.0.0.1", port, timeout=timeout),
    ):
        try:
            conn.request("GET", "/health", headers={"Connection": "close"})
            body = json.loads(conn.getresponse().read(1 << 20))
            version = str(body.get("version") or "") if isinstance(body, dict) else ""
            if version.startswith("py-"):
                return version
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
    return None


def wait_if_already_served(paths: Paths, port: Optional[int]) -> None:
    """Return at once in the normal case. Under launchd with another daemon on
    our port: wait for it to end, then start over from the file on disk (it may
    have been updated meanwhile)."""
    if not under_launchd():
        return
    if port is None:
        try:
            port = int(paths.port_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
    version = serving_daemon(port)
    if version is None:
        return
    _log(
        f"standby: another daemon ({version}) serves port {port} outside launchd "
        "— waiting to take over when it ends"
    )
    misses = 0
    while misses < _STANDBY_MISSES:
        time.sleep(_STANDBY_POLL_SEC)
        misses = 0 if serving_daemon(port) else misses + 1
    _log("standby: the other daemon ended — taking over")
    os.execv(sys.executable, [sys.executable, *sys.argv])
