"""tlsrenew.py — keep the loopback TLS certificate alive (TLS1).

2026-10-21: the bundled `daemon.meshkore.com` certificate expired. The
daemon kept answering, but every browser refused the connection and the
cockpit said "The daemon is not running" on every machine. The cert was only
refreshed when a NEW daemon version was installed, and the CDN never served
the `tls/` files at all.

Now the daemon checks its own certificate at boot and on every version-watcher
tick. Within `RENEW_WITHIN_DAYS` of expiry it fetches the published bundle
(`<update-source dir>/tls/{fullchain,privkey}.pem`), checks the pair loads and
lasts longer than the current one, swaps both files at once and reloads the
live TLS context — no restart, no new version needed.
"""

from __future__ import annotations

import os
import ssl
import tempfile
import time
from pathlib import Path
from typing import Optional

from constants import DAEMON_VERSION
from fsatomic import atomic_write_text
from nethttp import FetchError, fetch_bytes
from utils import _log

RENEW_WITHIN_DAYS = 21
DEFAULT_SOURCE = "https://architect.meshkore.com/reference/cluster/scripts/daemon.py"


def cert_days_left(cert: Path, now: Optional[float] = None) -> Optional[float]:
    """Days until `cert` expires (negative once expired), or None if unreadable."""
    try:
        info = ssl._ssl._test_decode_cert(str(cert))  # type: ignore[attr-defined]
        expires = ssl.cert_time_to_seconds(info["notAfter"])
    except Exception:  # noqa: BLE001 — an unreadable cert just means "unknown"
        return None
    return (expires - (now if now is not None else time.time())) / 86400.0


def _pair_loads(chain: bytes, key: bytes) -> Optional[float]:
    """Days left on `chain` if it loads together with `key`, else None."""
    with tempfile.TemporaryDirectory() as d:
        c, k = Path(d) / "fullchain.pem", Path(d) / "privkey.pem"
        c.write_bytes(chain)
        k.write_bytes(key)
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(c), str(k))
        except (ssl.SSLError, OSError):
            return None
        return cert_days_left(c)


def refresh_tls_if_expiring(
    tls_dir: Path,
    source_url: str = DEFAULT_SOURCE,
    *,
    label: str = "tls-refresh",
    timeout: float = 10.0,
    force: bool = False,
) -> bool:
    """Swap in the published bundle when the local cert is close to expiry.
    Returns True only when both files were replaced by a longer-lived pair."""
    cert, key = tls_dir / "fullchain.pem", tls_dir / "privkey.pem"
    left = cert_days_left(cert)
    if not force and left is not None and left > RENEW_WITHIN_DAYS:
        return False
    if not source_url.endswith("/daemon.py"):
        return False
    base = source_url[: -len("/daemon.py")] + "/tls"
    try:
        chain = fetch_bytes(
            f"{base}/fullchain.pem",
            label=label,
            version=DAEMON_VERSION,
            timeout=timeout,
        )
        pkey = fetch_bytes(
            f"{base}/privkey.pem", label=label, version=DAEMON_VERSION, timeout=timeout
        )
    except FetchError as e:
        _log(f"{label}: could not fetch the published certificate ({e})")
        return False
    if not (chain.startswith(b"-----BEGIN") and pkey.startswith(b"-----BEGIN")) or not (
        chain.isascii() and pkey.isascii()
    ):
        _log(f"{label}: the published certificate is not PEM — kept the current one")
        return False
    new_left = _pair_loads(chain, pkey)
    if new_left is None:
        _log(
            f"{label}: the published certificate and key do not match — kept the current one"
        )
        return False
    if left is not None and new_left <= left:
        _log(
            f"{label}: the published certificate is not newer ({new_left:.0f} days) — kept the current one"
        )
        return False
    tls_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(key, pkey.decode("ascii"), fsync=True)
    os.chmod(key, 0o600)
    atomic_write_text(cert, chain.decode("ascii"), fsync=True)
    os.chmod(cert, 0o644)
    _log(
        f"{label}: certificate renewed ({'unknown' if left is None else f'{left:.0f}'} → {new_left:.0f} days left)"
    )
    return True


def reload_live_context(ctx: Optional[ssl.SSLContext], tls_dir: Path) -> bool:
    """Load the renewed pair into the listening socket's context: new
    handshakes use it at once, open connections are untouched."""
    if ctx is None:
        return False
    try:
        ctx.load_cert_chain(
            str(tls_dir / "fullchain.pem"), str(tls_dir / "privkey.pem")
        )
        return True
    except (ssl.SSLError, OSError) as e:
        _log(f"tls-refresh: reload failed ({e}); the renewed cert applies on restart")
        return False
