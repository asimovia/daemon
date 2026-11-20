"""routes_post.py — route_post, the HTTP POST route table.

Extracted from routes.py make_handler (daemon-architecture-v2 Phase 3c).
Was the Handler._do_POST method; lifted to a free function taking
(self=the live BaseHTTPRequestHandler, daemon=the Daemon). Body is VERBATIM
(only the signature + 8-space dedent changed); Handler._do_* now delegates
here, so dispatch is byte-for-byte identical."""

from __future__ import annotations

import threading
import urllib.parse

from chatqueue import queue_route_post
from debuglog import debug_ingest_http
from folderpick import pick_folder_http
from quota import quota_pause_http
from utils import _debug_emit, _iso_now


def route_post(self, daemon):  # noqa: N802
    p, _ = self._path()
    if p == "/shutdown":
        if self._need_auth():
            return
        self._json(200, {"ok": True, "shutting_down": True, "ts": _iso_now()})
        threading.Thread(target=daemon.request_shutdown, daemon=True).start()
        return

    # TEG-2 — external ask. Matched BEFORE the global portal-token gate:
    # the caller authenticates with the MEMBER's bearer token (validated in
    # the handler; 401/403/404/429 semantics live there). The member token
    # authorizes ONLY this route + /team/requests/* it created — every
    # other route still compares against the portal token and 401s.
    if p.startswith("/team/") and p.endswith("/ask"):
        mid = urllib.parse.unquote(p[len("/team/") : -len("/ask")]).strip("/")
        if not mid:
            return self._json(400, {"error": "team member id required"})
        # CPL-2 (master-copilot) — the machine remote-control token is the
        # operator's hand: it may ask `architect-master` on ANY project
        # (header-routed) WITHOUT the master having `exposure: external`. The
        # handler enforces master-only + bypasses the exposure/member-token
        # checks when `remote` is set; asks to any other member → 403.
        remote = daemon._remote_token_matches(self._bearer())
        return self._json(
            *daemon.team_ask_http(
                mid, bearer=self._bearer(), body=self._read_json_body(), remote=remote
            )
        )

    # CPL-2 (master-copilot) — POST /projects (discover/adopt/create-from-
    # scratch) is reachable with EITHER the portal token (cockpit) OR the
    # machine remote-control token (the operator's hand). Matched BEFORE the
    # global portal-only gate so the remote token isn't rejected there; every
    # OTHER POST route still 401s the remote token at the gate below.
    if p == "/projects":
        bearer = self._bearer()
        if bearer == daemon.token or daemon._remote_token_matches(bearer):
            return self._json(*daemon.project_register(self._read_json_body()))
        return self._json(401, {"error": "unauthorized"})

    # All other POSTs need auth.
    if self._need_auth():
        return

    # multi-provider-agents (MPV1) — save the machine-global clients/providers
    # config (enable clients, per-provider enabled/base_url/small_model, and
    # set/clear API keys). PORTAL-gated (above). Keys land in the chmod-600
    # credentials store, NEVER in clients-config.json. Machine-level.
    if p == "/config/providers":
        return self._json(*daemon.provider_config_set_http(self._read_json_body()))

    # CPL-2 (master-copilot) — rotate the machine remote-control token
    # (PORTAL-gated, NOT the remote token itself). The old value dies with the
    # mint. Machine-level: the X-MeshKore-Project header is ignored.
    if p == "/remote/token/rotate":
        return self._json(*daemon.remote_token_rotate_http())

    # TEG-1 — rotate an exposed member's bearer token (portal-token gated,
    # NOT the member token). The old token dies with the write.
    if p.startswith("/team/") and p.endswith("/token/rotate"):
        mid = urllib.parse.unquote(p[len("/team/") : -len("/token/rotate")]).strip("/")
        if not mid:
            return self._json(400, {"error": "team member id required"})
        return self._json(*daemon.team_token_rotate_http(mid))

    # py-1.2.0 — Daemon self-update (standard v7 §10.4). Driven by
    # the cockpit's auto-update flow on a version mismatch.
    if p == "/self-update":
        return self._json(*daemon.self_update(self._read_json_body()))

    # py-1.10.17 — cockpit log ingestion for the debug stream.
    # Body: one event `{tag, msg?, lvl?, conv?, agent_id?, data?}`
    # or `{events: [...]}`. `src` is always overwritten to
    # `cockpit` so a forged `src: "daemon"` from the wire is
    # impossible.
    if p == "/debug/log":
        return self._json(
            *debug_ingest_http(
                self._read_json_body(), self.headers.get("X-MeshKore-Project")
            )
        )

    # py-1.10.26 — Manual agent-type pause / unpause. Used by
    # the operator when they know they're about to hit the
    # 5-hour wall (preventive pause) or when they've manually
    # cleared a rate-limit and want to resume early.
    #   POST /agent-types/<type>/pause       body: {duration_secs?, reason?}
    #   POST /agent-types/<type>/unpause     body: {}
    if p.startswith("/agent-types/") and p.endswith("/pause"):
        t = p[len("/agent-types/") : -len("/pause")]
        body = self._read_json_body() or {}
        entry = daemon._pause_agent_type(
            t,
            reason=str(body.get("reason") or "operator-paused"),
            duration_secs=body.get("duration_secs"),
        )
        _debug_emit(
            "agent-type.pause",
            msg=f"operator paused {t} until {entry.get('expires_at')}",
            lvl="warn",
            data={"agent_type": t, **entry},
        )
        return self._json(200, {"ok": True, "agent_type": t, **entry})
    if p.startswith("/agent-types/") and p.endswith("/unpause"):
        t = p[len("/agent-types/") : -len("/unpause")]
        cleared = daemon._unpause_agent_type(t)
        _debug_emit(
            "agent-type.unpause",
            msg=f"operator unpaused {t}",
            lvl="info",
            data={"agent_type": t, "was_paused": cleared},
        )
        return self._json(200, {"ok": True, "agent_type": t, "was_paused": cleared})

    # py-1.10.27 — Direct quota-key control. More precise than
    # /agent-types/<t>/{pause,unpause} because it targets the
    # (platform, model) pool directly — useful when multiple
    # types share a pool and the operator wants explicit
    # confirmation about what's being paused.
    #   POST /quota/<key>/pause     body: {duration_secs?, reason?}
    #   POST /quota/<key>/unpause   body: {}
    # NOTE: `<key>` contains a `/` so the URL is /quota/claude-code/auto/pause.
    if p.startswith("/quota/") and (p.endswith("/pause") or p.endswith("/unpause")):
        return self._json(
            *quota_pause_http(daemon.quota, p[len("/quota/") :], self._read_json_body())
        )

    # py-1.20.0 — roadmap wall reorder. Body {id, wall, order}; sets
    # wall_order (+ status when the wall changes) and recompacts the wall.
    if p == "/initiative/reorder":
        return self._json(*daemon.initiative_reorder(self._read_json_body()))

    # U-DAEMON-06: chat dispatch + cancel.
    if p == "/chat/dispatch":
        return self._json(*daemon.chat_dispatch(self._read_json_body()))
    if p == "/chat/cancel":
        return self._json(*daemon.chat_cancel(self._read_json_body()))
    # HD-3 (hierarchical-delegation) — hand a step to a catalog member.
    if p == "/chat/delegate":
        return self._json(*daemon.chat_delegate(self._read_json_body()))
    # BT-13 (base-team) — amend a brief that is already in flight.
    if p == "/chat/amend":
        return self._json(*daemon.chat_amend(self._read_json_body()))
    # BT-19 — a member reports one finished task of its brief mid-turn.
    if p == "/chat/progress":
        return self._json(*daemon.chat_progress(self._read_json_body()))

    # py-1.12.19 — Standard v16 chat-turn queue mutations.
    #   POST /chat/conv/<id>/queue                  {text}      → add
    #   POST /chat/conv/<id>/queue/<itemId>/edit    {text}      → edit
    #   POST /chat/conv/<id>/queue/<itemId>/move    {position}  → reorder
    #   POST /chat/conv/<id>/queue/<itemId>/promote             → head
    # The matching DELETE (remove) is handled in do_DELETE below.
    # ENG1 — POST /chat/conv/<id>/engine {client, provider?, model?} | {clear}
    if p.startswith("/chat/conv/") and p.endswith("/engine"):
        conv = urllib.parse.unquote(p[len("/chat/conv/") : -len("/engine")]).strip("/")
        return self._json(*daemon.chat_engine_pin_http(conv, self._read_json_body()))
    if p.startswith("/chat/conv/"):
        queued = queue_route_post(
            daemon.chat_queue_manager,
            p[len("/chat/conv/") :],
            self._read_json_body(),
            upload_store=getattr(daemon, "upload_store", None),
        )
        if queued is not None:
            return self._json(*queued)
    # py-1.5.0 — Daemon-side archive lifecycle.
    if p == "/chat/archive":
        return self._json(*daemon.chat_archive_set(self._read_json_body()))
    if p == "/chat/unarchive":
        return self._json(*daemon.chat_archive_clear(self._read_json_body()))

    # U-DAEMON-09: simple message append + version stubs.
    if p == "/messages":
        return self._json(*daemon.append_message(self._read_json_body()))
    if p == "/version/next":
        return self._json(
            501,
            {
                "error": "version coordinator not implemented yet",
                "see": "modules/daemon/tasks/V20-version-coordinator.md",
            },
        )

    # U-DAEMON-04: task lifecycle.
    # DC-5 (daemon-centralized) — GLOBAL: register a project by path
    # (scaffolds .meshkore/ if absent). POST /projects is matched BEFORE the
    # global auth gate above (CPL-2 combined portal-OR-remote auth).
    if p == "/tasks":
        return self._json(*daemon.task_create(self._read_json_body()))
    if p.startswith("/tasks/") and p.endswith("/transition"):
        tid = p[len("/tasks/") : -len("/transition")]
        return self._json(*daemon.task_transition(tid, self._read_json_body()))
    if p.startswith("/tasks/") and p.endswith("/cancel"):
        tid = p[len("/tasks/") : -len("/cancel")]
        return self._json(*daemon.task_cancel(tid))
    if p.startswith("/tasks/") and p.endswith("/dispatch"):
        # U-DAEMON-07 territory — spawn a runner for a task.
        # Stub for now: return 501 so cockpit shows a clear error.
        return self._json(
            501,
            {
                "error": "task dispatch (runner) not implemented yet",
                "hint": "follows U-DAEMON-07 worker pool port",
            },
        )

    # py-1.10.0 — Story-run coordinator writes. Endpoints:
    #  POST /runs                   → create new run
    #  POST /runs/<id>/cancel       → cancel (also kills chat session)
    #  POST /runs/<id>/advance      → bump cursor (cockpit-driven)
    #  POST /runs/<id>/finish       → mark done|failed
    #  POST /runs/<id>/stream       → record current stream_id
    if p == "/runs":
        return self._json(*daemon.run_create(self._read_json_body()))
    if p.startswith("/runs/"):
        rest = p[len("/runs/") :]
        if "/" in rest:
            run_id, action = rest.split("/", 1)
            if action == "cancel":
                return self._json(*daemon.run_cancel(run_id))
            if action == "advance":
                return self._json(*daemon.run_advance(run_id, self._read_json_body()))
            if action == "finish":
                return self._json(*daemon.run_finish(run_id, self._read_json_body()))
            if action == "stream":
                return self._json(
                    *daemon.run_set_stream(run_id, self._read_json_body())
                )

    # U-DAEMON-03 finish: declare a new agent.
    if p == "/agents":
        return self._json(*daemon.agent_create(self._read_json_body()))

    # ORC2 — replace the execution queue (the operator's staged order).
    # Body: {"initiatives": ["<id>", …]}. Authed like every other write.
    if p == "/roadmap/queue":
        return self._json(*daemon.roadmap_queue_set_http(self._read_json_body()))
    # RUN-1 — stage the queue and start (or resume) the Orchestrator, so an
    # agent told "run it end to end" can hand the pass to the queue runner.
    if p == "/roadmap/run":
        return self._json(*daemon.roadmap_run_http(self._read_json_body()))

    # Initiative `agent-team` — ATM5: free text → structured member draft
    # (read-only, LLM-backed). Checked BEFORE /team create so the more
    # specific path wins.
    if p == "/team/draft":
        return self._json(*daemon.team_draft(self._read_json_body()))
    # TMR3: duplicate a member card whole (new id, "(duplicate)" name).
    # Checked before the bare /team create for the same reason as /draft.
    if p.startswith("/team/") and p.endswith("/duplicate"):
        mid = urllib.parse.unquote(p[len("/team/") : -len("/duplicate")]).strip("/")
        if not mid:
            return self._json(400, {"error": "team member id required"})
        return self._json(*daemon.team_duplicate_http(mid))
    # v40 §38 — add opt-in cards (planner / reviewer / tester). `{}` lists
    # what is offered; never automatic, never overwrites.
    if p == "/team/optional":
        return self._json(*daemon.team_seed_optional_http(self._read_json_body()))
    # ATM9: create a team member.
    if p == "/team":
        return self._json(*daemon.team_create_http(self._read_json_body()))

    # Standard §20 (v19) — create a pre-modification snapshot bucket. DAH1:
    # this route is what every project's CLAUDE.md has been instructing agents
    # to call since v19; until now it 404'd.
    if p == "/snapshots":
        return self._json(*daemon.snapshot_create(self._read_json_body()))
    # Standard v40 §36.4/§38 — record an independent approval; 409
    # self-approval when the approver authored a commit in the digest.
    if p == "/approvals":
        return self._json(*daemon.approval_create(self._read_json_body()))

    # D-CRON-04: trigger + cancel a cron job.
    if p.startswith("/cron/") and p.endswith("/trigger"):
        jid = p[len("/cron/") : -len("/trigger")]
        run = daemon.cron_scheduler.trigger(jid, reason="manual-trigger")
        if run is None:
            return self._json(
                404,
                {"error": f"no cron job named {jid!r} (or already running)"},
            )
        return self._json(202, run)
    if p.startswith("/cron/") and p.endswith("/cancel"):
        jid = p[len("/cron/") : -len("/cancel")]
        ok = daemon.cron_scheduler.runner.cancel(jid)
        return self._json(200, {"ok": ok, "id": jid, "cancelled": ok})
    # ── Initiative `jobs-and-links` (JL-1) — jobs control plane ──────
    # Any agent (architect, tester, …) creates and drives jobs here; the
    # daemon owns the child process, so it outlives the chat turn and the
    # browser. Every mutation broadcasts `jobs.updated`.
    if p == "/jobs":
        return self._json(*daemon.jobs_registry.create(self._read_json_body()))
    if p.startswith("/jobs/") and p.endswith("/stop"):
        jid = urllib.parse.unquote(p[len("/jobs/") : -len("/stop")]).strip("/")
        ok, msg = daemon.jobs_registry.stop(jid)
        if not ok:
            code = 404 if msg == "unknown job" else 409
            return self._json(code, {"error": msg, "id": jid})
        return self._json(
            200, {"ok": True, "id": jid, "job": daemon.jobs_registry.get(jid)}
        )
    if p.startswith("/jobs/") and p.endswith("/restart"):
        jid = urllib.parse.unquote(p[len("/jobs/") : -len("/restart")]).strip("/")
        ok, msg = daemon.jobs_registry.restart(jid)
        if not ok:
            code = 404 if msg == "unknown job" else 409
            return self._json(code, {"error": msg, "id": jid})
        return self._json(
            200, {"ok": True, "id": jid, "job": daemon.jobs_registry.get(jid)}
        )
    if p.startswith("/jobs/") and p.endswith("/start"):
        jid = urllib.parse.unquote(p[len("/jobs/") : -len("/start")]).strip("/")
        ok, msg = daemon.jobs_registry.start(jid)
        if not ok:
            code = 404 if msg == "unknown job" else 409
            return self._json(code, {"error": msg, "id": jid})
        return self._json(
            200, {"ok": True, "id": jid, "job": daemon.jobs_registry.get(jid)}
        )
    # JL-4 — create/update one bookmark in links.yaml. Matched BEFORE the
    # §13 module patch below: `/links/bookmarks/<id>` is not a module id.
    if p.startswith("/links/bookmarks"):
        bid = urllib.parse.unquote(p[len("/links/bookmarks") :]).strip("/")
        body = self._read_json_body()
        if not bid:
            bid = str(body.get("id") or "").strip()
        if not bid:
            return self._json(400, {"error": "bookmark id required"})
        ok, msg = daemon.links_registry.put_bookmark(bid, body)
        if not ok:
            return self._json(400, {"error": msg, "id": bid})
        return self._json(
            200,
            {
                "ok": True,
                "id": bid,
                "bookmark": daemon.links_registry.get_bookmark(bid),
            },
        )
    # Standard §13 — patch a module's entry in links.yaml.
    if p.startswith("/links/"):
        if self._need_auth():
            return
        mid = urllib.parse.unquote(p[len("/links/") :]).strip("/")
        if not mid:
            return self._json(400, {"error": "module id required"})
        ok, msg = daemon.links_registry.patch(mid, self._read_json_body())
        if not ok:
            return self._json(400, {"error": msg, "id": mid})
        entry = daemon.links_registry.get(mid)
        return self._json(200, {"ok": True, "id": mid, "entry": entry})
    # U-DAEMON-07 + 08: workers + admission stubs.
    if p == "/workers":
        return self._json(501, {"error": "worker pool not implemented yet"})
    # Cluster admission (joining a cluster from ANOTHER device) is a RESERVED
    # FUTURE capability. Today the daemon orchestrates LOCAL agents only; no
    # cross-device membership is wired. Kept as a placeholder so the route
    # contract exists for when off-device orchestration lands. The facilitated
    # cross-device channel work lives in initiative `private-clusters`, which
    # is intentionally NOT routed through the daemon.
    if p.startswith("/admission/"):
        return self._json(
            501,
            {
                "error": "cluster admission is local-only today; "
                "off-device join is a reserved future capability"
            },
        )

    # py-1.11.3 — POST /credentials/<name> is treated as
    # write-or-create (alias of PUT). Some HTTP clients can't
    # send PUT; routing both verbs to the same handler keeps
    # the cockpit's `chatDispatch`-shaped fetch usable.
    if p.startswith("/credentials/"):
        return self._credential_write(p[len("/credentials/") :])

    # CCA1 — sign Claude Code in from the cockpit (machine-level).
    if p == "/clients/claude-code/login/start":
        return self._json(*daemon.claude_login_start_http())
    if p == "/clients/claude-code/login/finish":
        return self._json(*daemon.claude_login_finish_http(self._read_json_body()))
    if p == "/clients/claude-code/login/cancel":
        return self._json(*daemon.claude_login_cancel_http())
    if p == "/clients/claude-code/auth/forget":
        return self._json(*daemon.claude_auth_forget_http())

    # PICK1 — open the OS's native folder dialog for the Add-a-project
    # wizard (a browser cannot read a folder's absolute path). Machine-level;
    # blocks this worker until the operator picks or cancels.
    if p == "/fs/pick-folder":
        return self._json(*pick_folder_http(self._read_json_body()))

    # MeshKore Verify (VRF2) — run the local visual+functional verifier
    # against a public/preview URL and return evidence (shots + flows +
    # console/network + verdict). Body is a verify spec.
    if p == "/verify":
        return self._json(*daemon.verify_request(self._read_json_body()))

    return self._json(404, {"error": "unknown route", "path": p})
