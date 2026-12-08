"""Cluster path layout — the source of truth for every file the
daemon reads or writes inside ``.meshkore/``.

Pure data, no I/O at construction, no threading. The lowest-coupling
module in the package; everything that needs to touch the cluster's
disk layout takes a ``Paths`` instance via constructor injection.

TLS constants live here too because the daemon's TLS bundle resolver
(``_find_tls_bundle``) sits next to ``daemon.py``, not under
``.meshkore/`` — but the filenames are part of the layout contract."""

from __future__ import annotations

from pathlib import Path

TLS_BUNDLE_NAME = "tls"
TLS_CERT_FILENAME = "fullchain.pem"
TLS_KEY_FILENAME = "privkey.pem"


class Paths:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.meshkore = self.root / ".meshkore"
        # Standard v43 §46 — the project store. The daemon never opens these
        # files itself: every read and write goes through the project's own
        # tool (`storesvc.store_call`). Listed here for detection (a project
        # is a folder whose project.db exists), the change watcher and the
        # storage report.
        self.project_db = self.meshkore / "project.db"
        self.journal_db = self.meshkore / "journal.db"
        self.cache_db = self.meshkore / "cache.db"
        self.runtime_db = self.meshkore / "runtime.db"
        self.tool = self.meshkore / "tool" / "meshkore.py"
        self.assets_dir = self.meshkore / "assets"
        self.artifacts_dir = self.meshkore / "artifacts"
        self.credentials = self.meshkore / "credentials"
        self.token_file = self.credentials / "portal-token"
        self.runtime = self.meshkore / ".runtime"
        self.pid_file = self.runtime / "daemon.pid"
        self.port_file = self.runtime / "port"
        self.timeline_dir = self.meshkore / "timeline"
        # py-1.2.0 — where /self-update writes daemon.py + daemon.py.bak.
        self.scripts_dir = self.meshkore / "scripts"
        self.agents_dir = self.meshkore / "agents"
        # Cron scheduler (D-CRON-01..05). State file is gitignored
        # under .meshkore/.runtime/; the logs dir holds per-run captures.
        self.crons_state_path = self.runtime / "crons.json"
        self.crons_logs_dir = self.runtime / "logs" / "cron"
        # JL-1 — jobs runtime state + per-job output logs (gitignored).
        self.jobs_state_path = self.runtime / "jobs.json"
        self.jobs_logs_dir = self.runtime / "logs" / "jobs"
        # py-1.12.19 — chat-turn queue (Standard v16). Per-conv FIFO
        # at `.meshkore/queues/<conv>.json`. Gitignored runtime artifact
        # — operator's typed pending instructions don't belong in git.
        self.queues_dir = self.meshkore / "queues"
        # py-1.12.21 — chat uploads. Image / file attachments sent with
        # /chat/dispatch land here under YYYY-MM-DD/ buckets so the
        # cockpit can render thumbnails. Gitignored (operator inputs
        # may contain anything); retention via the cluster config's
        # `uploads` block (default 30 days), opportunistic GC on every upload.
        self.uploads_dir = self.meshkore / "uploads"
        # Standard §20 (v19) — pre-modification file snapshots. One dated
        # folder per day, one bucket per POST /snapshots call. Gitignored;
        # retention via the cluster config's snapshots.retention_days
        # (default 7), swept opportunistically on every create.
        self.snapshots_dir = self.meshkore / "snapshots"
