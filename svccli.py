"""svccli.py — the machine's services for agents: a command and an MCP server.

Initiative `machine-services`, tasks MSV-3 and MSV-10.

    daemon.py services                        what runs here, and who holds what
    daemon.py services take <service> [--reason …] [--keep]
    daemon.py services release <service>
    daemon.py services mcp                    the same, as MCP over stdio

`<service>` is a key (`machine/torrent-spider`), an id or a name. The daemon
writes `<ledger>/bin/services`, a short way to call this from any folder.

Everything goes to the running daemon with the local app's limited key
(`localapp.py`): it can drive services that exist, and never define one.
"""

from __future__ import annotations

import http.client
import json
import os
import shlex
import socket
import ssl
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from constants import DAEMON_VERSION
from globalledger import GlobalLedger
from handover import claude_session

_CERT_NAME = "daemon.meshkore.com"
_USAGE = """usage:
  services                                       what runs here, and who holds what
  services take <service> [--reason …] [--keep]
  services release <service>
  services mcp                                   the same, as MCP over stdio"""


class CliError(Exception):
    pass


class _Loopback(http.client.HTTPSConnection):
    """127.0.0.1, with the certificate checked against the name it was issued for."""

    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = ssl.create_default_context().wrap_socket(
            raw, server_hostname=_CERT_NAME
        )


def call(method: str, path: str, body: Any = None) -> Dict[str, Any]:
    try:
        info = json.loads(
            (GlobalLedger().root / "local-app.json").read_text(encoding="utf-8")
        )
        kind = _Loopback if info["tls"] else http.client.HTTPConnection
        conn = kind("127.0.0.1", int(info["port"]), timeout=60)
        conn.request(
            method,
            path,
            None if body is None else json.dumps(body),
            {
                "Authorization": f"Bearer {info['key']}",
                "Content-Type": "application/json",
            },
        )
        r = conn.getresponse()
        data = json.loads(r.read())
    except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
        raise CliError(f"the daemon did not answer ({type(e).__name__})") from e
    if r.status >= 300:
        raise CliError(str(data.get("error") or f"HTTP {r.status}"))
    return data


def who(**given: Any) -> Dict[str, Any]:
    """This agent's session, from the process that runs it."""
    env = os.environ
    pid: Optional[int] = None
    for candidate in (env.get("CLAUDE_PID"), os.getppid()):
        if candidate and str(candidate).isdigit() and claude_session(int(candidate)):
            pid = int(candidate)
            break
    s = claude_session(pid) if pid else {}
    session = s.get("sessionId") or env.get("CLAUDE_CODE_SESSION_ID")
    me: Dict[str, Any] = {
        "agent": "Claude Code" if session else "",
        "session": session or "",
        "host_session": s.get("hostSessionId")
        or env.get("CLAUDE_CODE_HOST_SESSION_ID")
        or "",
        "pid": pid,
        "project": _project(),
    }
    if given.get("session"):
        # Somebody else says who they are: nothing of this process is theirs.
        me.update(agent="", host_session="", pid=None)
    me.update({k: v for k, v in given.items() if v})
    if not me["session"]:
        raise CliError(
            "say who takes it: --agent <name> --session <an id of your own>"
            " [--pid <your process>]"
        )
    return me


def _project() -> str:
    here = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    try:
        top = subprocess.run(
            ["git", "-C", here, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = ""
    return Path(top or here).name


def find(wanted: str) -> Dict[str, Any]:
    rows = call("GET", "/services")["services"]
    w = wanted.strip().casefold()
    for same in (
        lambda s: s["key"].casefold() == w,
        lambda s: str(s["id"]).casefold() == w,
        lambda s: str(s["name"]).casefold() == w,
    ):
        hits = [s for s in rows if same(s)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise CliError("several match: " + ", ".join(s["key"] for s in hits))
    raise CliError(f"no service called {wanted!r}")


def _act(service: str, action: str, body: Dict[str, Any]) -> Dict[str, Any]:
    key = urllib.parse.quote(find(service)["key"])
    return call("POST", f"/services/{key}/{action}", body)


def listing() -> str:
    out = []
    for s in call("GET", "/services")["services"]:
        h = s.get("handover")
        held = (
            f"  held by {h['agent'] or 'an agent'} ({h['project']}), session {h['holder']}"
            if h
            else ""
        )
        port = f" :{s['port']}" if s.get("port") else ""
        pin = " always-on" if s["always_on"] else ""
        out.append(f"{s['phase']:<10} {s['key']}  {s['name']}{port}{pin}{held}")
    return "\n".join(out) or "No services."


def take(service: str, keep: bool = False, **given: Any) -> str:
    r = _act(service, "take", {**who(**given), "keep": keep})
    return r.get("message") or "ok"


def release(service: str, **given: Any) -> str:
    me = who(**given)
    body = {k: me[k] for k in ("session", "host_session")}
    return _act(service, "release", body).get("message") or "ok"


# ── the command ──────────────────────────────────────────────────────────
def services_cli(args: List[str]) -> int:
    try:
        if not args or args == ["list"]:
            print(listing())
            return 0
        if args == ["mcp"]:
            serve(sys.stdin, sys.stdout)
            return 0
        action, rest = args[0], args[1:]
        words, given, keep = _options(rest)
        if action == "take" and len(words) == 1:
            print(take(words[0], keep, **given))
        elif action == "release" and len(words) == 1:
            print(release(words[0], **given))
        else:
            raise CliError(_USAGE)
    except CliError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def _options(rest: List[str]) -> Tuple[List[str], Dict[str, Any], bool]:
    words: List[str] = []
    given: Dict[str, Any] = {}
    keep = False
    it = iter(rest)
    for a in it:
        if a == "--keep":
            keep = True
        elif a in ("--reason", "--agent", "--session", "--project", "--pid"):
            v = next(it, None)
            if v is None or (a == "--pid" and not v.isdigit()):
                raise CliError(f"{a} needs a value")
            given[a[2:]] = int(v) if a == "--pid" else v
        elif a.startswith("-"):
            raise CliError(_USAGE)
        else:
            words.append(a)
    return words, given, keep


def install_launcher(root: Path) -> None:
    """`<ledger>/bin/services`, so that an agent needs no path to the daemon."""
    script = os.path.abspath(sys.argv[0])
    text = (
        "#!/bin/sh\n"
        f'exec {shlex.quote(sys.executable)} {shlex.quote(script)} services "$@"\n'
    )
    path = root / "bin" / "services"
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    except OSError:
        pass  # a convenience: the daemon works without it


# ── MCP over stdio ───────────────────────────────────────────────────────
_NAME = {"type": "string", "description": "Key, id or name of the service"}
_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "services_list",
        "description": "What runs on this machine: every service, how it is, its port and which agent holds it.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "service_take",
        "description": "Take a service before you stop, restart or replace it yourself. The daemon stops its own copy and leaves the service alone until you release it. Release it when you finish.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": _NAME,
                "reason": {"type": "string", "description": "What for, in a few words"},
                "keep": {
                    "type": "boolean",
                    "description": "Leave the daemon's copy running",
                },
            },
            "required": ["service"],
        },
    },
    {
        "name": "service_release",
        "description": "Give back a service you took. Stop your own copy first: the daemon starts its own, and does not touch yours.",
        "inputSchema": {
            "type": "object",
            "properties": {"service": _NAME},
            "required": ["service"],
        },
    },
]


def _tool(name: str, a: Dict[str, Any]) -> str:
    if name == "services_list":
        return listing()
    service = a.get("service")
    if not isinstance(service, str) or not service.strip():
        raise CliError("`service` is required")
    if name == "service_take":
        return take(service, a.get("keep") is True, reason=a.get("reason"))
    return release(service)


def answer(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
        return None  # a notification, or a reply to nothing we asked
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    out: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
    method = msg["method"]
    if method == "initialize":
        out["result"] = {
            "protocolVersion": params.get("protocolVersion") or "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "machine-services", "version": DAEMON_VERSION},
        }
    elif method == "ping":
        out["result"] = {}
    elif method == "tools/list":
        out["result"] = {"tools": _TOOLS}
    elif method == "tools/call" and params.get("name") in {t["name"] for t in _TOOLS}:
        try:
            text, bad = _tool(params["name"], params.get("arguments") or {}), False
        except CliError as e:
            text, bad = str(e), True
        out["result"] = {"content": [{"type": "text", "text": text}], "isError": bad}
    else:
        out["error"] = {"code": -32601, "message": "not supported"}
    return out


def serve(lines: Any, out: Any) -> None:
    for line in lines:
        try:
            reply = answer(json.loads(line))
        except ValueError:
            reply = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "bad JSON"},
            }
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False) + "\n")
            out.flush()
