"""test_nethttp_head.py — py-1.38.2: `fetch_head_bytes` truncates when the
origin ignores Range.

Cloudflare Pages answers `Range: bytes=0-8191` on daemon.py with a plain
200 and the full 1.2 MB body. The helper delegated to `fetch_bytes`, whose
contract is "raise on oversize", so every version-watcher tick logged
`response exceeds 8192 bytes` and the fleet's self-update had been dead
for months — only restarts (which fetch the whole file) updated anything.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import nethttp  # noqa: E402


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_head_is_truncated_when_range_is_ignored(monkeypatch) -> None:
    body = b'DAEMON_VERSION = "py-9.9.9"\n' + b"x" * 100_000
    seen = {}

    def fake_urlopen(req, timeout=0):
        seen["range"] = req.get_header("Range")
        return _Resp(body)

    monkeypatch.setattr(nethttp.urllib.request, "urlopen", fake_urlopen)
    head = nethttp.fetch_head_bytes("https://x.example/daemon.py", label="t", n=64)
    assert len(head) == 64
    assert head.startswith(b'DAEMON_VERSION = "py-9.9.9"')
    # The Range header is still sent — an origin that honours it saves the
    # transfer; one that does not is simply read up to `n`.
    assert seen["range"] == "bytes=0-63"


def test_head_still_refuses_non_http_schemes() -> None:
    import pytest

    with pytest.raises(nethttp.FetchError):
        nethttp.fetch_head_bytes("file:///etc/passwd", label="t", n=16)


def test_head_wraps_transport_errors(monkeypatch) -> None:
    import pytest

    def boom(req, timeout=0):
        raise OSError("no route")

    monkeypatch.setattr(nethttp.urllib.request, "urlopen", boom)
    with pytest.raises(nethttp.FetchError):
        nethttp.fetch_head_bytes("https://x.example/d.py", label="t", n=16)
