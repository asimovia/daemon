"""services.py — ServiceManager: everything that runs on this machine.

Initiative `machine-services`, task MSV-2. `jobs.py` answers "what does THIS
project run"; this module answers "what runs on this MACHINE, and which of it
must always be up".

Two kinds of service, one list (`GET /services`):

* **managed** — the daemon can start it. Either a project's job (key
  `<project>/<job>`, defined in that project's store) or a service defined for
  the machine alone (key `machine/<id>`), for things that belong to no project.
* **observed** — something else owns the process: launchd (`launchd: <label>`),
  another app, a parent service (`parent: <key>`). The daemon reports it and
  never starts, stops or duplicates it.

**Always-on** is a decision about a machine, so it is never read from a project:
it lives in `<ledger>/services.json` (machine-local, 0600), by service key. For
a project's job the command is fingerprinted when always-on is turned on; if
the definition changes later (a `git pull`, say) the job is NOT started until
the operator turns it on again.

Supervision, for always-on services only:

* an exit nobody asked for → start again after a growing wait (`_BACKOFF`);
* `_MAX_FAILURES` short runs in a row → `halted`, until somebody starts it;
* a stop somebody asked for (here or in the cockpit's Jobs tab) holds, also
  across a daemon restart or a reboot, until somebody starts it;
* already up without us (its port is taken, or its `process` check finds it) →
  `external`: leave it alone and look again later.

A service an agent has TAKEN (`handover.py`, MSV-10) is left alone: not
supervised, and every start, stop or change is refused until it is given back.

The process work itself (spawn in its own session, stop the whole group, adopt
after a daemon restart, logs) is `JobsRegistry`'s; machine services reuse it
with a different place for the definitions.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from fsatomic import atomic_write_text
from handover import Handovers, port_holders, same_session, started
from jobs import _JOB_ID_RE, JobsRegistry, _validate_health
from utils import _iso_now, _log

MACHINE = "machine"  # the "project" half of a machine service's key

_SVC_TICK_SEC = 2.0
_SVC_PROBE_SEC = 15.0
_SVC_ROTATE_SEC = 30.0
_BACKOFF = (2, 5, 15, 30, 60, 120, 300)  # seconds before retry 1, 2, 3…
_MAX_FAILURES = 8
_LINK_EVERY_SEC = 600.0
_STABLE_SEC = 60.0  # a run this long wipes the failure count
_EXTERNAL_RETRY_SEC = 30.0
# Reasons the jobs registry records for a stop a person (or an agent) asked for.
_ASKED = ("stopped", "stopping", "deleted")
_LAUNCHD_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _port_listening(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("localhost", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _ps(field: str) -> Dict[str, str]:
    out = subprocess.run(
        ["/bin/ps", "-axwwo", f"pid=,{field}="],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
    ).stdout
    rows = (line.strip().partition(" ") for line in out.splitlines())
    return {pid: text.strip() for pid, _, text in rows}


_INTERPRETER_RE = re.compile(
    r"^-?(python|node|bun|deno|ruby|perl|java|php|sh|bash|zsh|dash)[\d.]*$", re.I
)
_INLINE_CODE_RE = re.compile(r"^\S*\s+-\w*[ce]\b")  # `sh -c …`, `node -e …`


def _process_running(match: str) -> bool:
    """Is this program running? How an app with no port is seen.

    The text has to be in the program itself: the path of the executable, or the
    script an interpreter runs. A shell, an editor or a search that only mentions
    it is not the app."""
    try:
        commands = _ps("command")
        hits = {pid for pid, c in commands.items() if match in c}
        hits.discard(str(os.getpid()))
        if not hits:
            return False
        programs = _ps("comm")
    except (OSError, subprocess.SubprocessError):
        return False
    for pid in hits:
        program = programs.get(pid, "")
        if match in program:
            return True
        command = commands[pid]
        # argv[0] may hold spaces; the interpreters we know do not sit in such paths.
        if _INTERPRETER_RE.match(
            os.path.basename(program)
        ) and not _INLINE_CODE_RE.match(command):
            return True
    return False


def _taken(d: Dict[str, Any]) -> Optional[str]:
    """Why starting this service now would make a second one, or None."""
    health = d.get("health") or {}
    if health.get("type") == "process" and _process_running(health["match"]):
        return "it is already running, started by something else"
    if d.get("port") and _port_listening(d["port"]):
        return f"port {d['port']} is in use by another process"
    return None


def _probe(health: Dict[str, Any], port: int, timeout: float = 3.0) -> Dict[str, Any]:
    """One health check against loopback → {ok, detail}. A redirect counts as an
    answer: it is never followed."""
    if health.get("type") == "process":
        ok = _process_running(health["match"])
        return {"ok": ok, "detail": "running" if ok else "no such process"}
    if health.get("type") == "tcp":
        ok = _port_listening(port, timeout)
        return {"ok": ok, "detail": "listening" if ok else "not listening"}
    conn: http.client.HTTPConnection
    if health.get("type") == "https":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False  # loopback: the cert names another host
        ctx.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(
            "localhost", port, timeout=timeout, context=ctx
        )
    else:
        conn = http.client.HTTPConnection("localhost", port, timeout=timeout)
    try:
        conn.request("GET", health.get("path") or "/", headers={"Connection": "close"})
        code = conn.getresponse().status
    except (OSError, http.client.HTTPException) as e:
        return {"ok": False, "detail": type(e).__name__}
    finally:
        conn.close()
    want = health.get("ok")
    ok = code in want if want else 200 <= code < 400
    return {"ok": ok, "detail": f"HTTP {code}"}


def _bad_link(link: Any) -> Optional[str]:
    """A link is a public address and nothing more: a token travels in the user
    info, the query or the fragment, so those are refused."""
    if not isinstance(link, str) or len(link) > 300 or re.search(r"\s", link):
        return "link must be an https address"
    try:
        u = urllib.parse.urlsplit(link)
        host = u.hostname
    except ValueError:
        return "link must be an https address"
    if u.scheme != "https" or not host:
        return "link must be an https address"
    if "@" in u.netloc or "?" in link or "#" in link:
        return "link cannot carry credentials, a query or a fragment"
    return None


def _probe_link(link: str, timeout: float = 10.0) -> Dict[str, Any]:
    """Does a public address answer? A door that asks who we are is an answer."""
    req = urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0 meshcore"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except (OSError, ValueError, http.client.HTTPException) as e:
        return {"ok": False, "detail": type(e).__name__}
    ok = code < 400 or code in (401, 403, 405, 429)
    return {"ok": ok, "detail": f"HTTP {code}"}


def _launchd_jobs() -> Dict[str, Dict[str, Any]]:
    """label → {pid, exit} of every job in this user's launchd session."""
    if sys.platform != "darwin":
        return {}
    try:
        out = subprocess.run(
            ["/bin/launchctl", "list"], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    jobs: Dict[str, Dict[str, Any]] = {}
    for line in out.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) == 3:
            pid, code, label = parts
            jobs[label] = {
                "pid": int(pid) if pid.isdigit() else None,
                "exit": int(code) if code.lstrip("-").isdigit() else None,
            }
    return jobs


def _validate_service(raw: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """One entry of `services` in services.json → (normalised, error)."""
    if not isinstance(raw, dict):
        return None, "a service must be an object"
    sid = str(raw.get("id") or "").strip()
    if not _JOB_ID_RE.match(sid):
        return None, f"id must match {_JOB_ID_RE.pattern}"
    out: Dict[str, Any] = {"id": sid, "name": str(raw.get("name") or sid).strip()}
    for k in ("project", "parent", "notes"):
        if raw.get(k) not in (None, ""):
            out[k] = str(raw[k]).strip()
    if raw.get("port") not in (None, ""):
        try:
            out["port"] = int(raw["port"])
        except (TypeError, ValueError):
            return None, f"{sid}: port must be an integer"
    health, herr = _validate_health(raw.get("health"))
    if herr:
        return None, f"{sid}: {herr}"
    if health:
        if health["type"] != "process" and not (health.get("port") or out.get("port")):
            return None, f"{sid}: health needs a port"
        out["health"] = health
    label = raw.get("launchd")
    if label not in (None, ""):
        if not isinstance(label, str) or not _LAUNCHD_LABEL_RE.match(label):
            return None, f"{sid}: launchd must be a job label"
        out["launchd"] = label
    link = raw.get("link")
    if link not in (None, ""):
        bad = _bad_link(link)
        if bad:
            return None, f"{sid}: {bad}"
        out["link"] = link
    command = raw.get("command")
    observed = bool(raw.get("observed")) or bool(label) or bool(out.get("parent"))
    # Only a link: something published, that runs somewhere else.
    observed = observed or bool(link and command in (None, ""))
    if observed:
        if command not in (None, ""):
            return None, f"{sid}: an observed service has no command"
        out["observed"] = True
        out["command"] = ""
        return out, None
    if not isinstance(command, str) or not command.strip():
        return None, f"{sid}: `command` is required (or `observed: true`)"
    out["command"] = command.strip()
    stop = raw.get("stop_command")
    if stop not in (None, ""):
        if not isinstance(stop, str) or not stop.strip():
            return None, f"{sid}: stop_command must be a string"
        out["stop_command"] = stop.strip()
    if raw.get("cwd"):
        cwd = os.path.expanduser(str(raw["cwd"]).strip())
        if not os.path.isabs(cwd):
            return None, f"{sid}: cwd must be an absolute path"
        out["cwd"] = cwd
    env = raw.get("env")
    if env not in (None, {}):
        if not isinstance(env, dict):
            return None, f"{sid}: env must be an object"
        out["env"] = {str(k): str(v) for k, v in env.items()}
    return out, None


def _page(s: Dict[str, Any]) -> Optional[str]:
    """The link of a service: its own, or the page it serves on this machine. A
    health path other than `/` is an endpoint, not a page."""
    if s.get("link"):
        return s["link"]
    h = s.get("health") or {}
    if s.get("port") and h.get("type") in ("http", "https") and h.get("path") == "/":
        return f"{h['type']}://localhost:{s['port']}/"
    return None


def project_names(daemon: Any) -> Dict[str, str]:
    """Project id → the name its owner gave it."""
    return {
        str(p.get("id")): str(p.get("name") or p.get("id"))
        for p in daemon.global_ledger.load_projects().get("projects") or []
    }


class ServicesFile:
    """`<ledger>/services.json`: machine service definitions + always-on marks.

    Hand edits are picked up by mtime. Nothing is created until the first write."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.errors: List[str] = []
        self._stamp: Optional[Tuple[int, int]] = None
        self._data: Dict[str, Any] = {"services": [], "always_on": {}}

    def read(self) -> Dict[str, Any]:
        with self.lock:
            try:
                st = self.path.stat()
                stamp: Optional[Tuple[int, int]] = (st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = None
            if stamp == self._stamp:
                return self._data
            if stamp is None:
                self._stamp, self.errors = None, []
                self._data = {"services": [], "always_on": {}}
                return self._data
            self._stamp = stamp
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("top level must be an object")
            except (OSError, ValueError) as e:
                # Keep what we had: a typo must not drop every service.
                self.errors = [f"services.json: {e}"]
                _log(self.errors[0])
                return self._data
            errors: List[str] = []
            services: List[Dict[str, Any]] = []
            seen = set()
            entries = raw.get("services")
            for item in entries if isinstance(entries, list) else []:
                svc, err = _validate_service(item)
                if svc and svc["id"] in seen:
                    svc, err = None, f"duplicate id {svc['id']}"
                if svc:
                    seen.add(svc["id"])
                    services.append(svc)
                else:
                    errors.append(f"services.json: {err}")
            marks = raw.get("always_on")
            self.errors = errors
            self._data = {
                "services": services,
                "always_on": {
                    k: v
                    for k, v in (marks.items() if isinstance(marks, dict) else [])
                    if isinstance(v, dict)
                },
            }
            for e in errors:
                _log(e)
            return self._data

    def write(self, **changes: Any) -> None:
        with self.lock:
            data = self.read()
            if self.errors:
                # Rewriting now would silently erase the entries we could not read.
                raise ValueError(f"fix {self.path} first: {self.errors[0]}")
            data = {**data, **changes}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self.path, json.dumps({"version": 1, **data}, indent=2) + "\n"
            )
            os.chmod(self.path, 0o600)
            self._stamp = None


class MachineJobs(JobsRegistry):
    """JobsRegistry over the machine's own definitions instead of a project's."""

    def __init__(self, root: Path, file: ServicesFile) -> None:
        self._file = file
        runtime = root / ".runtime"
        paths = SimpleNamespace(
            root=root,
            jobs_state_path=runtime / "services-state.json",
            jobs_logs_dir=runtime / "logs" / "services",
        )
        # `jobs.updated` is a project event; a machine service emits none.
        hub = SimpleNamespace(broadcast=lambda _payload: None)
        super().__init__(paths, hub)  # type: ignore[arg-type]

    def _reload_defs(self) -> bool:
        data = self._file.read()
        defs = [s for s in data["services"] if not s.get("observed")]
        changed = defs != self.defs
        with self._lock:
            self.defs, self.errors = defs, list(self._file.errors)
        return changed

    def _write_defs(self, defs: List[Dict[str, Any]]) -> None:
        raise NotImplementedError("machine services are written by ServiceManager")


class ServiceManager:
    def __init__(self, daemon: Any) -> None:
        self.daemon = daemon
        root = Path(daemon.global_ledger.root)
        self.file = ServicesFile(root / "services.json")
        self.handovers = Handovers(root / "handovers.json")
        # key → (pid, when it started): an agent's copy still up after it gave
        # the service back. The only process `replace` may stop.
        self._leftover: Dict[str, Tuple[int, str]] = {}
        self._root = root
        self._machine: Optional[MachineJobs] = None
        self._lock = threading.RLock()
        # key → {failures, next_at, halted, seen, note}; lives with the daemon:
        # a restart is a fresh chance for a halted service.
        self._sup: Dict[str, Dict[str, Any]] = {}
        self._health: Dict[str, Dict[str, Any]] = {}
        self._launchd: Dict[str, Dict[str, Any]] = {}
        self._links: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []

    # ── lifecycle ────────────────────────────────────────────────────
    def start(self) -> None:
        """Called once the daemon is LISTENING: a daemon that lost the race for
        its port must never start anybody's services."""
        for name, fn, every in (
            ("supervise", self.tick, _SVC_TICK_SEC),
            ("probe", self.probe_all, _SVC_PROBE_SEC),
            ("logs", self._rotate_logs, _SVC_ROTATE_SEC),
        ):
            t = threading.Thread(
                target=self._loop, args=(name, fn, every), name=f"svc-{name}"
            )
            t.daemon = True
            t.start()
            self._threads.append(t)

    def _loop(self, name: str, fn: Any, every: float) -> None:
        while not self._stop.is_set():
            try:
                fn()
            except Exception as e:  # noqa: BLE001 — one bad service must not end supervision
                _log(f"services: {name} failed: {e}")
            self._stop.wait(every)

    def shutdown(self) -> None:
        """Stop watching. The services stay up; the next daemon adopts them."""
        self._stop.set()
        if self._machine is not None:
            self._machine.shutdown()

    # ── lookup ───────────────────────────────────────────────────────
    def machine(self) -> MachineJobs:
        with self._lock:
            if self._machine is None:
                self._machine = MachineJobs(self._root, self.file)
            return self._machine

    def _jobs_of(self, project: str) -> Optional[JobsRegistry]:
        if project == MACHINE:
            return self.machine()
        if not self.daemon._registry.has(project):
            return None
        ctx = self.daemon._registry.get(project)
        return ctx.jobs_registry if ctx is not None else None

    def _observed(self, key: str) -> Optional[Dict[str, Any]]:
        for s in self.file.read()["services"]:
            if s.get("observed") and f"{MACHINE}/{s['id']}" == key:
                return s
        return None

    @staticmethod
    def _fingerprint(d: Dict[str, Any]) -> str:
        what = {k: d.get(k) for k in ("command", "cwd", "env", "port")}
        return hashlib.sha256(
            json.dumps(what, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]

    def _changed(self, project: str, d: Dict[str, Any], mark: Dict[str, Any]) -> bool:
        # A machine service's definition lives in the same private file as the
        # mark, so there is nobody else to protect it from.
        return project != MACHINE and mark.get("def") != self._fingerprint(d)

    # ── supervision ──────────────────────────────────────────────────
    def tick(self, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        marks = self.file.read()["always_on"]
        for key, mark in list(marks.items()):
            try:
                self._supervise(key, mark, now)
            except Exception as e:  # noqa: BLE001 — the other services still need their turn
                self._sup.setdefault(key, {})["note"] = str(e)[:200]
                _log(f"services: {key}: {e}")
        for key in set(self._sup) - set(marks):
            self._sup.pop(key, None)

    def _supervise(self, key: str, mark: Dict[str, Any], now: float) -> None:
        if self.handovers.get(key) is not None:
            self._sup.pop(key, None)
            return
        project, _, jid = key.partition("/")
        sup = self._sup.setdefault(key, {})
        reg = self._jobs_of(project)
        if reg is None:
            sup["note"] = "project not registered on this machine"
            return
        reg.reload(broadcast=False)
        job, definition = reg.get(jid), reg._def(jid)
        if job is None or definition is None:
            sup["note"] = "no such service"
            return
        sup["changed"] = self._changed(project, definition, mark)
        sup["note"] = None
        if job["status"] == "running":
            sup["external"] = False
            if (job["uptime_sec"] or 0) >= _STABLE_SEC:
                sup["failures"] = 0
            return
        if sup["changed"] or sup.get("halted") or job["reason"] in _ASKED:
            return
        run = (job["started_at"], job["stopped_at"])
        if job["stopped_at"] and sup.get("seen") != run:
            sup["seen"] = run
            if job["reason"] != "daemon-restart":
                self._count_failure(key, sup, job, now)
                if sup.get("halted"):
                    return
        if now < sup.get("next_at", 0):
            return
        if _taken(definition):
            sup["external"] = True
            sup["next_at"] = now + _EXTERNAL_RETRY_SEC
            return
        sup["external"] = False
        # A stop can land between the read above and here; it wins.
        with reg._lock:
            latest = reg.get(jid)
            if latest is None or latest["reason"] in _ASKED:
                return
            if self.handovers.get(key) is not None:
                return  # taken meanwhile
            reg.start(jid, reason="always-on")

    def _count_failure(
        self, key: str, sup: Dict[str, Any], job: Dict[str, Any], now: float
    ) -> None:
        ran = 0.0
        try:
            t0, t1 = (
                datetime.fromisoformat(str(job[k]).replace("Z", "+00:00"))
                for k in ("started_at", "stopped_at")
            )
            ran = (t1 - t0).total_seconds()
        except ValueError:
            pass  # never got to run
        n = 1 if ran >= _STABLE_SEC else int(sup.get("failures") or 0) + 1
        sup["failures"] = n
        if n >= _MAX_FAILURES:
            sup["halted"] = True
            _log(f"services: {key} failed {n} times in a row — halted")
            return
        wait = _BACKOFF[min(n, len(_BACKOFF)) - 1]
        sup["next_at"] = now + wait
        _log(f"services: {key} ended ({job['reason']}) — starting again in {wait}s")

    def _rotate_logs(self) -> None:
        regs: List[Any] = [
            c.jobs_registry for c in self.daemon._registry.built_contexts()
        ]
        if self._machine is not None:
            regs.append(self._machine)
        for reg in regs:
            reg.rotate_logs()

    # ── health ───────────────────────────────────────────────────────
    @staticmethod
    def _target(d: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], int]]:
        """What to probe: the declared check, or just the port."""
        health = d.get("health") or ({"type": "tcp"} if d.get("port") else None)
        if health and health["type"] == "process":
            return health, 0
        port = (health or {}).get("port") or d.get("port")
        return (health, int(port)) if health and port else None

    def probe_all(self) -> None:
        targets: Dict[str, Tuple[Dict[str, Any], int]] = {}
        services = self.file.read()["services"]
        for s in services:
            t = self._target(s)
            if t:
                targets[f"{MACHINE}/{s['id']}"] = t
        for pid in self.daemon._registry.ids():
            if self.daemon._registry.is_built(pid):
                reg = self._jobs_of(pid)
                for d in reg.defs if reg is not None else []:
                    t = self._target(d)
                    if t:
                        targets[f"{pid}/{d['id']}"] = t
        self._probe_links(services)
        if any(s.get("launchd") for s in services):
            self._launchd = _launchd_jobs()
        results: Dict[str, Dict[str, Any]] = {}
        if targets:
            with ThreadPoolExecutor(max_workers=8) as pool:
                for key, res in zip(
                    targets, pool.map(lambda t: _probe(*t), targets.values())
                ):
                    results[key] = {**res, "at": _iso_now()}
        self._health = results

    def _probe_links(self, services: List[Dict[str, Any]]) -> None:
        """Services that are only a link, seldom: they are somebody's servers."""
        now = time.monotonic()
        links = {
            s["link"]
            for s in services
            if s.get("link") and s.get("observed") and not self._local(s)
        }
        due = [
            k
            for k in links
            if now - self._links.get(k, (-1e9, {}))[0] > _LINK_EVERY_SEC
        ]
        fresh: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        if due:
            with ThreadPoolExecutor(max_workers=8) as pool:
                for k, res in zip(due, pool.map(_probe_link, due)):
                    fresh[k] = (now, {**res, "at": _iso_now()})
        self._links = {k: v for k, v in {**self._links, **fresh}.items() if k in links}

    @staticmethod
    def _local(s: Dict[str, Any]) -> bool:
        return bool(s.get("health") or s.get("launchd") or s.get("parent"))

    # ── read surface ─────────────────────────────────────────────────
    def _managed_view(
        self, project: str, job: Dict[str, Any], definition: Dict[str, Any]
    ) -> Dict[str, Any]:
        key = f"{project}/{job['id']}"
        mark = self.file.read()["always_on"].get(key)
        sup = self._sup.get(key) or {}
        health = self._health.get(key)
        bad = health is not None and not health["ok"]
        running = job["status"] == "running"
        changed = mark is not None and self._changed(project, definition, mark)
        if running:
            young = (job["uptime_sec"] or 0) < _STABLE_SEC
            phase = ("starting" if young else "unhealthy") if bad else "running"
        elif health is not None and health["ok"]:
            phase = "external"  # up, but not started by us
        elif mark is None:
            phase = job["status"]
        elif changed:
            phase = "changed"
        elif job["reason"] in _ASKED:
            phase = "stopped"
        elif sup.get("halted"):
            phase = "halted"
        else:
            phase = "waiting"
        return {
            **job,
            "key": key,
            "project": definition.get("project") or project,
            "kind": "managed",
            "phase": phase,
            "always_on": mark is not None,
            "failures": int(sup.get("failures") or 0),
            "note": sup.get("note"),
            "link": definition.get("link"),
            "health": definition.get("health"),
            "health_status": health if running or phase == "external" else None,
        }

    def _observed_view(self, s: Dict[str, Any]) -> Dict[str, Any]:
        key = f"{MACHINE}/{s['id']}"
        health = self._health.get(key)
        job = self._launchd.get(s["launchd"]) if s.get("launchd") else None
        if s.get("launchd"):
            up: Optional[bool] = bool(job and job["pid"])
            if not up and health is not None and health["ok"]:
                up = True  # alive, outside its launchd job
        else:
            if s.get("link") and not self._local(s):
                health = self._links.get(s["link"], (0, None))[1]
            up = health["ok"] if health is not None else None
        if up is None:
            phase = "unknown"
        elif not up:
            # A published address that fails is a problem, not a choice.
            phase = "unhealthy" if s.get("link") and not self._local(s) else "stopped"
        else:
            phase = (
                "unhealthy" if health is not None and not health["ok"] else "running"
            )
        detached = bool(s.get("launchd") and up and not (job and job["pid"]))
        return {
            "id": s["id"],
            "key": key,
            "name": s["name"],
            "project": s.get("project") or MACHINE,
            "kind": "observed",
            "phase": phase,
            "always_on": False,
            "port": s.get("port"),
            "pid": job["pid"] if job else None,
            "exit_code": job["exit"] if job and not job["pid"] else None,
            "launchd": s.get("launchd"),
            "parent": s.get("parent"),
            "link": s.get("link"),
            "notes": s.get("notes"),
            "note": "running outside its launchd job" if detached else None,
            "health": s.get("health"),
            "health_status": health,
        }

    def list(self) -> Dict[str, Any]:
        rows: List[Dict[str, Any]] = []
        errors: List[str] = []
        for pid in [MACHINE, *self.daemon._registry.ids()]:
            try:
                reg = self._jobs_of(pid)
                if reg is None:
                    continue
                reg.reload(broadcast=False)
                errors.extend(f"{pid}: {e}" for e in reg.errors)
                for job in reg.list():
                    d = reg._def(job["id"])
                    if d is not None:
                        rows.append(self._managed_view(pid, job, d))
            except Exception as e:  # noqa: BLE001 — one unreadable project must not hide the rest
                errors.append(f"{pid}: {e}"[:300])
        rows.extend(
            self._observed_view(s)
            for s in self.file.read()["services"]
            if s.get("observed")
        )
        names = project_names(self.daemon)
        for r in rows:
            pid = r["project"]
            r["project_name"] = "" if pid == MACHINE else names.get(pid, pid)
            r["page"] = _page(r)
            self._lend(r)
        return {"version": 1, "services": rows, "errors": errors}

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        seen = self._observed(key)
        if seen is not None:
            return self._observed_view(seen)
        project, _, jid = key.partition("/")
        reg = self._jobs_of(project)
        if reg is None:
            return None
        reg.reload(broadcast=False)
        job, d = reg.get(jid), reg._def(jid)
        return self._lend(self._managed_view(project, job, d)) if job and d else None

    def _lend(self, row: Dict[str, Any]) -> Dict[str, Any]:
        try:
            rec = self.handovers.get(row["key"]) if row["kind"] == "managed" else None
        except ValueError as e:
            rec, row["note"] = None, str(e)[:200]
        row["handover"] = Handovers.view(rec) if rec else None
        row["leftover"] = self._left(row["key"]) is not None
        return row

    # ── write surface ────────────────────────────────────────────────
    def define(self, body: Any) -> Tuple[int, Dict[str, Any]]:
        """POST /services — add or replace a machine service."""
        svc, err = _validate_service(body)
        if svc is None:
            return 400, {"error": err}
        key = f"{MACHINE}/{svc['id']}"
        always_on = body.get("always_on")
        # Before taking the file lock: the registry takes its own first.
        running = bool((self.get(key) or {}).get("pid"))
        held = self.held(key)
        if held:
            return held
        if always_on and svc.get("observed"):
            return 400, {"error": "an observed service cannot be always-on"}
        with self.file.lock:
            data = self.file.read()
            old = next((s for s in data["services"] if s["id"] == svc["id"]), None)
            if old is not None and not body.get("replace"):
                return 409, {"error": "service id already exists", "key": key}
            if svc.get("observed") and running and not (old or {}).get("observed"):
                return 409, {"error": "stop the service first", "key": key}
            changes: Dict[str, Any] = {
                "services": [s for s in data["services"] if s["id"] != svc["id"]]
                + [svc]
            }
            if svc.get("observed"):
                marks = dict(data["always_on"])
                marks.pop(key, None)
                changes["always_on"] = marks
            self.file.write(**changes)
        self.machine().reload(broadcast=False)
        if always_on:
            return self.set_always_on(key, True)
        return 200 if old else 201, {"ok": True, "service": self.get(key)}

    def delete(self, key: str) -> Tuple[int, Dict[str, Any]]:
        project, _, sid = key.partition("/")
        if project != MACHINE:
            return 409, {"error": "a project's job is deleted with DELETE /jobs/<id>"}
        if self.get(key) is None:
            return 404, {"error": "unknown service", "key": key}
        held = self.held(key)
        if held:
            return held
        # The mark goes first, or the supervisor would bring it back.
        with self.file.lock:
            data = self.file.read()
            marks = {k: v for k, v in data["always_on"].items() if k != key}
            self.file.write(always_on=marks)
        reg = self.machine()
        reg.stop(sid, reason="deleted")
        with self.file.lock:
            data = self.file.read()
            self.file.write(services=[s for s in data["services"] if s["id"] != sid])
        reg._reload_defs()
        with reg._lock:
            reg._state.pop(sid, None)
            reg._save_state()
        return 200, {"ok": True, "key": key, "deleted": True}

    def set_always_on(self, key: str, enabled: bool) -> Tuple[int, Dict[str, Any]]:
        """Turning it on also starts the service; turning it off leaves it as it
        is and only stops watching it."""
        if self._observed(key) is not None:
            return 409, {"error": "another process owns this service", "key": key}
        held = self.held(key)
        if held:
            return held
        project, _, jid = key.partition("/")
        reg = self._jobs_of(project)
        if reg is not None:
            reg.reload(broadcast=False)
        d = reg._def(jid) if reg is not None else None
        if enabled and (reg is None or d is None):
            return 404, {"error": "unknown service", "key": key}
        with self.file.lock:
            marks = dict(self.file.read()["always_on"])
            if not enabled and key not in marks and d is None:
                return 404, {"error": "unknown service", "key": key}
            if enabled and d is not None:
                marks[key] = {"since": _iso_now(), "def": self._fingerprint(d)}
            else:
                marks.pop(key, None)
            self.file.write(always_on=marks)
        self._sup.pop(key, None)
        if enabled:
            self._start(key)  # already running / port taken: nothing to do now
        return 200, {"ok": True, "service": self.get(key)}

    def _start(self, key: str) -> Tuple[bool, str]:
        project, _, jid = key.partition("/")
        reg = self._jobs_of(project)
        job = reg.get(jid) if reg is not None else None
        if reg is None or job is None:
            return False, "unknown service"
        taken = _taken(reg._def(jid) or {}) if job["status"] != "running" else None
        if taken:
            return False, taken
        self._sup.pop(key, None)  # a person's start clears a halt
        return reg.start(jid, reason="manual")

    def control(self, key: str, action: str) -> Tuple[int, Dict[str, Any]]:
        if self._observed(key) is not None:
            return 409, {"error": "another process owns this service", "key": key}
        if self.get(key) is None:
            return 404, {"error": "unknown service", "key": key}
        held = self.held(key)
        if held:
            return held
        project, _, jid = key.partition("/")
        reg = self._jobs_of(project)
        assert reg is not None  # get() just resolved it
        if action in ("stop", "restart"):
            ok, msg = reg.stop(jid, reason="stopping")
            if not ok and action == "stop":
                # Not running but about to be (a wait between retries): the
                # stop still has to hold.
                ok = self._hold(reg, jid)
        if action in ("start", "restart"):
            ok, msg = self._start(key)
        if not ok:
            return 409, {"error": msg, "key": key}
        return 200, {"ok": True, "service": self.get(key)}

    # ── handover to an agent (MSV-10) ────────────────────────────────
    def held(self, key: str) -> Optional[Tuple[int, Dict[str, Any]]]:
        """The refusal to give while an agent holds this service, or None."""
        try:
            rec = self.handovers.get(key)
        except ValueError as e:
            return 409, {"error": str(e), "key": key}
        if rec is None:
            return None
        h = Handovers.view(rec)
        by = " · ".join(x for x in (h["agent"] or "an agent", h["project"]) if x)
        return 409, {
            "error": f"{by} holds this service since {h['since']}",
            "key": key,
            "handover": h,
        }

    def take(self, key: str, body: Any) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(body, dict) or not str(body.get("session") or "").strip():
            return 400, {"error": "`session` is required"}
        if self._observed(key) is not None:
            return 409, {"error": "another process owns this service", "key": key}
        row = self.get(key)
        if row is None:
            return 404, {"error": "unknown service", "key": key}
        project, _, jid = key.partition("/")
        reg = self._jobs_of(project)
        assert reg is not None  # get() just resolved it
        with self.handovers.lock:
            old = self.handovers.get(key)
            if old is not None and not same_session(
                old, body["session"], body.get("host_session")
            ):
                refused = self.held(key)
                assert refused is not None
                return refused
            resume = row["status"] == "running" or (
                row["always_on"] and row["reason"] not in _ASKED
            )
            rec = Handovers.record(body, resume)
            if old is not None:  # the same holder again, maybe resumed elsewhere
                rec.update({k: old[k] for k in ("id", "since", "resume")})
            # Written before the stop, or the supervisor would bring it back.
            self.handovers.put(key, rec)
        self._leftover.pop(key, None)
        stopped = False
        if not body.get("keep"):
            stopped, _ = reg.stop(jid, reason="stopping")
        what = "its copy is stopped" if stopped else "nothing of its own was stopped"
        _log(f"services: {key} taken by {rec['agent'] or 'an agent'}")
        return 200, {
            "ok": True,
            "stopped": stopped,
            "message": f"{key} is yours: {what}. Release it when you finish.",
            "service": self.get(key),
        }

    def release(self, key: str, body: Any) -> Tuple[int, Dict[str, Any]]:
        """Given back by its holder."""
        rec = self.handovers.get(key)
        if rec is None:
            return 404, {"error": "nobody holds this service", "key": key}
        body = body if isinstance(body, dict) else {}
        if not same_session(rec, body.get("session"), body.get("host_session")):
            refused = self.held(key)
            return refused or (404, {"error": "nobody holds this service"})
        return self._take_back(key, rec["id"])

    def cancel(self, key: str, handover_id: Any) -> Tuple[int, Dict[str, Any]]:
        """Taken back by the operator. It names the handover, so an old order
        cannot end a newer one."""
        return self._take_back(key, handover_id)

    def _take_back(self, key: str, handover_id: Any) -> Tuple[int, Dict[str, Any]]:
        with self.handovers.lock:
            rec = self.handovers.get(key)
            if rec is None or not handover_id or rec["id"] != handover_id:
                return 409, {"error": "that handover has already ended", "key": key}
            self.handovers.put(key, None)
        _log(f"services: {key} given back")
        started_it, why = self._resume(key) if rec.get("resume") else (False, "")
        if started_it:
            said = f"{key} is back with the daemon, and running."
        elif why:
            said = f"{key} is back with the daemon, not started: {why}."
        else:
            said = f"{key} is back with the daemon, stopped as it was."
        return 200, {
            "ok": True,
            "started": started_it,
            "wanted": bool(rec.get("resume")),
            "message": said,
            "service": self.get(key),
        }

    def _resume(self, key: str) -> Tuple[bool, str]:
        project, _, jid = key.partition("/")
        reg = self._jobs_of(project)
        d = reg._def(jid) if reg is not None else None
        if reg is None or d is None:
            return False, "the service no longer exists"
        mark = self.file.read()["always_on"].get(key)
        if mark is not None:
            # The stop was for the handover: without this it would hold for ever.
            with reg._lock:
                st = reg._state.get(jid)
                if st and st.get("status") != "running":
                    st["reason"] = "handover"
                    reg._save_state()
            self._sup.pop(key, None)
            if self._changed(project, d, mark):
                return False, "its command changed, turn always-on on again"
        job = reg.get(jid)
        if job and job["status"] == "running":
            return True, ""  # it was kept running
        port = d.get("port")
        for pid in port_holders(port) if port else []:
            since = started(pid)
            if since and pid != os.getpid():
                self._leftover[key] = (pid, since)
                break
        ok, why = self._start(key)
        return ok, "" if ok else why

    def _left(self, key: str) -> Optional[int]:
        left = self._leftover.get(key)
        if left is None:
            return None
        if started(left[0]) != left[1]:
            self._leftover.pop(key, None)
            return None
        return left[0]

    def replace(self, key: str) -> Tuple[int, Dict[str, Any]]:
        """Stop the copy an agent left behind and start ours. Only that process:
        never whatever happens to hold the port today."""
        held = self.held(key)
        if held:
            return held
        row, pid = self.get(key), self._left(key)
        if row is None or pid is None or pid not in port_holders(row["port"] or 0):
            return 409, {"error": "no agent's copy is in the way", "key": key}
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as e:
            return 409, {"error": f"could not stop it: {e}", "key": key}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _port_listening(row["port"]):
            time.sleep(0.2)
        ok, why = self._start(key)
        if not ok:
            return 409, {"error": why, "key": key}
        self._leftover.pop(key, None)
        return 200, {"ok": True, "service": self.get(key)}

    @staticmethod
    def _hold(reg: JobsRegistry, jid: str) -> bool:
        with reg._lock:
            st = reg._state.setdefault(jid, {"status": "stopped", "pid": None})
            if st.get("status") == "running":
                return False
            st.update({"status": "stopped", "reason": "stopped"})
            reg._save_state()
        return True


# ── HTTP ─────────────────────────────────────────────────────────────────
# Portal-gated like /jobs: this surface runs commands. Machine-level: the
# X-MeshKore-Project header plays no part, the key names the project.
#
#   GET    /services                       everything on this machine
#   POST   /services                       define a machine service
#   GET    /services/<project>/<id>
#   DELETE /services/machine/<id>
#   POST   /services/<project>/<id>/start|stop|restart
#   POST   /services/<project>/<id>/always-on   {"enabled": bool}
#   POST   /services/<project>/<id>/take      {"session", "agent"?, "pid"?, …}
#   POST   /services/<project>/<id>/release   {"session"}        by its holder
#   POST   /services/<project>/<id>/cancel    {"handover": id}   by the operator
#   POST   /services/<project>/<id>/replace   stop the copy an agent left


def _svc_key(path: str) -> str:
    return urllib.parse.unquote(path[len("/services/") :]).strip("/")


def services_get(daemon: Any, path: str) -> Tuple[int, Dict[str, Any]]:
    if path == "/services":
        return 200, daemon.services.list()
    key = _svc_key(path)
    row = daemon.services.get(key)
    if row is None:
        return 404, {"error": "unknown service", "key": key}
    return 200, row


def services_post(daemon: Any, path: str, body: Any) -> Tuple[int, Dict[str, Any]]:
    try:
        if path == "/services":
            return daemon.services.define(body)
        key, _, action = _svc_key(path).rpartition("/")
        if action in ("start", "stop", "restart"):
            return daemon.services.control(key, action)
        if action == "take":
            return daemon.services.take(key, body)
        if action == "release":
            return daemon.services.release(key, body)
        if action == "cancel":
            return daemon.services.cancel(
                key, body.get("handover") if isinstance(body, dict) else None
            )
        if action == "replace":
            return daemon.services.replace(key)
        if action == "always-on":
            enabled = body.get("enabled") if isinstance(body, dict) else None
            if not isinstance(enabled, bool):
                return 400, {"error": "`enabled` must be true or false"}
            return daemon.services.set_always_on(key, enabled)
    except ValueError as e:  # services.json is broken: refuse to rewrite it
        return 409, {"error": str(e)}
    return 404, {"error": "unknown action", "action": action}


def services_delete(daemon: Any, path: str) -> Tuple[int, Dict[str, Any]]:
    try:
        return daemon.services.delete(_svc_key(path))
    except ValueError as e:
        return 409, {"error": str(e)}
