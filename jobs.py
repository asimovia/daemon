"""jobs.py — JobsRegistry: long-running processes the DAEMON owns.

Initiative `jobs-and-links`, task JL-1. The operator's problem: the tester
agent (or any agent) starts a local instance — a dev server, a docker
compose, a tunnel — and nothing in the cockpit shows whether it is up. Worse,
anything started from a chat turn dies with the turn.

A **Job** fixes both halves: a persisted command that the daemon spawns as
its OWN child in a new session, so it outlives the browser, the chat turn and
the agent that created it, and whose state is visible at `GET /jobs`.

Storage decision, split in two:

* **Definitions** → the project store, record `public/jobs.yaml` (a YAML body
  written through the project tool). Committed with the project, so "how you
  run this project locally" is project knowledge, not one machine's scratch
  state.
* **Runtime state** (pid / status / exit code / log path) →
  `.meshkore/.runtime/jobs.json`, gitignored. A pid is meaningless on another
  machine; committing it would make every clone claim to be running something.
* **Output** → `.meshkore/.runtime/logs/jobs/<id>/<ts>.log`, same tree the
  cron runner already writes into.

Restart policy (JL-1 step 4): the daemon NEVER auto-starts a job on boot. A
port grabbed by a process nobody asked for is worse than a job that is simply
down. On boot the registry reconciles instead: a persisted `running` job
whose pid is gone becomes `stopped` (reason `daemon-restart`); one whose pid
is still alive is ADOPTED — it really is still running (the child was spawned
with `start_new_session`, so it survived the daemon), and `stop` still reaches
it through its process group.

Not a scheduler: crons are *times*, jobs are *processes*. `cronsched.py` is
deliberately not reused — only `_curated_path_entries` (the PATH a GUI-
launched daemon lacks) is shared.

Bundler note: imports shared helpers from utils/paths/cron/storesvc (stripped;
resolved via the flat namespace)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cron import _curated_path_entries
from fsatomic import atomic_write_text
from hub import Hub
from paths import Paths
from storesvc import StoreError, store_get, store_json
from utils import _iso_now, _log, parse_simple_yaml

# The project-store record that holds the job definitions (YAML body).
JOBS_RECORD = "public/jobs.yaml"

_JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _yaml_quote(v: Any) -> str:
    """Emit a string value ALWAYS double-quoted.

    Not cosmetic: `parse_simple_yaml` coerces bare `true` / `no` / `3000`
    into a bool / int, so a job whose command is literally `true` would come
    back as a boolean and be dropped as "missing string `command`". Quoting
    every string is the cheapest way to make the round-trip total."""
    s = "" if v is None else str(v)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


# SIGTERM → this many seconds → SIGKILL, on the process GROUP (JL-1 step 5:
# kill the tree, not just the shell we spawned).
_TERM_GRACE_SEC = 10.0

# Status vocabulary. `stopped` covers both "never started" and "asked to
# stop"; `failed` is an exit the operator did not ask for.
_STATUS_RUNNING = "running"
_STATUS_STOPPED = "stopped"
_STATUS_FAILED = "failed"


def _validate_jobs_block(
    data: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """jobs.yaml → (definitions, errors). Never raises; a bad entry is
    dropped with an error the cockpit renders next to the list."""
    errs: List[str] = []
    if not isinstance(data, dict):
        return [], ["jobs.yaml: top level must be a mapping"]
    raw = data.get("jobs") or []
    if not isinstance(raw, list):
        return [], ["jobs.yaml: `jobs:` must be a list"]
    out: List[Dict[str, Any]] = []
    seen = set()
    for i, j in enumerate(raw):
        if not isinstance(j, dict):
            errs.append(f"jobs.yaml: jobs[{i}] is not a mapping")
            continue
        jid = j.get("id")
        if not isinstance(jid, str) or not _JOB_ID_RE.match(jid.strip()):
            errs.append(
                f"jobs.yaml: jobs[{i}] needs an `id` matching {_JOB_ID_RE.pattern}"
            )
            continue
        jid = jid.strip()
        if jid in seen:
            errs.append(f"jobs.yaml: duplicate job id {jid!r} (later entry ignored)")
            continue
        cmd = j.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            errs.append(f"jobs.yaml: {jid} missing string `command`")
            continue
        seen.add(jid)
        entry: Dict[str, Any] = {"id": jid, "command": cmd.strip()}
        name = j.get("name")
        entry["name"] = name.strip() if isinstance(name, str) and name.strip() else jid
        cwd = j.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            entry["cwd"] = cwd.strip()
        port = j.get("port")
        if port not in (None, ""):
            try:
                entry["port"] = int(port)
            except (TypeError, ValueError):
                errs.append(f"jobs.yaml: {jid}.port `{port}` is not an integer")
        env = j.get("env")
        if isinstance(env, dict):
            entry["env"] = {
                str(k): str(v) for k, v in env.items() if isinstance(k, str)
            }
        elif env not in (None, "", {}):
            errs.append(f"jobs.yaml: {jid}.env must be a mapping")
        notes = j.get("notes")
        if notes not in (None, ""):
            entry["notes"] = notes
        out.append(entry)
    return out, errs


def _emit_jobs_yaml(defs: List[Dict[str, Any]]) -> str:
    """Tiny serializer, stdlib-only."""
    out: List[str] = [
        "# Jobs registry (initiative jobs-and-links).",
        "# Definitions only: a job is a command the daemon runs as its own child.",
        "# Runtime state (pid/status/logs) lives in .meshkore/.runtime/ — never here.",
        "# Agent-maintained via POST /jobs. Do not check in secrets.",
        "",
        "version: 1",
        "",
        "jobs:",
    ]
    if not defs:
        out[-1] = "jobs: []"
        return "\n".join(out) + "\n"
    for j in defs:
        out.append(f"  - id: {j['id']}")
        out.append(f"    name: {_yaml_quote(j.get('name') or j['id'])}")
        out.append(f"    command: {_yaml_quote(j['command'])}")
        if j.get("cwd"):
            out.append(f"    cwd: {_yaml_quote(j['cwd'])}")
        if j.get("port") not in (None, ""):
            out.append(f"    port: {int(j['port'])}")
        env = j.get("env") or {}
        if env:
            out.append("    env:")
            for k, v in env.items():
                out.append(f"      {k}: {_yaml_quote(v)}")
        if j.get("notes") not in (None, ""):
            out.append(f"    notes: {_yaml_quote(j['notes'])}")
    return "\n".join(out) + "\n"


def _pid_is_our_session_leader(pid: int) -> bool:
    """True when `pid` is alive AND still leads its own process group.

    Every job is spawned with ``start_new_session=True``, so the child IS its
    group leader. Checking that (not merely "a process with this pid exists")
    is the cheap defence against pid reuse: a recycled pid belonging to some
    unrelated process almost never leads its own group."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    try:
        return os.getpgid(pid) == pid
    except (OSError, ProcessLookupError):
        return False


class JobsRegistry:
    """Owns the job definitions (record `JOBS_RECORD`) + the live child
    processes.

    Polls the record, reloads on change, broadcasts on the WS. The other half
    is process supervision — spawn, reap, stop the tree — and a runtime state
    file so a daemon restart can tell a job that died from one that is still
    up."""

    POLL_SEC = 3.0

    def __init__(self, paths: Paths, hub: "Hub"):
        self.paths = paths
        self.hub = hub
        self.defs: List[Dict[str, Any]] = []
        self.errors: List[str] = []
        self._rev: Optional[int] = None
        # job_id → runtime dict {status, pid, started_at, stopped_at,
        # exit_code, log, adopted, reason}
        self._state: Dict[str, Dict[str, Any]] = {}
        # job_id → live subprocess.Popen (only for children THIS daemon spawned)
        self._procs: Dict[str, Any] = {}
        self._lock = threading.RLock()
        self._last_payload: Optional[str] = None
        # job ids whose stop WE asked for — so `_reap` can tell an operator
        # stop (SIGTERM → exit -15) from a crash.
        self._stopping: set = set()
        self._load_state()
        # Reconcile BEFORE watching: the first `reload`, and its liveness sweep would relabel a job that died with
        # the previous daemon as a plain "exited".
        self._reconcile_boot()
        self._stop = threading.Event()
        self.reload(broadcast=False)
        threading.Thread(
            target=self._watch_loop, name="JobsRegistry-watch", daemon=True
        ).start()

    def _watch_loop(self) -> None:
        while not self._stop.wait(self.POLL_SEC):
            try:
                self.reload(broadcast=True)
            except Exception as e:  # noqa: BLE001 — a bad record must not kill the watcher
                _log(f"jobs: reload failed: {e}")

    # ── persistence ──────────────────────────────────────────────────
    def _load_state(self) -> None:
        path = self.paths.jobs_state_path
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 — corrupt state must not block boot
            _log(f"jobs: cannot read {path.name} ({exc}) — starting from empty state")
            return
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if isinstance(jobs, dict):
            self._state = {k: v for k, v in jobs.items() if isinstance(v, dict)}

    def _save_state(self) -> None:
        try:
            self.paths.jobs_state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self.paths.jobs_state_path,
                json.dumps({"version": 1, "jobs": self._state}, indent=2) + "\n",
            )
        except OSError as e:
            _log(f"jobs: cannot write runtime state: {e}")

    def _reconcile_boot(self) -> None:
        """JL-1 step 4 — no phantom `running` jobs after a daemon restart.

        A child spawned with ``start_new_session`` outlives the daemon, so
        "was running" has two answers: still alive (adopt it — the operator
        can still stop it via its process group) or gone (mark stopped, and
        do NOT restart it)."""
        changed = False
        with self._lock:
            for jid, st in self._state.items():
                if st.get("status") != _STATUS_RUNNING:
                    continue
                pid = st.get("pid")
                if _pid_is_our_session_leader(int(pid or 0)):
                    st["adopted"] = True
                    _log(f"jobs: adopted still-running job {jid} (pid {pid})")
                else:
                    st.update(
                        {
                            "status": _STATUS_STOPPED,
                            "pid": None,
                            "adopted": False,
                            "stopped_at": _iso_now(),
                            "reason": "daemon-restart",
                        }
                    )
                    _log(f"jobs: {jid} did not survive the previous daemon — stopped")
                changed = True
        if changed:
            self._save_state()
            self._broadcast(force=True)

    def reload(self, broadcast: bool = True) -> bool:
        """Reread the definitions when they changed, then refresh live status.

        Returns True when anything the cockpit can see moved."""
        changed = self._reload_defs()
        if self._refresh_status():
            changed = True
        if broadcast:
            changed = self._broadcast() or changed
        return changed

    def _reload_defs(self) -> bool:
        try:
            row = store_get(self.paths.root, JOBS_RECORD)
        except Exception as exc:  # noqa: BLE001 — an unreadable store must not kill the watcher
            _log(f"jobs: cannot read definitions — {exc}")
            return False
        if row is None:
            changed = bool(self.defs) or self._rev is not None
            with self._lock:
                self.defs, self.errors, self._rev = [], [], None
            return changed
        rev = int(row.get("rev") or 0)
        if rev == self._rev:
            return False
        try:
            defs, errs = _validate_jobs_block(parse_simple_yaml(row.get("body") or ""))
        except Exception as exc:  # noqa: BLE001 — a bad body must not kill the watcher
            _log(f"jobs: parse error — {exc}")
            return False
        with self._lock:
            self.defs, self.errors, self._rev = defs, errs, rev
        for e in errs:
            _log(f"jobs: {e}")
        return True

    def _refresh_status(self) -> bool:
        """Catch adopted jobs (no Popen to wait on) that have since died."""
        changed = False
        with self._lock:
            for jid, st in self._state.items():
                if st.get("status") != _STATUS_RUNNING or jid in self._procs:
                    continue
                if not _pid_is_our_session_leader(int(st.get("pid") or 0)):
                    st.update(
                        {
                            "status": _STATUS_STOPPED,
                            "pid": None,
                            "adopted": False,
                            "stopped_at": _iso_now(),
                            "reason": "exited",
                        }
                    )
                    changed = True
        if changed:
            self._save_state()
        return changed

    def shutdown(self) -> None:
        """Stop WATCHING — deliberately does NOT kill the children.

        A daemon restart (a self-update, say) must not take the operator's
        dev servers down with it; `_reconcile_boot` re-adopts them."""
        self._stop.set()

    # ── read surface ─────────────────────────────────────────────────
    def _view(self, d: Dict[str, Any]) -> Dict[str, Any]:
        st = self._state.get(d["id"]) or {}
        started = st.get("started_at")
        uptime: Optional[float] = None
        if st.get("status") == _STATUS_RUNNING and isinstance(started, str):
            try:
                t0 = datetime.fromisoformat(started.replace("Z", "+00:00"))
                uptime = round(
                    (datetime.now(timezone.utc) - t0).total_seconds(),
                    1,
                )
            except ValueError:
                uptime = None
        return {
            "id": d["id"],
            "name": d.get("name") or d["id"],
            "command": d["command"],
            "cwd": d.get("cwd") or ".",
            "port": d.get("port"),
            "env_keys": sorted((d.get("env") or {}).keys()),
            "notes": d.get("notes"),
            "status": st.get("status") or _STATUS_STOPPED,
            "pid": st.get("pid"),
            "started_at": started,
            "stopped_at": st.get("stopped_at"),
            "uptime_sec": uptime,
            "exit_code": st.get("exit_code"),
            "log": st.get("log"),
            "adopted": bool(st.get("adopted")),
            "reason": st.get("reason"),
        }

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [self._view(d) for d in self.defs]

    def as_dict(self) -> Dict[str, Any]:
        jobs = self.list()
        return {
            "version": 1,
            "jobs": jobs,
            "running": sum(1 for j in jobs if j["status"] == _STATUS_RUNNING),
            "_errors": list(self.errors),
        }

    def get(self, jid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for d in self.defs:
                if d["id"] == jid:
                    return self._view(d)
        return None

    def _def(self, jid: str) -> Optional[Dict[str, Any]]:
        for d in self.defs:
            if d["id"] == jid:
                return d
        return None

    # ── broadcast ────────────────────────────────────────────────────
    def _broadcast(self, force: bool = False) -> bool:
        """Emit `jobs.updated` with the full rows (the cockpit's badge needs
        state, not just ids). Skipped when nothing moved (this runs on a 3 s
        poll)."""
        payload = {"type": "jobs.updated", "jobs": self.list()}
        digest = json.dumps(payload, sort_keys=True, default=str)
        if not force and digest == self._last_payload:
            return False
        self._last_payload = digest
        self.hub.broadcast(payload)
        return True

    # ── write surface ────────────────────────────────────────────────
    def _write_defs(self, defs: List[Dict[str, Any]]) -> None:
        text = _emit_jobs_yaml(defs)
        fields = [
            f"sha256={hashlib.sha256(text.encode('utf-8')).hexdigest()}",
            f"body={text}",
        ]
        try:
            store_json(self.paths.root, ["set", JOBS_RECORD] + fields)
        except StoreError as e:
            if not str(e).startswith("unknown"):
                raise
            store_json(
                self.paths.root,
                ["new", "records", f"id={JOBS_RECORD}", "kind=public"] + fields,
            )
        self._rev = None  # force the next reload to reread
        self._reload_defs()

    def create(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """POST /jobs — define a job and (unless `start: false`) start it."""
        if not isinstance(body, dict):
            return 400, {"error": "body must be an object"}
        command = body.get("command")
        if not isinstance(command, str) or not command.strip():
            return 400, {"error": "`command` is required"}
        jid = body.get("id") or body.get("name") or ""
        jid = re.sub(r"[^a-z0-9._-]+", "-", str(jid).strip().lower()).strip("-")
        if not jid:
            jid = "job-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        if not _JOB_ID_RE.match(jid):
            return 400, {"error": f"id must match {_JOB_ID_RE.pattern}", "id": jid}
        entry: Dict[str, Any] = {
            "id": jid,
            "name": str(body.get("name") or jid).strip(),
            "command": command.strip(),
        }
        if body.get("cwd"):
            entry["cwd"] = str(body["cwd"]).strip()
        if body.get("port") not in (None, ""):
            try:
                entry["port"] = int(body["port"])
            except (TypeError, ValueError):
                return 400, {"error": "`port` must be an integer"}
        if isinstance(body.get("env"), dict):
            entry["env"] = {str(k): str(v) for k, v in body["env"].items()}
        if body.get("notes") not in (None, ""):
            entry["notes"] = body["notes"]
        with self._lock:
            self._reload_defs()
            if self._def(jid) is not None:
                return 409, {"error": "job id already exists", "id": jid}
            self._write_defs(list(self.defs) + [entry])
        if body.get("start", True):
            ok, msg = self.start(jid, reason="created")
            if not ok:
                return 500, {"error": msg, "id": jid, "job": self.get(jid)}
        else:
            self._broadcast(force=True)
        return 201, {"ok": True, "id": jid, "job": self.get(jid)}

    def delete(self, jid: str) -> Tuple[int, Dict[str, Any]]:
        """DELETE /jobs/<id> — stop the tree, then drop the definition."""
        with self._lock:
            self._reload_defs()
            if self._def(jid) is None:
                return 404, {"error": "unknown job", "id": jid}
        self.stop(jid, reason="deleted")
        with self._lock:
            self._write_defs([d for d in self.defs if d["id"] != jid])
            self._state.pop(jid, None)
            self._save_state()
        self._broadcast(force=True)
        return 200, {"ok": True, "id": jid, "deleted": True}

    # ── process control ──────────────────────────────────────────────
    def _log_path(self, jid: str) -> Path:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return self.paths.jobs_logs_dir / jid / f"{ts}.log"

    def _env_for(self, job_env: Dict[str, str]) -> Dict[str, str]:
        """Same resolution the cron runner uses: curated PATH (a daemon
        launched from a GUI has none), then `file:`/`$VAR`/literal values."""
        env = dict(os.environ)
        curated = _curated_path_entries()
        if curated:
            env["PATH"] = ":".join(curated) + ":" + env.get("PATH", "")
        for k, v in (job_env or {}).items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            if v.startswith("file:"):
                rel = v[len("file:") :]
                full = Path(rel) if os.path.isabs(rel) else (self.paths.root / rel)
                try:
                    env[k] = full.read_text(encoding="utf-8").strip()
                except OSError as e:
                    _log(f"jobs env: cannot read {full}: {e}")
            elif v.startswith("$"):
                env[k] = os.environ.get(v[1:], v)
            else:
                env[k] = os.path.expandvars(os.path.expanduser(v))
        return env

    def start(self, jid: str, reason: str = "manual") -> Tuple[bool, str]:
        with self._lock:
            d = self._def(jid)
            if d is None:
                return False, "unknown job"
            st = self._state.get(jid) or {}
            if st.get("status") == _STATUS_RUNNING and _pid_is_our_session_leader(
                int(st.get("pid") or 0)
            ):
                return False, "already running"
            cwd = self.paths.root / (d.get("cwd") or ".")
            log_path = self._log_path(jid)
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                handle = open(log_path, "ab")
                proc = subprocess.Popen(
                    d["command"],
                    shell=True,
                    cwd=str(cwd),
                    env=self._env_for(d.get("env") or {}),
                    stdin=subprocess.DEVNULL,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except Exception as e:  # noqa: BLE001 — a bad command is the operator's, not a crash
                _log(f"jobs: spawn FAIL {jid}: {e}")
                self._state[jid] = {
                    "status": _STATUS_FAILED,
                    "pid": None,
                    "started_at": None,
                    "stopped_at": _iso_now(),
                    "exit_code": None,
                    "log": None,
                    "adopted": False,
                    "reason": f"spawn failed: {e}",
                }
                self._save_state()
                self._broadcast(force=True)
                return False, f"spawn failed: {e}"
            self._procs[jid] = proc
            self._stopping.discard(jid)
            self._state[jid] = {
                "status": _STATUS_RUNNING,
                "pid": proc.pid,
                "started_at": _iso_now(),
                "stopped_at": None,
                "exit_code": None,
                "log": str(log_path.relative_to(self.paths.root)),
                "adopted": False,
                "reason": reason,
            }
            self._save_state()
        threading.Thread(
            target=self._reap,
            args=(jid, proc, handle),
            name=f"job-{jid}",
            daemon=True,
        ).start()
        self._broadcast(force=True)
        _log(f"jobs: started {jid} (pid {proc.pid}) — {reason}")
        return True, "ok"

    def _reap(self, jid: str, proc, handle) -> None:
        exit_code = proc.wait()
        try:
            handle.close()
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            if self._procs.get(jid) is not proc:
                return  # superseded by a restart — that run owns the state now
            self._procs.pop(jid, None)
            st = self._state.get(jid) or {}
            asked = jid in self._stopping
            self._stopping.discard(jid)
            st.update(
                {
                    "status": _STATUS_STOPPED
                    if (asked or exit_code == 0)
                    else _STATUS_FAILED,
                    "pid": None,
                    "stopped_at": _iso_now(),
                    "exit_code": exit_code,
                    "adopted": False,
                    "reason": "stopped" if asked else f"exit {exit_code}",
                }
            )
            self._state[jid] = st
            self._save_state()
        self._broadcast(force=True)

    def stop(self, jid: str, reason: str = "stopping") -> Tuple[bool, str]:
        """SIGTERM the process GROUP, escalate to SIGKILL after the grace
        window. The group is what matters: `npm run dev` is a shell whose
        real server is a grandchild, and killing only the shell orphans it
        (and keeps the port)."""
        with self._lock:
            if self._def(jid) is None and jid not in self._state:
                return False, "unknown job"
            st = self._state.get(jid) or {}
            pid = int(st.get("pid") or 0)
            if st.get("status") != _STATUS_RUNNING or not pid:
                return False, "not running"
            st["reason"] = reason
            self._state[jid] = st
            self._stopping.add(jid)
            self._save_state()
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
        deadline = time.monotonic() + _TERM_GRACE_SEC
        while time.monotonic() < deadline and _pid_is_our_session_leader(pid):
            time.sleep(0.1)
        if _pid_is_our_session_leader(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
            time.sleep(0.2)
        with self._lock:
            st = self._state.get(jid) or {}
            if st.get("status") == _STATUS_RUNNING:
                st.update(
                    {
                        "status": _STATUS_STOPPED,
                        "pid": None,
                        "adopted": False,
                        "stopped_at": _iso_now(),
                        "reason": "stopped",
                    }
                )
                self._state[jid] = st
                self._save_state()
        self._broadcast(force=True)
        _log(f"jobs: stopped {jid} (pid {pid})")
        return True, "ok"

    def restart(self, jid: str) -> Tuple[bool, str]:
        with self._lock:
            if self._def(jid) is None:
                return False, "unknown job"
        self.stop(jid, reason="stopping")
        return self.start(jid, reason="restart")
