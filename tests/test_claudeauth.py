"""CCA1 — sign Claude Code in from the cockpit.

2026-10-20: the CLI's keychain login expired and every claude-code turn
answered "Failed to authenticate"; the operator had to find a terminal, run
an interactive login and paste a code by hand. The daemon now drives
`claude setup-token` and keeps the one-year token. These tests run that flow
end to end against a stand-in CLI that behaves like the real one (an OSC-8
sign-in link, a "Paste code here" prompt, the token on success).
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import claudeauth  # noqa: E402
from claudeauth import ClaudeAuthMixin, find_login_url, find_token  # noqa: E402

URL = (
    "https://claude.com/cai/oauth/authorize?code=true&client_id=x"
    "&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback&state=s"
)
TOKEN = "sk-ant-oat01-" + "A" * 60

FAKE_CLI = f"""#!/usr/bin/env python3
import sys
if sys.argv[1:] == ["auth", "status"]:
    print('{{"loggedIn": false, "authMethod": "none"}}'); sys.exit(0)
print("Welcome to Claude Code")
print("\\x1b]8;id=1;{URL}\\x1b\\\\{URL[:40]}\\x1b]8;;\\x1b\\\\")
sys.stdout.write("Paste code here if prompted > "); sys.stdout.flush()
code = sys.stdin.readline().strip()
if code == "good-code#state":
    print("Your OAuth token (valid for 1 year):")
    print("{TOKEN}")
else:
    print("OAuth error: invalid code")
"""


class _Ledger:
    def __init__(self, d: Path) -> None:
        self.credentials_dir = d


class _Hub:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def broadcast(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)


class _Svc(ClaudeAuthMixin):
    def __init__(self, tmp: Path) -> None:
        self.global_ledger = _Ledger(tmp / "creds")
        self.hub = _Hub()


@pytest.fixture()
def svc(tmp_path: Path, monkeypatch: Any) -> _Svc:
    cli = tmp_path / "claude"
    cli.write_text(FAKE_CLI)
    cli.chmod(0o755)
    monkeypatch.setattr(
        ClaudeAuthMixin, "_claude_binary", staticmethod(lambda: str(cli))
    )
    ClaudeAuthMixin._cca_session = None
    ClaudeAuthMixin._cca_status = (0.0, None)
    return _Svc(tmp_path)


def test_the_link_is_read_whole_from_the_terminal_hyperlink() -> None:
    raw = f"Browser didn't open?\x1b]8;id=1;{URL}\x1b\\{URL[:30]}\x1b]8;;\x1b\\"
    assert find_login_url(raw) == URL


def test_the_token_survives_ansi_and_line_breaks() -> None:
    raw = f"\x1b[32mtoken:\x1b[0m\r\n{TOKEN[:30]}\r\n{TOKEN[30:]}\r\n"
    assert find_token(raw) == TOKEN


def test_sign_in_from_the_cockpit_stores_the_token(svc: _Svc) -> None:
    code, body = svc.claude_login_start_http()
    assert code == 200 and body["url"] == URL
    code, body = svc.claude_login_finish_http({"code": "good-code#state"})
    assert code == 200 and body["stored"]
    assert svc.resolve_claude_oauth_token() == TOKEN
    path = svc._claude_oauth_store().path
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert any(e.get("type") == "clients.auth_changed" for e in svc.hub.events)
    status = svc.claude_auth_status_http()[1]
    assert (
        status["stored"]
        and status["signed_in"]
        and "token" not in json.dumps(status).lower().replace("stored", "")
    )


def test_a_rejected_code_stores_nothing(svc: _Svc) -> None:
    assert svc.claude_login_start_http()[0] == 200
    code, body = svc.claude_login_finish_http({"code": "wrong-code"})
    assert code == 502
    assert svc.resolve_claude_oauth_token() is None


def test_finishing_without_a_started_sign_in_is_refused(svc: _Svc) -> None:
    assert svc.claude_login_finish_http({"code": "good-code#state"})[0] == 410
    assert svc.claude_login_finish_http({"code": ""})[0] == 400


def test_an_expired_token_is_not_used_and_forget_drops_it(svc: _Svc) -> None:
    store = svc._claude_oauth_store()
    store.write(TOKEN)
    rec = json.loads(store.path.read_text())
    rec["expires_at"] = "2020-01-01T00:00:00Z"
    store.path.write_text(json.dumps(rec))
    assert svc.resolve_claude_oauth_token() is None
    assert svc.claude_auth_status_http()[1]["expired"] is True
    assert svc.claude_auth_forget_http()[1]["forgotten"] is True
    assert store.read() is None


def test_status_reports_the_cli_login_when_nothing_is_stored(svc: _Svc) -> None:
    st = svc.claude_auth_status_http()[1]
    assert (
        st["stored"] is False
        and st["cli"]["logged_in"] is False
        and st["signed_in"] is False
    )


def test_cancel_tears_the_cli_down(svc: _Svc) -> None:
    assert svc.claude_login_start_http()[0] == 200
    sess = ClaudeAuthMixin._cca_session
    assert sess is not None
    svc.claude_login_cancel_http()
    assert ClaudeAuthMixin._cca_session is None
    for _ in range(30):
        try:
            os.kill(sess.pid, 0)
        except OSError:
            break  # gone and reaped
        time.sleep(0.1)
    else:
        raise AssertionError("the sign-in CLI is still running")


def test_a_claude_code_turn_gets_the_stored_token(svc: _Svc, tmp_path: Path) -> None:
    """The spawn hands the stored token to native-Anthropic turns only."""
    svc._claude_oauth_store().write(TOKEN)
    src = (Path(claudeauth.__file__).parent / "runnerspawn.py").read_text()
    assert 'env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth' in src
    assert 'provider_id == "anthropic"' in src


def test_the_code_and_enter_go_as_separate_writes(svc: _Svc, monkeypatch: Any) -> None:
    """CCA3 — one write of a ~90-character code plus Enter is taken as a
    paste by Claude Code and never submitted."""
    assert svc.claude_login_start_http()[0] == 200
    sess = ClaudeAuthMixin._cca_session
    writes: List[str] = []
    real = sess.send

    def record(text: str) -> None:
        writes.append(text)
        real(text)

    monkeypatch.setattr(sess, "send", record)
    svc.claude_login_finish_http({"code": "good-code#state"})
    assert writes == ["good-code#state", "\r"]
