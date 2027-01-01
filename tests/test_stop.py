"""A stop ends the process even while a client keeps its connection in use."""

from __future__ import annotations

import http.client
import os
import signal
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import pytest

DAEMON = Path(__file__).resolve().parent.parent / "daemon.py"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_an_open_connection_does_not_hold_the_process(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    root = tmp_path / "proj"
    root.mkdir()
    env = {**os.environ, "MESHKORE_GLOBAL_ROOT": str(tmp_path / "ledger")}
    subprocess.run(
        [sys.executable, str(DAEMON), "init", "--root", str(root), "--name", "p"],
        env=env,
        check=True,
        capture_output=True,
        timeout=60,
    )
    with (tmp_path / "out").open("wb") as out:
        p = subprocess.Popen(
            [sys.executable, str(DAEMON), "--root", str(root), "--port", str(port)],
            env=env,
            stdout=out,
            stderr=out,
        )
    conn = None
    try:
        for _ in range(150):
            try:
                tls = (
                    (tmp_path / "ledger" / "local-app.json")
                    .read_text(encoding="utf-8")
                    .count('"tls": true')
                )
                conn = (
                    http.client.HTTPSConnection(
                        "127.0.0.1",
                        port,
                        timeout=5,
                        context=ssl._create_unverified_context(),
                    )
                    if tls
                    else http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                )
                conn.request("GET", "/health")
                conn.getresponse().read()
                break
            except OSError:
                time.sleep(0.2)
        assert conn is not None and conn.sock is not None, "the connection is kept open"
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=15) == 0
        assert b"stopped cleanly" in (tmp_path / "out").read_bytes()
    finally:
        if conn is not None:
            conn.close()
        if p.poll() is None:
            p.kill()
