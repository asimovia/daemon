"""TLS1 — the loopback certificate renews itself before it expires.

2026-10-21: the bundled `daemon.meshkore.com` cert expired; the daemon kept
answering but every browser refused it and the cockpit reported "The daemon is
not running". These tests use throw-away self-signed certs.
"""

from __future__ import annotations

import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tlsrenew  # noqa: E402
from tlsrenew import cert_days_left, refresh_tls_if_expiring, reload_live_context  # noqa: E402

SRC = "https://cdn.example/reference/cluster/scripts/daemon.py"


def _mint(d: Path, days: int, name: str) -> Dict[str, bytes]:
    d.mkdir(parents=True, exist_ok=True)
    c, k = d / f"{name}.crt", d / f"{name}.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-keyout",
            str(k),
            "-out",
            str(c),
            "-days",
            str(days),
            "-subj",
            "/CN=daemon.meshkore.com",
        ],
        check=True,
        capture_output=True,
    )
    return {"chain": c.read_bytes(), "key": k.read_bytes()}


def _install(tls: Path, pair: Dict[str, bytes]) -> None:
    tls.mkdir(parents=True, exist_ok=True)
    (tls / "fullchain.pem").write_bytes(pair["chain"])
    (tls / "privkey.pem").write_bytes(pair["key"])


def _serve(monkeypatch: Any, files: Dict[str, bytes]) -> list:
    calls: list = []

    def fake(url: str, **_k: Any) -> bytes:
        calls.append(url)
        return files[url.rsplit("/", 1)[-1]]

    monkeypatch.setattr(tlsrenew, "fetch_bytes", fake)
    return calls


def test_a_cert_far_from_expiry_is_left_alone(tmp_path: Path, monkeypatch: Any) -> None:
    _install(tmp_path / "tls", _mint(tmp_path / "m", 80, "cur"))
    calls = _serve(monkeypatch, {})
    assert refresh_tls_if_expiring(tmp_path / "tls", SRC) is False
    assert calls == []  # no network when there is nothing to do


def test_an_expiring_cert_is_swapped_for_the_published_one(
    tmp_path: Path, monkeypatch: Any
) -> None:
    tls = tmp_path / "tls"
    _install(tls, _mint(tmp_path / "m", 3, "old"))
    new = _mint(tmp_path / "m", 90, "new")
    calls = _serve(
        monkeypatch, {"fullchain.pem": new["chain"], "privkey.pem": new["key"]}
    )
    assert refresh_tls_if_expiring(tls, SRC) is True
    assert calls[0] == "https://cdn.example/reference/cluster/scripts/tls/fullchain.pem"
    assert (tls / "fullchain.pem").read_bytes() == new["chain"]
    assert cert_days_left(tls / "fullchain.pem") > 80


def test_a_mismatched_pair_never_replaces_a_working_cert(
    tmp_path: Path, monkeypatch: Any
) -> None:
    tls = tmp_path / "tls"
    old = _mint(tmp_path / "m", 3, "old")
    _install(tls, old)
    a, b = _mint(tmp_path / "m", 90, "a"), _mint(tmp_path / "m", 90, "b")
    _serve(monkeypatch, {"fullchain.pem": a["chain"], "privkey.pem": b["key"]})
    assert refresh_tls_if_expiring(tls, SRC) is False
    assert (tls / "privkey.pem").read_bytes() == old["key"]


def test_an_older_published_cert_is_ignored(tmp_path: Path, monkeypatch: Any) -> None:
    tls = tmp_path / "tls"
    _install(tls, _mint(tmp_path / "m", 10, "cur"))
    older = _mint(tmp_path / "m", 5, "older")
    _serve(monkeypatch, {"fullchain.pem": older["chain"], "privkey.pem": older["key"]})
    assert refresh_tls_if_expiring(tls, SRC) is False


def test_html_from_the_cdn_is_not_a_certificate(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The CDN answered `tls/` with the cockpit's index.html (200)."""
    tls = tmp_path / "tls"
    _install(tls, _mint(tmp_path / "m", 3, "old"))
    _serve(
        monkeypatch,
        {"fullchain.pem": b"<!DOCTYPE html>", "privkey.pem": b"<!DOCTYPE html>"},
    )
    assert refresh_tls_if_expiring(tls, SRC) is False


def test_the_live_listener_takes_the_renewed_cert(tmp_path: Path) -> None:
    tls = tmp_path / "tls"
    _install(tls, _mint(tmp_path / "m", 90, "new"))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    assert reload_live_context(ctx, tls) is True
    assert reload_live_context(None, tls) is False


@pytest.mark.parametrize("days", [-1])
def test_an_expired_cert_reads_negative(tmp_path: Path, days: int) -> None:
    pair = _mint(tmp_path / "m", 1, "x")
    _install(tmp_path / "tls", pair)
    assert (
        cert_days_left(
            tmp_path / "tls" / "fullchain.pem",
            now=__import__("time").time() + 3 * 86400,
        )
        < 0
    )
