"""lifecycle.py — extracted from daemon.py (daemon-architecture-v2 Phase 3d).

LifecycleMixin: methods moved VERBATIM out of Daemon; Daemon inherits both so
every self.* resolves on the combined instance -> byte-identical."""

from __future__ import annotations

import faulthandler
import os
import signal
import threading
import time
from typing import Any, List, Optional

from chatreaper import ChatSessionReaper
from constants import DAEMON_VERSION
from pathlib import Path

from http_server import PoolHTTPServer, _build_tls_context
from localrelay import rl_shutdown
from tlsrenew import DEFAULT_SOURCE, refresh_tls_if_expiring
from storesvc import ProjectStoreSweeper
from quotaprober import QuotaProber
from routes import make_handler
from selfupdate import VersionWatcher
from debuglog import DebugLog
from svccli import install_launcher
from utils import (
    _debug_emit,
    _debug_enabled,
    _find_tls_bundle,
    _iso_now,
    _log,
    set_debug_log,
)


class LifecycleMixin:
    def _live_sessions_all_projects(self) -> List[str]:
        """BT-14 — every conv with a turn in flight (or a follow-up merged
        in for its next turn) across EVERY project this daemon serves, as
        `project:conv`.

        `self.chat_sessions` resolves to ONE project (the request's, or the
        home one on a background thread). The version-watcher, `/self-update`
        and the shutdown drain all asked it and saw only the home project:
        acme 2026-09-28 16:27:55Z, the daemon restarted in the middle of
        acme's Architect turn and a queued operator message was lost."""
        out: List[str] = []
        reg = getattr(self, "_registry", None)
        ctxs: List[Any] = []
        if reg is not None:
            try:
                ctxs = list(reg.built_contexts())
            except Exception as e:  # noqa: BLE001
                _log(f"live-sessions: project enumeration failed ({e})")
        if not ctxs:
            ctx = getattr(self, "_ctx", None)
            ctxs = [ctx] if ctx is not None else []
        seen: set = set()
        for ctx in ctxs:
            sessions = getattr(ctx, "chat_sessions", None)
            if sessions is None:
                continue
            try:
                pid = str(getattr(getattr(ctx, "cluster", None), "id", "") or "")
            except Exception:  # noqa: BLE001
                pid = ""
            try:
                convs = list(sessions.list_active())
            except Exception:  # noqa: BLE001
                convs = []
            for conv in convs:
                key = f"{pid}:{conv}" if pid else conv
                if key not in seen:
                    seen.add(key)
                    out.append(key)
        if not ctxs:
            try:
                out = list(self.chat_sessions.list_active())
            except Exception:  # noqa: BLE001
                out = []
        return out

    def _tls_source_url(self) -> str:
        """TLS1 — where the published cert lives: next to the daemon bundle
        this machine updates from."""
        try:
            d = (
                self.cluster.data.get("daemon")
                if isinstance(self.cluster.data, dict)
                else None
            )
            u = (d or {}).get("auto_update_source")
            if isinstance(u, str) and u.strip().startswith("https://"):
                return u.strip()
        except Exception:  # noqa: BLE001
            pass
        return DEFAULT_SOURCE

    def serve_forever(self) -> None:
        self._write_runtime()
        # py-1.10.17 — Initialise the debug stream singleton FIRST so
        # boot-time `_log()` calls below already land in debug.jsonl.
        # py-1.10.21 — Honour cluster config `debug.enabled: false` for
        # downstream clusters that don't want the disk footprint.
        # Default is ON (this is MeshKore-native dogfooding).
        # DM7 — _DEBUG_LOG lives in utils.py. set_debug_log() wires it
        # so every sibling module's late-binding lookup finds the same
        # singleton. Works identically in source-tree dev and bundle.
        if _debug_enabled(self.cluster):
            set_debug_log(DebugLog(self.paths.runtime / "debug.jsonl"))
            _debug_emit(
                "boot",
                msg=f"daemon {DAEMON_VERSION} starting on port {self.port}",
                data={"identity": self.identity, "cluster": self.cluster.id},
            )
        else:
            set_debug_log(None)
            _log("debug stream: disabled by `debug.enabled` (cluster config)=false")
        handler = make_handler(self)
        # py-1.12.24 — Bounded worker pool. Cap configurable via
        # cluster config `daemon.http.max_workers` (default 64). Prevents
        # the unbounded thread spawn that caused the 2026-06-10 hang.
        d_block = (
            self.cluster.data.get("daemon")
            if isinstance(self.cluster.data, dict)
            else None
        )
        http_block = (d_block or {}).get("http") if isinstance(d_block, dict) else None
        max_workers = int((http_block or {}).get("max_workers") or 128)
        # py-1.14.3 — same-port re-exec support. When a self-update
        # handed off to us with MESHKORE_REEXEC_WAIT_PORT=1, the OLD
        # daemon is still releasing the listen socket on `self.port`.
        # Retry the bind for up to ~12 s (250 ms cadence) so we come up
        # on the SAME port — the cockpit's WS just reconnects to the
        # identical URL, no port hunting, no operator action. Without
        # the flag we bind once (fast-fail preserves the old behaviour
        # for a normal boot where a stale daemon means a real conflict).
        # Read once: every service and agent we start inherits our environment.
        reexec_wait = os.environ.pop("MESHKORE_REEXEC_WAIT_PORT", "").strip() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if reexec_wait:
            deadline = time.monotonic() + 12.0
            last_err: Optional[Exception] = None
            self.server = None
            while time.monotonic() < deadline:
                try:
                    self.server = PoolHTTPServer(
                        ("127.0.0.1", self.port), handler, max_workers=max_workers
                    )
                    break
                except OSError as e:
                    last_err = e
                    time.sleep(0.25)
            if self.server is None:
                _log(
                    f"re-exec: port {self.port} never freed within 12s "
                    f"({last_err}); the old daemon may be stuck"
                )
                raise SystemExit(f"re-exec bind failed on port {self.port}: {last_err}")
        else:
            self.server = PoolHTTPServer(
                ("127.0.0.1", self.port), handler, max_workers=max_workers
            )
        # py-1.12.24 — SIGUSR1 → faulthandler dump. Operator sends
        # `kill -USR1 <pid>`; daemon appends every thread's stack to
        # `.meshkore/.runtime/threads.log`. Caught lock-contention bugs
        # (like 2026-06-10) leave actionable stacks for diagnosis.
        # GH1-WINBOOT (meshkore/daemon#1): faulthandler.register is Unix-only
        # (and so is SIGUSR1). Guard it — a diagnostic-only feature must never
        # take down the whole server on a platform that can't use it.
        if hasattr(faulthandler, "register") and hasattr(signal, "SIGUSR1"):
            threads_log = open(
                self.paths.runtime / "threads.log", "a", encoding="utf-8"
            )
            faulthandler.register(
                signal.SIGUSR1, file=threads_log, all_threads=True, chain=False
            )
            self._threads_log_fp = threads_log  # keep ref so GC doesn't close
        else:
            self._threads_log_fp = None
        # D-TLS-01 — wrap the socket with TLS when the bundle is
        # present. Cockpit uses https://daemon.meshkore.com:<port>
        # then, no mixed-content / LNA Issues.
        # TLS1 — an expired (or nearly expired) bundled cert takes every
        # browser down while the daemon looks healthy (2026-10-21). Fetch the
        # published one before listening; best-effort, short timeout.
        try:
            refresh_tls_if_expiring(
                Path(__file__).resolve().parent / "tls",
                self._tls_source_url(),
                label="boot-tls-expiry",
                timeout=8.0,
            )
        except Exception as e:  # noqa: BLE001 — never block boot on this
            _log(f"boot-tls-expiry: skipped ({e})")
        bundle = _find_tls_bundle()
        ctx = _build_tls_context(*bundle) if bundle else None
        self._tls_ctx = ctx
        self.tls_enabled = ctx is not None
        if ctx is not None:
            # py-1.15.2 — do_handshake_on_connect=False so accept() returns
            # an un-handshaked SSLSocket immediately; the handshake is then
            # completed on a pool worker (PoolHTTPServer.process_request_thread),
            # NOT in the single accept loop. Previously a slow/half-open
            # client (browsers open speculative connections; the cockpit
            # opens many to the actively-polled project) blocked the accept
            # loop mid-handshake and the kernel refused every other
            # connection → intermittent ERR_CONNECTION_REFUSED that
            # stranded cockpit hydration.
            self.server.socket = ctx.wrap_socket(
                self.server.socket, server_side=True, do_handshake_on_connect=False
            )
        scheme = "https" if self.tls_enabled else "http"
        _log(
            f"meshcore-py listening on {scheme}://127.0.0.1:{self.port} "
            f"(identity={self.identity}, cluster={self.cluster.id}, "
            f"tls={'on (daemon.meshkore.com)' if self.tls_enabled else 'off'})"
        )
        # D-CRON-02: start the scheduler. Ticks every 10s in a background
        # thread; `crons` (cluster config) jobs fire from here, no LaunchAgent.
        # OC-1 (daemon-centralized) — start cron for EVERY registered project,
        # not just the default. Default mode = exactly one context (the boot
        # project) → identical to before; multi-project / future server mode →
        # each context's own scheduler. Empty registry → no-op (no crash).
        for _ctx in self._registry.built_contexts():
            _ctx.cron_scheduler.start()
        # py-1.10.27 — Quota prober. Wakes every 60s, probes paused
        # quota keys, unpauses (or extends pause) based on outcome.
        # Initiative `quota-aware-dispatch`.
        self.quota_prober = QuotaProber(self)
        self.quota_prober.start()
        # Standard v43 §46 — keep every project's store warm and the state of
        # the members this daemon runs current, through the standard's tool.
        self.project_store_sweeper = ProjectStoreSweeper(self)
        self.project_store_sweeper.start()
        # py-1.12.1 — Periodic CDN poll + idle-aware self-update. Honors
        # cluster config `daemon.auto_update` (opt-out) and
        # auto_update_check_interval_sec (default 30 min). Keeps fleets
        # of long-running daemons current without operator action.
        self.version_watcher = VersionWatcher(self)
        self.version_watcher.start()
        self.services.start()  # MSV-2 — only now: the port is ours
        self.panel.start()
        self.local_app.publish(self.port, self.tls_enabled)
        install_launcher(self.global_ledger.root)
        # py-1.12.16 — Chat-session reaper. Sweeps every 30 s for slots
        # whose subprocess exited without runner.done.set() (leaving the
        # conv stuck `live: true`) and for slots running past the
        # hard-timeout. Broadcasts conv.activity {live: false} on reap.
        # Initiative: stuck-live recovery (field report
        # 2026-06-10).
        self.chat_session_reaper = ChatSessionReaper(self)
        self.chat_session_reaper.start()
        try:
            self.server.serve_forever(poll_interval=0.5)
        finally:
            try:
                self.panel.stop()
                self.services.shutdown()
                for _ctx in self._registry.built_contexts():
                    _ctx.cron_scheduler.stop()
                    # JL-1: stop WATCHING the jobs record — deliberately NOT the
                    # child processes. A daemon restart (self-update) must
                    # not take the operator's dev servers down; the next
                    # boot re-adopts the ones still alive.
                    _ctx.jobs_registry.shutdown()
            except Exception:
                pass
            try:
                if getattr(self, "quota_prober", None) is not None:
                    self.quota_prober.stop()
                if getattr(self, "project_store_sweeper", None) is not None:
                    self.project_store_sweeper.stop()
            except Exception:
                pass
            try:
                if getattr(self, "chat_session_reaper", None) is not None:
                    self.chat_session_reaper.stop()
            except Exception:
                pass
            self.cleanup()

    def request_shutdown(self) -> None:
        if self.stopping.is_set():
            return
        self.stopping.set()
        # py-1.12.16+: drain in-flight chat sessions BEFORE tearing down
        # the server. Without this, SIGTERM kills the daemon → propagates
        # to every claude-code subprocess → operator's mid-turn work is
        # lost (field report 2026-06-10: 4-minute-old subprocess died
        # mid-thinking when the daemon was killed to deploy py-1.12.16,
        # the user prompt msg_count went up but no assistant reply ever
        # came back).
        try:
            grace_cfg = (
                self.cluster.data.get("daemon")
                if isinstance(self.cluster.data, dict)
                else None
            ) or {}
            grace_secs = int(
                grace_cfg.get("shutdown_grace_secs", self.DEFAULT_SHUTDOWN_GRACE_SECS)
            )
        except Exception:
            grace_secs = self.DEFAULT_SHUTDOWN_GRACE_SECS
        try:
            in_flight = self._live_sessions_all_projects()
        except Exception:
            in_flight = []
        if in_flight and grace_secs > 0:
            _log(
                f"shutdown: draining {len(in_flight)} in-flight session(s) "
                f"(grace={grace_secs}s) — {in_flight}"
            )
            _debug_emit(
                "shutdown.drain.start",
                msg=f"draining {len(in_flight)} session(s) with {grace_secs}s grace",
                lvl="warn",
                data={"in_flight": in_flight, "grace_secs": grace_secs},
            )
            try:
                self.hub.broadcast(
                    {
                        "type": "daemon.shutting_down",
                        "ts": _iso_now(),
                        "in_flight": in_flight,
                        "grace_secs": grace_secs,
                    }
                )
            except Exception:
                pass
            deadline = time.time() + grace_secs
            while time.time() < deadline:
                try:
                    still = self._live_sessions_all_projects()
                except Exception:
                    still = []
                if not still:
                    _log("shutdown: all sessions drained, proceeding")
                    _debug_emit(
                        "shutdown.drain.done",
                        msg="all in-flight sessions finished cleanly",
                    )
                    break
                time.sleep(0.5)
            else:
                try:
                    still = self._live_sessions_all_projects()
                except Exception:
                    still = []
                if still:
                    _log(
                        f"shutdown: grace expired with {len(still)} session(s) "
                        f"still active — proceeding (subprocesses will die): {still}"
                    )
                    _debug_emit(
                        "shutdown.drain.timeout",
                        msg=f"{len(still)} session(s) still active after {grace_secs}s",
                        lvl="warn",
                        data={"still_active": still, "grace_secs": grace_secs},
                    )
        _log("shutdown requested — closing clients + server")
        try:
            self.hub.broadcast({"type": "daemon.shutdown", "ts": _iso_now()})
        except Exception:
            pass
        # Let the broadcast flush before tearing down
        time.sleep(0.2)
        self.hub.shutdown()
        rl_shutdown(self)  # the local cluster relay: close its sockets
        self.store_watcher.shutdown()
        if self.server is not None:
            threading.Thread(target=self.server.shutdown, daemon=True).start()

    def cleanup(self) -> None:
        try:
            if self.paths.pid_file.exists() and self.paths.pid_file.read_text(
                encoding="utf-8"
            ).strip() == str(os.getpid()):
                self.paths.pid_file.unlink()
        except OSError:
            pass
        try:
            if self.paths.port_file.exists() and self.paths.port_file.read_text(
                encoding="utf-8"
            ).strip() == str(self.port):
                self.paths.port_file.unlink()
        except OSError:
            pass

    def _write_runtime(self) -> None:
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.paths.pid_file.write_text(str(os.getpid()), encoding="utf-8")
        self.paths.port_file.write_text(str(self.port), encoding="utf-8")
