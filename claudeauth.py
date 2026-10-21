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
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from clidrivers import driver_for
from fsatomic import atomic_write_text
from utils import _log

_TOKEN_DAYS = 365
_LOGIN_TTL_S = 900  # an abandoned login is torn down after 15 min
# CSI, OSC (links, titles), charset switches and stray control bytes.
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|[\x00-\x08\x0b-\x0c\x0e-\x1f]"
)
_OSC8_URL_RE = re.compile(r"\x1b\]8;[^;]*;(https://[^\x1b\x07]+)")
_PLAIN_URL_RE = re.compile(r"https://claude\.(?:com|ai)/[^\s\x1b\x07]+")
_OAUTH_TOKEN_RE = re.compile(r"sk-ant-[a-z]{2,8}\d*-[A-Za-z0-9_\-]{20,}")
_LONG_RUN_RE = re.compile(r"[A-Za-z0-9_\-]{24,}")
_CODE_RE = re.compile(r"^[A-Za-z0-9_\-#.]{8,512}$")
_STATUS_TTL_S = 60.0
_CLI_ERROR_RE = re.compile(
    r"(OAuth error[^\n]*|Error:[^\n]*|Invalid[^\n]*code[^\n]*)", re.I
)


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


def masked_tail(raw: str, limit: int = 1500) -> str:
    """CCA3 — what the CLI printed, for the log: anything long enough to be a
    token or a code becomes `abcd…(n)`; plain text stays readable."""
    txt = _clean(raw)[-limit:]
    return _LONG_RUN_RE.sub(lambda m: f"{m.group(0)[:4]}…({len(m.group(0))})", txt)


def cli_error(raw: str) -> str:
    """The CLI's own error line, if it printed one (never a token)."""
    m = _CLI_ERROR_RE.search(_clean(raw))
    return _OAUTH_TOKEN_RE.sub("[token]", m.group(1).strip())[:160] if m else ""


class _LoginSession:
    """One `claude setup-token`: stdin on a pseudo-terminal (its code prompt
    needs raw mode), stdout on a plain pipe.

    CCA2 (2026-10-21) — with stdout on the terminal too, Claude Code's TUI
    redraws only the cells that change: "Request failed" arrived as
    "Requst failed", and the token could arrive with characters missing, so
    the operator's sign-in hung on "Connecting…". On a pipe it writes whole
    frames as plain text."""

    def __init__(self, binary: str) -> None:
        import pty

        master, slave = pty.openpty()
        env = dict(os.environ)
        env["BROWSER"] = "true"  # the cockpit opens the page, not the daemon
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        try:
            self.proc = subprocess.Popen(
                [binary, "setup-token"],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=str(Path.home()),
                start_new_session=True,
            )
        finally:
            os.close(slave)
        self.pid = self.proc.pid
        self.fd = master
        self.out = self.proc.stdout.fileno()  # type: ignore[union-attr]
        self.started = time.monotonic()
        self.buf = ""

    def pump(self, until: float, want) -> Optional[str]:
        """Read output until `want(buf)` returns a value or time runs out."""
        while time.monotonic() < until:
            r, _, _ = select.select([self.out], [], [], 0.25)
            if r:
                try:
                    chunk = os.read(self.out, 8192)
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
        proc = self.proc
        try:
            proc.terminate()
        except OSError:
            pass

        def _reap() -> None:
            try:
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_reap, daemon=True).start()
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            proc.stdout.close()  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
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
        # A copied code can pick up a line break or spaces on the way.
        code = "".join(str(body.get("code") or "").split())
        if not _CODE_RE.match(code):
            return 400, {"error": "paste the code the sign-in page showed"}
        with ClaudeAuthMixin._cca_lock:
            sess = ClaudeAuthMixin._cca_session
            if sess is None or time.monotonic() - sess.started > _LOGIN_TTL_S:
                self._cca_drop_session()
                return 410, {"error": "the sign-in expired — start it again"}
            before = len(sess.buf)
            # CCA3 — the code and Enter must be separate writes. In one write
            # a long code reads as a paste and Claude Code keeps the Enter as
            # part of it: nothing is submitted (both live attempts, 2026-10-21;
            # a 24-character test code did not show it, a real ~90 one does).
            sess.send(code)
            time.sleep(0.6)
            sess.send("\r")

            def outcome(buf: str) -> Optional[str]:
                tail = buf[before:]
                if find_token(tail):
                    return find_token(tail)
                return "!error" if cli_error(tail) else None

            got = sess.pump(time.monotonic() + 90, outcome)
            tail_out = sess.buf[before:]
            said = cli_error(tail_out)
            self._cca_drop_session()
        token = got if got and got != "!error" else None
        if not token:
            _log(
                f"claude sign-in: no token ({said or 'no answer from the CLI in 60 s'})"
            )
            _log(f"claude sign-in: CLI said after the code: {masked_tail(tail_out)!r}")
            reason = (
                f"Claude Code said: {said}." if said else "Claude Code did not answer."
            )
            return 502, {"error": f"{reason} The code was not accepted"}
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
