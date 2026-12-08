#!/usr/bin/env python3
"""
projectctx.py — ProjectContext: all PER-PROJECT (per-cluster) state.

DC-1 (initiative `daemon-centralized`). This is the seam for the move from
"one daemon per project" to "one daemon per machine, many projects". It
holds everything rooted in ONE project's `.meshkore/` folder.

Boundary:
- GLOBAL (stays on `Daemon`, NOT here): hub, identity, token, port, the
  HTTP server, VersionWatcher, daemon_version, the stop/serve runtime.
- PER-PROJECT (here): paths, cluster, store_watcher, chat_sessions,
  chat_queue_manager, upload_store, storage_report, quota, runs,
  chat_archive, timeline_rotator, jobs_registry, instructions_renderer,
  cron_scheduler, team_store.

DC-1 keeps exactly ONE context on the Daemon and aliases its attributes
(`self.paths = ctx.paths`, …) so every mixin keeps reading `self.<attr>`
unchanged — zero behaviour change, parity-protected. DC-2 turns this into
a registry keyed by project_id; DC-4 switches handlers to `ctx.<attr>` and
drops the aliases.

Depends on GLOBAL services passed in by the Daemon: `hub` and `identity`.
The project's data is its store (§46): this context only holds the daemon's
own per-project runtime around it.
"""

from __future__ import annotations

from typing import Any

from cluster import Cluster
from hub import ProjectHub
from chat import ChatSessions
from chatqueue import ChatQueueManager
from uploads import UploadStore
from storage import ChatArchive, StorageReport
from quota import QuotaState
from runs import RunStore
from runrotator import TimelineRotator
from jobs import JobsRegistry
from render import AgentInstructionsRenderer
from cronsched import CronScheduler
from team import TeamStore
from storesvc import StoreWatcher
from paths import Paths
from utils import _log


class ProjectContext:
    """All daemon state bound to ONE project's `.meshkore/` folder.

    The cluster config is read first; everything else depends on it."""

    def __init__(self, paths: Paths, *, hub: Any, identity: str) -> None:
        self.paths = paths
        self.cluster = Cluster(paths)

        # DC-6 — every per-project component broadcasts through this proxy, so
        # each event it emits is tagged with this project's id. The cockpit's
        # single WS connection then carries (and routes) events for all
        # projects. project_id = cluster.id (stable, portable).
        self.project_hub = ProjectHub(hub, self.cluster.id)
        phub = self.project_hub

        # Any write to the store (daemon, agent CLI, git) → `project.changed`.
        self.store_watcher = StoreWatcher(paths, self.cluster, phub)

        self.chat_sessions = ChatSessions()
        self.chat_queue_manager = ChatQueueManager(paths, phub)
        self.upload_store = UploadStore(paths, self.cluster)
        self.storage_report = StorageReport(paths, self.cluster)
        self.quota = QuotaState(paths.runtime / "quota-state.json")
        self.runs = RunStore(paths, phub)
        self.chat_archive = ChatArchive(paths)

        # Archive retention: cluster config `storage.retention_days` (0/absent
        # = keep forever).
        _storage_cfg = (
            self.cluster.data.get("storage")
            if isinstance(self.cluster.data, dict)
            else None
        )
        try:
            _retention_days = int((_storage_cfg or {}).get("retention_days") or 0)
        except (TypeError, ValueError):
            _retention_days = 0
        self.timeline_rotator = TimelineRotator(paths, delete_days=_retention_days)

        # Initiative `jobs-and-links` (JL-1) — long-running processes the
        # daemon owns. Construction reconciles `.runtime/jobs.json` against
        # the live process table; it never auto-starts anything.
        self.jobs_registry = JobsRegistry(paths, phub)
        self.instructions_renderer = AgentInstructionsRenderer(paths, phub)
        self.cron_scheduler = CronScheduler(paths, self.cluster, phub, identity)

        # Initiative `agent-team` — the team roster is the store's `members`
        # table; TeamStore reads it. TEG-1: every member with `exposure:
        # external` gets a bearer token in `credentials/team-tokens.yaml`.
        # Idempotent: an existing token is never rotated here (rotation is an
        # explicit endpoint).
        self.team_store = TeamStore(paths)
        try:
            from teamext import TeamTokenStore

            minted = TeamTokenStore(paths).ensure_for_external(self.team_store)
            if minted:
                _log(f"team: minted {minted} external member token(s)")
        except Exception as e:  # noqa: BLE001 — token minting is best-effort
            _log(f"team token mint skipped: {e}")
