"""claudeauth.py — sign Claude Code in from the cockpit (CCA1).

Claude Code's own login lives in the operator's keychain and expires; when it
does, every claude-code turn answers "Failed to authenticate: OAuth session
expired" and the operator has to find a terminal, run an interactive login and
paste a code (2026-10-20). Instead the cockpit drives `claude setup-token`
through the daemon:

    POST /clients/claude-code/login/start   → {url}   (the daemon starts the CLI)
    POST /clients/claude-code/login/finish  {code} → {stored, expires_at}
    POST /clients/claude-code/login/cancel
    POST /clients/claude-code/auth/forget
    GET  /clients/claude-code/auth          → what is stored + the CLI's own login

`setup-token` mints a one-year token for the operator's subscription. It is
kept in the machine-global credentials directory (0600, never returned over
HTTP) and handed to every native-Anthropic claude-code turn as
`CLAUDE_CODE_OAUTH_TOKEN`. Revocable from the operator's claude.ai account;
"forget" drops it here and the CLI's own login applies again.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from clidrivers import driver_for
from fsatomic import atomic_write_text

_TOKEN_DAYS = 365
_LOGIN_TTL_S = 900  # an abandoned login is torn down after 15 min
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_OSC8_URL_RE = re.compile(r"\x1b\]8;[^;]*;(https://[^\x1b\x07]+)")
_PLAIN_URL_RE = re.compile(r"https://claude\.(?:com|ai)/[^\s\x1b\x07]+")
_OAUTH_TOKEN_RE = re.compile(r"sk-ant-oat\d*-[A-Za-z0-9_\-]{20,}")
_CODE_RE = re.compile(r"^[A-Za-z0-9_\-#.]{8,512}$")
_STATUS_TTL_S = 60.0


class ClaudeOAuthStore:
    """`<credentials>/claude-code-oauth.json` — {token, stored_at, expires_at}."""

    def __init__(self, ledger: Any) -> None:
        self.dir = Path(ledger.credentials_dir)

    @property
    def path(self) -> Path:
        return self.dir / "claude-code-oauth.json"

    def read(self) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not str(data.get("token") or "").strip():
            return None
        return data

    def token(self) -> Optional[str]:
        data = self.read()
        if not data:
            return None
        exp = str(data.get("expires_at") or "")
        if exp and exp < time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()):
            return None
        return str(data["token"]).strip()

    def write(self, token: str) -> Dict[str, Any]:
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        now = time.time()
        rec = {
            "token": token,
            "stored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "expires_at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + _TOKEN_DAYS * 86400)
            ),
        }
        atomic_write_text(self.path, json.dumps(rec) + "\n", fsync=True)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return rec

    def forget(self) -> bool:
        try:
            self.path.unlink()
            return True
        except OSError:
            return False


def _clean(raw: str) -> str:
    return _ANSI_RE.sub("", raw)


def find_login_url(raw: str) -> Optional[str]:
    """The authorize URL from setup-token's output (OSC-8 link first, so a
    narrow terminal's line wrapping cannot cut it)."""
    m = _OSC8_URL_RE.search(raw)
    if m and "oauth/authorize" in m.group(1):
        return m.group(1)
    m = _PLAIN_URL_RE.search(_clean(raw))
    return m.group(0) if m and "oauth/authorize" in m.group(0) else None


def find_token(raw: str) -> Optional[str]:
    m = _OAUTH_TOKEN_RE.search(_clean(raw).replace("\r", "").replace("\n", ""))
    return m.group(0) if m else None


class _LoginSession:
    """One `claude setup-token` under a pseudo-terminal."""

    def __init__(self, binary: str) -> None:
        import pty
        import struct
        import termios
        import fcntl

        pid, fd = pty.fork()
        if pid == 0:  # child
            env = dict(os.environ)
            env["BROWSER"] = "true"  # the cockpit opens the page, not the daemon
            env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
            try:
                os.execvpe(binary, [binary, "setup-token"], env)
            finally:
                os._exit(127)
        # A wide terminal: no wrapping inside the URL or the token.
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 1000, 0, 0))
        self.pid = pid
        self.fd = fd
        self.started = time.monotonic()
        self.buf = ""
        self._lock = threading.Lock()

    def pump(self, until: float, want) -> Optional[str]:
        """Read output until `want(buf)` returns a value or time runs out."""
        while time.monotonic() < until:
            r, _, _ = select.select([self.fd], [], [], 0.25)
            if r:
                try:
                    chunk = os.read(self.fd, 8192)
                except OSError:
                    chunk = b""
                if not chunk:
                    return want(self.buf)
                self.buf += chunk.decode("utf-8", "replace")
            hit = want(self.buf)
            if hit:
                return hit
        return want(self.buf)

    def send(self, text: str) -> None:
        os.write(self.fd, text.encode("utf-8"))

    def close(self) -> None:
        try:
            os.kill(self.pid, signal.SIGTERM)
        except OSError:
            pass
        pid = self.pid

        def _reap() -> None:
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass

        threading.Thread(target=_reap, daemon=True).start()
        try:
            os.close(self.fd)
        except OSError:
            pass


class ClaudeAuthMixin:
    """HTTP surface + the token the spawn path hands to claude-code."""

    _cca_session: Optional[_LoginSession] = None
    _cca_lock = threading.Lock()
    _cca_status: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)

    def _claude_oauth_store(self) -> ClaudeOAuthStore:
        return ClaudeOAuthStore(self.global_ledger)

    def resolve_claude_oauth_token(self) -> Optional[str]:
        try:
            return self._claude_oauth_store().token()
        except Exception:  # noqa: BLE001 — never break a spawn over this
            return None

    @staticmethod
    def _claude_binary() -> Optional[str]:
        try:
            return driver_for("claude-code").find_binary()
        except Exception:  # noqa: BLE001
            return shutil.which("claude")

    def _claude_cli_status(self) -> Optional[Dict[str, Any]]:
        at, cached = ClaudeAuthMixin._cca_status
        if cached is not None and time.monotonic() - at < _STATUS_TTL_S:
            return cached
        binary = self._claude_binary()
        if not binary:
            return None
        env = dict(os.environ)
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        try:
            out = subprocess.run(
                [binary, "auth", "status"],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
                cwd=str(Path.home()),
            ).stdout
            data = json.loads(out[out.index("{") :])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        st = {
            "logged_in": bool(data.get("loggedIn")),
            "method": data.get("authMethod"),
            "subscription": data.get("subscriptionType"),
        }
        ClaudeAuthMixin._cca_status = (time.monotonic(), st)
        return st

    def claude_auth_status_http(self) -> Tuple[int, Dict[str, Any]]:
        rec = self._claude_oauth_store().read()
        token_ok = bool(self.resolve_claude_oauth_token())
        cli = self._claude_cli_status()
        return 200, {
            "stored": token_ok,
            "stored_at": rec.get("stored_at") if rec else None,
            "expires_at": rec.get("expires_at") if rec else None,
            "expired": bool(rec) and not token_ok,
            "cli": cli,
            "signed_in": token_ok or bool(cli and cli.get("logged_in")),
            "login_in_progress": ClaudeAuthMixin._cca_session is not None,
        }

    def _cca_drop_session(self) -> None:
        sess = ClaudeAuthMixin._cca_session
        ClaudeAuthMixin._cca_session = None
        if sess is not None:
            sess.close()

    def claude_login_start_http(self) -> Tuple[int, Dict[str, Any]]:
        binary = self._claude_binary()
        if not binary:
            return 501, {"error": "Claude Code is not installed on this machine"}
        with ClaudeAuthMixin._cca_lock:
            old = ClaudeAuthMixin._cca_session
            if old is not None and time.monotonic() - old.started < _LOGIN_TTL_S:
                # A second click restarts it: the first page may be closed.
                self._cca_drop_session()
            elif old is not None:
                self._cca_drop_session()
            try:
                sess = _LoginSession(binary)
            except OSError as e:
                return 500, {"error": f"could not start the sign-in: {e}"}
            url = sess.pump(time.monotonic() + 30, find_login_url)
            if not url:
                sess.close()
                return 502, {"error": "Claude Code did not give a sign-in link"}
            ClaudeAuthMixin._cca_session = sess
        return 200, {"url": url}

    def claude_login_finish_http(
        self, body: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        code = str(body.get("code") or "").strip()
        if not _CODE_RE.match(code):
            return 400, {"error": "paste the code the sign-in page showed"}
        with ClaudeAuthMixin._cca_lock:
            sess = ClaudeAuthMixin._cca_session
            if sess is None or time.monotonic() - sess.started > _LOGIN_TTL_S:
                self._cca_drop_session()
                return 410, {"error": "the sign-in expired — start it again"}
            sess.send(code + "\r")
            token = sess.pump(time.monotonic() + 60, find_token)
            self._cca_drop_session()
        if not token:
            return 502, {
                "error": "Claude Code did not accept the code — start the sign-in again"
            }
        rec = self._claude_oauth_store().write(token)
        ClaudeAuthMixin._cca_status = (0.0, None)
        try:
            self.hub.broadcast(
                {"type": "clients.auth_changed", "client": "claude-code"}
            )
        except Exception:  # noqa: BLE001
            pass
        return 200, {"stored": True, "expires_at": rec["expires_at"]}

    def claude_login_cancel_http(self) -> Tuple[int, Dict[str, Any]]:
        with ClaudeAuthMixin._cca_lock:
            self._cca_drop_session()
        return 200, {"cancelled": True}

    def claude_auth_forget_http(self) -> Tuple[int, Dict[str, Any]]:
        dropped = self._claude_oauth_store().forget()
        ClaudeAuthMixin._cca_status = (0.0, None)
        try:
            self.hub.broadcast(
                {"type": "clients.auth_changed", "client": "claude-code"}
            )
        except Exception:  # noqa: BLE001
            pass
        return 200, {"forgotten": dropped}
