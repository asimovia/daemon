## py-1.54.0 — 2027-01-01 — The owner can end a handover from the panel

- While an agent holds a service, the daemon asks projects.meshkore.com every 10 s whether the owner ended that handover. It is the only thing the panel can ask, by the handover's id and nothing else; each order is signed with the owner's passkey there, delivered once and dropped after two minutes. The daemon checks that this handover is still the current one, gives the service back as `/cancel` does, and reports the outcome.
- `services take --session …` no longer takes the surrounding Claude session for the agent's own.

## py-1.53.0 — 2027-01-01 — A service can be lent to an agent

- `POST /services/<key>/take` and `/release`: an agent takes a service before it stops, restarts or replaces it. The daemon stops its own copy (unless `keep`), pauses always-on and refuses every other start, stop or change, also from `/jobs`, until it is given back; then it starts the service again if it was running. One holder at a time, kept in `<ledger>/handovers.json` (0600) across restarts.
- `/cancel` ends a handover by its id, for the operator. `/replace` stops the copy an agent left on the port after giving the service back, and only that process.
- `GET /services` rows carry `handover` (who, why, since, and whether the holder's session is `alive`, `ended` or `unknown`) and `leftover`. An ended session is shown, never acted on.
- `daemon.py services [take|release <service>]` and `daemon.py services mcp` (stdio), also as `<ledger>/bin/services`. Feature `handover.v1`.
- The panel is told the kind of agent, its project, since when and the session's state. `GET /panel` carries `main`, the projects the owner put first at the panel.

## py-1.52.1 — 2027-01-01 — A stop ends the process

- After a clean stop the process ends at once. It used to wait for its HTTP workers, so a client that kept its connection in use (the menu bar app, an open cockpit) could hold the process and its port for good.

## py-1.52.0 — 2027-01-01 — A key of its own for the menu bar app

- `<ledger>/local-app.json` (0600): the daemon's address and a key that opens only `GET /services*`, the start, stop, restart and always-on of services already defined, and `/panel`. It cannot define or delete a service, nor reach any project. Feature `localapp.v1`.
- `GET /panel`, `POST /panel/pair` (a one-time link) and `DELETE /panel`: the same as `daemon.py panel`, over HTTP.
- `GET /services` rows carry `project_name` and `page` (the address to open).

## py-1.51.1 — 2027-01-01 — A mention of an app is not the app

- `health: {"type": "process"}` looks at the program (its executable path, or the script an interpreter runs), not at the whole command line: a shell or a search that named the app was taken for it.

## py-1.51.0 — 2027-01-01 — The machine's services at projects.meshkore.com

- `daemon.py panel` connects this machine to the private panel: it creates the machine's key (`<ledger>/panel.json`, 0600) and opens a one-time link where the owner creates a passkey. `daemon.py panel off` removes the machine and its data. Nothing is sent before the first run.
- While connected, the daemon reports project and service names, phase, port, link and always-on, when they change and every 5 minutes. Commands, paths, notes, logs and keys never leave the machine, and the panel's answer is never an order.
- `link` on a service: its public address (https, with no credentials, query or fragment). A service with only a link is something published elsewhere; the daemon checks every 10 minutes that it answers. Feature `panel.v1`.

## py-1.50.0 — 2027-01-01 — Services that are apps: how to stop them, how to see them

- `stop_command` on a machine service: run first when it is stopped or restarted, for services whose process is not the one the daemon holds (`open -W` on a Mac app). The process group is still signalled afterwards.
- `health: {"type": "process", "match": "<part of the command line>"}` for a service with no port. An instance the daemon did not start is shown as `external` and never doubled.

## py-1.49.0 — 2027-01-01 — Machine services: always-on, one view of the machine, updates in place

- `GET /services` lists everything that runs on the machine: the jobs of every registered project plus services defined for the machine alone in `<ledger>/services.json` (0600). Portal-gated, machine-level. Feature `services.v1`.
- **Always-on**: `POST /services/<project>/<id>/always-on {"enabled": true}`. The mark is machine-local and never read from a project. A crash is started again after a growing wait (2 s to 5 min); eight short runs in a row halt it; a stop somebody asked for holds, also across a reboot. If a project's job changes afterwards it is not started until always-on is turned on again. A port taken by another process is left alone.
- **Observed services**: a launchd job, another app or a child of another service is reported (`launchd`, `observed`, `parent`) and never started, stopped or duplicated.
- `health` on a job or service (`http`, `https` or `tcp`, loopback only, with accepted codes).
- Updates on macOS and Linux replace the daemon **in place** (same pid). The detached replacement made launchd lose the daemon and start a second one every 10 s that could not bind.
- Under launchd, a daemon that finds another one on its port waits and takes over when that one ends.
- Jobs: an adopted job that exits is noticed, with its exit code, a pid from before a reboot is never adopted, a run's log is cut at 10 MB and each job keeps 10 runs.

## py-1.48.2 — 2026-12-26 — Standard 46 context contracts

- Accept tool 46.0.0 alongside earlier pins. Seed principal and delegated roles with the context and evidence checks in HR-37.

## py-1.48.1 — 2026-12-22 — Pins tools 45.3.0 and 45.4.0 (context as source, loops)

- `ST_TOOL_PINS` adds tool 45.3.0 (standard §3.5 "context is the source of
  knowledge", HR-36) and tool 45.4.0 (standard §12.1 loops: `loops`,
  `loop tick|done|pause|resume`). Earlier published builds stay accepted.
- The seeded cards (Architect, Developer, Planner, Reviewer) decide from the
  owning context document and keep it up to date in the same change; the
  reviewer checks the diff against it.

## py-1.48.0 — 2026-12-18 — Local cluster relay (collaboration, connection mode 2)

- The daemon is a meeting point for private clusters on loopback: `POST /v1/clusters`, `GET /v1/clusters/<id>/ws` (WebSocket), `DELETE /v1/clusters/<id>`, `GET /v1/clusters`. The wire is the cloud relay's for collaboration traffic (`ready` with `features` and `roster`, `presence` with `meta`, `message`, `ack`, `error`, `closed`; strict frames; proof of key on connect; takeover 4001). Nothing leaves the machine and no message is stored.
- Loopback peers only, the daemon's own host names only, no request with an `Origin` header, no CORS header. Cluster tokens gate it; the portal token plays no part.
- `GET /health` lists the feature `cluster.relay.local.v1`.
- Cluster records (id, name, token hashes) live in `<daemon home>/relay/clusters.json`, mode 0600.
- A daemon nobody asks for a cluster is unchanged: no thread, no file, no directory and no port of its own for the relay.

## py-1.47.1 — 2026-12-16 — Pins tool 45.1.0 (communications as records)

- `ST_TOOL_PINS` adds tool 45.1.0 (standard §5.6, HR-35, and the extra-field
  filters of `query`). Earlier published builds stay accepted.

## py-1.47.0 — 2026-12-16 — Standard v45: pins tool 45.0.0, a team of one

- `ST_TOOL_PINS` adds tool 45.0.0, the build of standard edition 45. Earlier
  published builds stay accepted.
- New projects are seeded with the Architect (`a01`) alone. `developer`,
  `git-manager`, `deployer` and `consultant` are optional cards, offered with
  `planner`, `reviewer` and `tester` through `POST /team/optional`.
- An id in the project's `retired_members` config row (`meshkore.py retire`)
  is never seeded again, and `POST /team/optional` skips it with the reason.
- The agent-files renderer also re-renders when the `agent_files` config row
  changes; the tool writes only the files the project selects (standard
  §14.4).

## py-1.46.0 — 2026-12-14 — Standard v44: pins tool 44.0.0

- `ST_TOOL_PINS` adds tool 44.0.0, the build of standard edition 44 (§4.6,
  the scope tree). The earlier builds stay accepted.
- A project on edition 44 needs this daemon. An older one answers
  `409 unpinned_tool`.
- The agent briefing lists `tree [<scope>] --open` and
  `query task under=<scope>` with the read commands.

## py-1.45.2 — 2026-12-10 — Store refusals answer 409 on every route

- A project whose tool the daemon will not run (unmigrated, or a tool build this daemon does not pin) now answers `409` with `error`, `detail` and `fix` on every route that reaches the store, the team gateway (`POST /team/<id>/ask`) included. It used to answer `500 internal daemon error` there, so an external caller could not tell a version lag from a crash. The `fix` names both remedies: update the daemon to the current release, or the tool to the published build.

## py-1.45.1 — 2026-12-09 — Accept tool 43.0.1

- Pins the standard's tool 43.0.1 (its canonical preamble states that `.meshkore/` is development-only and how credentials are kept, shared or encrypted). 43.0.0 stays accepted, so projects that have not refreshed their committed copy keep working; `render` with the new tool refreshes the agent files.

## py-1.45.0 — 2026-12-08 — Standard v43: the daemon as a client of the project store

Projects on an earlier edition answer `409 not_migrated` on their project-data routes until they run `meshkore.py migrate` (guide: `https://api.meshkore.com/v1/standard/companions/migrate-to-v43.md`); chat keeps working, and the daemon never stops for them.

- Project data (standard v43 §46): a project is `.meshkore/project.db` + `journal.db`, read and written only through the project's own tool (`.meshkore/tool/meshkore.py`, loaded in-process from a pinned build). `storesvc.py` holds the helpers (`store_json`, `store_get`, `store_rows`, `store_config_get/set`, `store_log`, `cluster_config`), the `/project` views (`base`, `show`, `search`, `query`, `ready`, `agents`, `history`, `hint`, `diary`) and `POST /project` (tool argv).
- Removed the markdown-tree storage and its routes: `state.py`, `statebuild.py`, `integrity.py`, `integritycheck.py`, `registries.py`, `workflows.py`, `walls.py`; `GET /state*`, `/reload`, `/tasks*`, `/docs/*`, `/modules/*`, `/log*`, `/context*`, `/knowledge*`, `/protocols*`, `/workflows*`, `/links*`, `/initiative/walls`, `POST /initiative/reorder`, `POST /tasks*`, and team CRUD (`GET /team`, `POST /team`, `PATCH`/`DELETE /team/<id>`, `POST /team/<id>/duplicate`). Members, tasks and initiatives are edited with the tool (`new`, `set`). Kept: `/roadmap/run|live|queue`, chat, `/team/<id>` (one member + its A2A card), `/team/<id>/token/rotate`, `/team/draft`, `/team/<id>/ask`, snapshots, `/health`.
- Where `/state` data lives now: cluster id/name/type and daemon version in `/health` (`cluster_id`, `cluster_name`, `cluster_type`, `version`); project data in the `/project` views. WS `state.rebuilt` is replaced by `project.changed` (any write to project.db or journal.db, by the daemon, an agent CLI or git) and `project.state` (live agent state in runtime.db).
- Cluster config: every setting (ports, crons, `daemon.auto_update`, snapshots, uploads, debug, delegation caps) is read from the `cluster` config row (JSON body), keys unchanged; the store watcher reloads it on change.
- Spawn and prompts: the project context of a turn is the tool's `base --for <member>` (map, now, pinned docs, the member's slice and role prompt). Readiness, roadmap snapshots, anchoring, task progress and resolutions (`resolution` column) go through `query`/`set`/`new`; the diary through `log`.
- Agent files: CLAUDE.md, AGENTS.md and GEMINI.md come only from the tool's `render` (config rows `preamble`, `operator_block`), at boot and whenever either row changes. The canonical preamble travels inside the tool, whose `render` refreshes the `preamble` row; the daemon no longer fetches or writes it (the remote refresh, its required-section check and the scaffold's offline fallback are removed). The VersionWatcher still surfaces standard drift. `.clinerules` and `.cursor/rules` are no longer written.
- Team: member engine edits made through the tool (`set <member> provider=… model=… effort=…`) re-stamp the open convs bound to that member, via the store watcher. The external gateway reads `exposure` from the store on every ask, so `set <member> exposure=internal` refuses the member's existing token at once.
- Scaffold (`daemon.py init` and first boot): places the pinned tool (`MESHKORE_TOOL_SOURCE` or the published URL, checked against the pins), runs `init`, writes the `cluster` config row, preamble, operator block, modules, a starter task and the base team, then `render`. A folder that still holds an edition-42 tree is refused with the `migrate` fix, at boot and on `POST /projects`.
- Conformance (`conform.py`): reads `.meshkore/` data from project.db (`method.files_note`: a path is the id of a records row; criteria and decisions are docs rows; initiatives are rows); the context map is the docs `node`/`parent` columns (R-CTX-1, R-CTX-3); R-L0-1 checks project.db, journal.db, the tool and the `cluster` config id; rules deprecated at the evaluated edition (R-CTX-2 at 43) are reported `deprecated` and never gate a level. Still data-only: no subprocess, no socket.
- Tests: fixture projects are built with the tool (an edition-42 tree imported with `migrate --apply`, or `init` + `new`/`set`); conformance fixtures moved to edition 43; tests of the removed storage and routes deleted; new tests for the gateway revoke, the engine sync through the watcher, the render loop and the scaffolded store.

## py-1.44.0 — 2026-12-05 — Standard v42 privacy, untrusted external asks, Windows boot

- Agent instructions (PRIV-2, standard v42 §17.7): `refresh_from_remote` refuses a fetched preamble that lacks a required section (Privacy & publication, commit attribution, initiative anchoring, logs, clean repo root), keeps the previous block and broadcasts `agent_instructions.missing_section`. The required list comes from `standard.json`, with a built-in fallback. The offline fallback preamble carries the v42 privacy rules, and new projects pin standard 42.
- External asks (SEC-INJ-1): text that reaches a team through `/team/ask` from outside is fenced with a random tag and marked as untrusted input, with caps on attached documents (8) and their size (20 000 characters each). Only the remote branch forwards context documents.
- Projects (INC-4): a request naming a project the daemon does not serve gets `404 unknown_project` instead of silently landing in the home project. Machine-level routes are unaffected.
- Windows (GH1-WINBOOT): every text read and write names `encoding="utf-8"`, so the daemon boots on Windows without `PYTHONUTF8=1`. `tests/test_text_io_encoding.py` keeps it that way.

## py-1.43.0 — 2026-11-20 — Standard v40: the engineering method

The daemon implements the daemon side of MeshKore Standard v40 (§29–§43).

- `conform.py`: the reference evaluator `meshkore conform`. Data-only — it reads files and evidence records and never runs project code. It evaluates against the project's pinned edition (`--target` = preview), earns levels strictly, reports staged admission rules as `would-deny`, and trusts evidence only from registered ed25519 runner keys. Ships with per-rule fixtures (pass/fail/na/infra) for all 57 rules.
- `GET /conformance`: claimed vs met per component (`?full=1` per rule, `?target=N` preview). The rule registry is read from a cached copy of the published `standard.json`.
- Independence: delegation records the member's `author_principal`; commits listed in a report are bound to it; `POST /approvals` refuses `409 self-approval` when the approver authored a commit in the digest; `GET /approvals` lists records.
- Team: optional `can_be` field; reviewer `findings` carried to the parent; opt-in `planner`, `reviewer`, `tester` cards through `POST /team/optional`; the Architect body follows §42, and unedited shipped bodies are upgraded.

## py-1.42.11 — 2026-11-07 — Deleting a team member keeps its card

A team card carries prose an operator may have spent weeks on, and deleting a member unlinked it. meshkore's own `seo` card was lost exactly this way: `seo` was listed among the retired seed ids although it was never a seed — the operator created it on 2026-08-04 — so the v36 migration hard-deleted it with no copy anywhere.

- `team_delete` now moves the card to `.archive/` instead of unlinking it. It is one `mv` from being restored, and the roster never looks inside a dotted subdirectory, so an archived member stays gone from the team. Deleting a second card of the same name never overwrites the first archive.
- `seo` leaves the retired-seed list, with a note saying why it must not come back.

## py-1.42.10 — 2026-10-21 — The sign-in code is actually submitted

Both live sign-ins after py-1.42.9 waited 60 s with no answer. The daemon wrote the code and Enter in one go; for a real code (~90 characters) Claude Code treats that as a paste and keeps the Enter inside it, so nothing was submitted (a 24-character test code did not show it). The code and Enter are now separate writes; verified against the real CLI with a 92-character code (answered in 0.8 s). On failure the daemon now logs what the CLI printed, with anything token-like masked.

## py-1.42.9 — 2026-10-21 — Claude Code sign-in from the Architect completes

The first live sign-in hung on "Connecting…". `claude setup-token` ran with its output on a terminal, where its interface redraws only the characters that change, so the printed token could reach the daemon incomplete and was never recognised ("Request failed" arrived as "Requst failed"). Its output now goes through a plain pipe (the code prompt keeps a terminal for input), so the token arrives whole. A rejected code now fails at once with Claude Code's own message instead of after 60 s, and spaces or line breaks picked up when copying the code are removed.

## py-1.42.8 — 2026-10-21 — The loopback certificate renews itself

The bundled `daemon.meshkore.com` certificate expired on 2026-10-20. The daemon kept answering, but every browser refused it and the cockpit said "The daemon is not running" on every machine. A cert only arrived with a new daemon version, and the CDN never served the `tls/` files (it answered with the cockpit page).

- At boot and on every version-watcher tick, a cert within 21 days of expiry is replaced by the published one (`<update-source>/tls/{fullchain,privkey}.pem`), only if the pair loads together and lasts longer, and the live listener takes it without a restart.
- The renewed certificate (valid to 2027-01-19) is published next to the bundle; `tls/renew.sh` works from the split repos again and publishes it too.

## py-1.42.7 — 2026-10-20 — Sign Claude Code in from the Architect

When the Claude Code CLI's own login expired, every claude-code turn answered "Failed to authenticate: OAuth session expired" and getting back meant an interactive login in a terminal and a pasted code. The daemon now drives `claude setup-token` for the cockpit:

- `POST /clients/claude-code/login/start` → the sign-in page URL; `POST …/login/finish {code}` → the one-year token is stored in the machine credentials (0600, never returned over HTTP); `…/login/cancel`; `POST /clients/claude-code/auth/forget`.
- `GET /clients/claude-code/auth` → whether a token is stored and until when, plus the CLI's own login.
- Native-Anthropic claude-code turns get the stored token as `CLAUDE_CODE_OAUTH_TOKEN`; custom providers are untouched.

Feature `clients.claude-login.v1`.

## py-1.42.6 — 2026-10-20 — The engine picked in the chat header applies at once

The header's engine reached the daemon only with the operator's next message, so every turn the daemon started itself — a child reporting back, the queue, delegated children, which inherit their parent's engine — kept the old pin. On ACME the Architect was switched to Claude Code in the header but kept running on Muse for a day (billed to Meta AI), while the header showed Claude because it read the member card.

- `POST /chat/conv/<id>/engine {client, provider?, model?}` pins the engine now; `{clear: true}` hands the conv back to its member card.
- Conv summaries carry `engine_pin`, so the header can show what really runs.
- Every `chat.assistant.final` records the `client`, `provider` and `model` that produced it.

Feature `chat.engine-pin.v2`.

## py-1.42.5 — 2026-10-14 — The text before a tool call is never left unsent

Text deltas are throttled to one broadcast every 0.2 s, so the tail of a burst waited for the next delta. When the agent then started a long tool, that tail stayed unsent for as long as the tool ran: on ACME the Architect's message showed cut mid-marker (`…re-despliegue.⟦anchor`) for minutes while a sweep ran. The pending text is now flushed before every tool call.

## py-1.42.4 — 2026-10-04 — "Browse…" opens the computer's folder window

The Add-a-project wizard only accepted a pasted path: a browser cannot read a folder's absolute path. The daemon runs on the operator's machine, so `POST /fs/pick-folder {prompt, start?}` now opens the operating system's own folder dialog (macOS `choose folder`, Windows FolderBrowserDialog, Linux zenity/kdialog) and returns `{path}` or `{cancelled: true}`. One dialog at a time (409 while one is open); a host with no display answers 501 and the cockpit keeps the paste field. Feature `fs.pick-folder.v1`.

## py-1.42.3 — 2026-09-29 — Messages typed in the cockpit are labelled "the operator"

When several messages arrive during a turn they are merged and labelled. The cockpit sends them with author `architect` (the Architect IDE), which was rendered as ``from `architect` `` — so the coordinator read the operator's requirements as if another agent had written them (ACME, 2026-09-29). They now read "from the operator"; agent authors (`delegate:`, `amend:`, wakes, crons…) keep their labels.

## py-1.42.2 — 2026-09-29 — Hotfix: a tool call no longer hangs the turn

py-1.42.0 changed `_note_action`'s signature (BT-20) and left one call site passing the old arguments. The first tool call of every turn raised `TypeError` in the reader thread; with nobody draining the child's stdout the pipe filled, the agent blocked with zero CPU, and the reaper cancelled it 45 minutes later as "hung". On ACME the Architect's seven queued messages each burned 45 minutes that way overnight (23:23–04:40Z).

- The call is fixed.
- The reader loop now catches any failure handling one event, logs it (`runner.event-failed`, with the traceback) and keeps reading, so a bug in event handling can no longer freeze a turn.
- New tests run real Muse and claude-code tool-call output through the actual reader loop (the unit tests only called the helper directly).

## py-1.42.1 — 2026-09-29 — Images reach the agent; a queued message keeps its images

Field report: an image attached to a scheduled (queued) message was gone from the queue — and, looking closer, images never reached the agent at all.

- **Images reach the agent (ATT1).** `/chat/dispatch` saved images under `.meshkore/uploads/` and showed them in the thread, but the turn got only the text: "revisa las imágenes" was answered without looking. The agent's prompt now lists each image's local path and asks it to open them; the thread still shows the operator's own text.
- **Queued messages keep their images.** `POST /chat/conv/<id>/queue` accepts `images` (same shape as dispatch), saves them and stores the manifest on the item as `attachments`; when the queue flushes, the message lands on the wall with its thumbnails and the agent gets the paths. An image-only queued message is valid. Feature `chat.queue-attachments.v1`.

## py-1.42.0 — 2026-09-29 — One coordinator: the Architect runs the queue; members work in parallel

Motivation: a delegating agent sat idle while the delegated one stalled; orchestration should always start from the main Architect.

- **The Orchestrator is retired (BT-19).** `/roadmap/run` (and the cockpit's Run) stages the queue and hands it to the project's Architect, which delegates straight to members; it gets the `## Execution queue` section and a short `## Running the queue`. A turn aimed at a new `roadmap-architect-*` conv is routed to the Architect. The sweep archives idle `roadmap-architect-*` convs and re-parents any open request whose parent is archived to the Architect, with one `[inherited work]` message.
- **Parallel members.** Card key `sessions: single|per-brief` (default per-brief; `git-manager` and `deployer` single). A per-brief member gets a fresh session per brief, capped by `wave_cap` per parent, closed when it answers.
- **Progress per task.** `POST /chat/progress {conv, summary, for?}` wakes the parent without closing the request; briefs naming several tasks ask for it after each one.
- **You can see what a member is doing (BT-20).** Every tool call pushes a `conv.progress` frame at once (not only on the 30 s tick) carrying `action_counts` — the turn's tool calls by name, which the cockpit turns into one summary line; `current_turn` has it too. A `Bash` with a description is shown by its description, not the script path. Feature `chat.action-counts.v1`.
- **No echoes.** Amendments still queued for a request that closes are dropped before the follow-up turn; a `success` report without a commit (git-manager teams) no longer reads as "✗ no-commit".

## py-1.41.0 — 2026-09-28 — Nothing the operator says gets lost; delegation shows in the parent's thread

Motivation: a queued message never entered the turn, and delegated work should show up in the chat as live cards with short progress summaries.

- **Self-update waits for every project (BT-14).** The version-watcher, `/self-update` and the shutdown drain only looked at the home project's live turns, so the py-1.40.0 upgrade restarted mid-turn in ACME and dropped a queued message. They now aggregate live turns and pending follow-ups across all projects.
- **Follow-up turns keep their project and engine (BT-15).** The turn that answers messages sent mid-turn was spawned from a thread with no project bound: it ran on the home project's settings (`claude-code` instead of the pinned Muse) and the reaper killed it 13 s later (`done-set-but-slot-held`). The project is now captured and re-bound; a slot handing over to its follow-up is protected, the reaper only pops the slot it inspected, and a follow-up that fails or is reaped says so in the thread naming the messages it carried. Also fixes `anchor.py` importing `atomic_write_json` under an alias the flat bundle strips (`_atomic_write_json is not defined`).
- **Delegation events (BT-16).** The parent's thread records `delegate.sent`, `delegate.progress`, `delegate.report`, `delegate.amended` (timeline + WS, returned by the messages API). Live turns expose `current_action {tool, target, since}`; an idle parent waiting on a child exposes `{tool:"waiting", target:"<member> · <task>"}`.

## py-1.40.0 — 2026-09-28 — The Orchestrator answers to the Architect; finished sessions leave

Motivation: the Architect chat alone should show whether the roadmap is moving, and finished member sessions should not linger.

- **`/roadmap/run` from a conv is a delegation (BT-10).** With `from_conv` the Orchestrator now holds an open request from that conv: it nests under the Architect in the rail and its reports wake it. It reports `status:"progress"` when each initiative closes (wakes the parent, closes nothing) and a final report at the end of the pass or when blocked on the operator. Each start without a live pass opens a NEW conv; the idle previous one is archived. A turn that ends with no report while work is still running no longer closes its requests.
- **Delegated sessions close when done (BT-11).** A member session (`mb-*` / `spawned_by_delegation`) that answers its last request is archived after its parent's wake; the next brief opens an empty `mb-<member>-<hex>`. While it holds requests it is still one session (HD-12 batching). A sweep at start and every 30 s archives idle ones. `_onboarding_v1`, operator-opened tabs and an operator-started Orchestrator are never archived.
- **Amend in flight (BT-13).** `POST /chat/amend {parent_conv, text, request_id?}` records the change on each open request (`amendments[]`) and delivers it to the child, merged into its next step if mid-turn; a child that already delegated amends its own children first. Members see their held requests with amendments; a conv with work out gets an `## In flight` section, and the operator's agent checks every operator message against it before answering. Several queued messages now arrive numbered (`Message i/N — from …`) instead of glued together — that is how an operator correction got buried on ACME.
- **a01** is told the pass is its child: never "it will notify you" — relay each report in one sentence.

## py-1.39.0 — 2026-09-28 — A base team, and an Architect that coordinates (standard v38)

Motivation: an Architect launches the members it needs, each loads its own prompt, does the work and reports back; agent-to-agent messages are JSON, but what humans read must be prose.

- **Base team.** A new project is seeded with `a01` (Architect Agent, coordinates), `developer` (does not commit), `git-manager`, `deployer` and `consultant` (`exposure: external`, token minted). An existing project gets the missing ones once, on its first resolve (`team-offered-v38.json`; a deleted card stays deleted); an external card counts as the consultant; `a01`'s body becomes the coordinator only if it is still the v37 text we shipped. `developer`/`deployer`/`consultant` are off the retired list. `/team` rows carry a derived `summary` (the card's first sentence).
- **The context slice replaces the default.** A member with `context:` gets only those branches pinned; the knowledge map still lists everything. Keys resolve by node id or context file stem, and projects without `_index.yaml` get the same rule (the rest as a list of paths).
- **`delegate` first.** `## Your team` presents delegate as the default and `become` as a one-step switch; a child whose profile leaves commits to `git-manager` reports `commit: null` + `files`, and is told never to echo the report object in its prose.
- **Markers never leak.** `⟦report⟧ {..}⟦anchor⟧ {..} prose` on one line (Muse, ACME) matched nothing and reached the chat whole, next to a bare echo of the same object. Markers are now read with `raw_decode` wherever they sit; the payload ends at its own brace; a bare echo of the report is dropped; `status: done` reads as `outcome: success`.

## py-1.38.7 — 2026-09-28 — A backticked commit counts; Muse turns show what they ran

After a first night-long Orchestrator pass it was hard to tell what had happened. It had worked all night — 15 tasks, each committed and pushed — but two things made that hard to see.

- **Every task came back "✗ no-commit".** Agents write the sha in backticks ("shipped in commit `32ac6cd`") and the commit pattern (`commit[:\s]+<sha>`) never matched it, so each wake told the Orchestrator the child had not shipped and each cost a turn to overrule. The pattern now accepts a quote or backtick around the sha and the plural "commits"; the sha is still verified with `git cat-file`.
- **Muse tool calls had no arguments on the timeline.** Muse reports a tool's arguments only in its result; the driver now keeps `command` / `exit_code` / `status` / the last 400 chars of output on `tool.result.detail`. A loop of 300-second `bash` timeouts can now be read back command by command.

## py-1.38.6 — 2026-09-27 — "Run it to the end" reaches the Orchestrator; a pinned engine travels

Motivation: a run asked to execute a project end to end kept stopping; the Orchestrator should take tasks in order and run them until done.

- **`POST /roadmap/run`** `{initiatives?, from_conv?}` — stages the execution queue (the given ids, else the current queue, else every `active`/`next` initiative in roadmap order) and starts the Orchestrator (`roadmap-architect-*`, reused when one exists), or answers `200 already_running` when it is mid-turn (it re-reads the queue on its next wake). `409` when nothing is programmed. Until now only the cockpit's Run queue button could start a pass, so an Architect told "don't stop" did one long turn and waited.
- **The operator's agent is told how.** A `## Running the plan to completion` section in the briefing of the coordinator conv (depth 0, never a worker, never the Orchestrator itself): make the roadmap say what to run, call `/roadmap/run`, say so, end the turn.
- **A pinned engine is the whole engine, and it travels.** A wake on a conv pinned to Muse from the header ran Muse with the member card's `opus`; it now keeps the conv's model and effort, and under a pinned client that differs from the card's, "no model" means that CLI's default. A child started by a pinned conv (the Orchestrator it launched, its workers) inherits the pin — in ACME every task would otherwise have run on Claude Opus.
- `/health.root` — the resolved project's folder, for the cockpit's session reference.
- Feature flag `roadmap.run.v1`.

## py-1.38.5 — 2026-09-27 — Switch a conv's code client from the chat header

Motivation: the header could change model and effort but not the client (Muse, Claude Code, Codex); a switch should apply on the next prompt, with a chat separator marking the new client and fresh context.

- **`/chat/dispatch {client, provider, pin_engine: true}`** pins the conv's code client in its sidecar (`engine_pin`). It beats the member card on every later turn — wakes, queued messages, Run All — not only the one the cockpit sent. Saving the member card's ENGINE drops the pin and broadcasts `conv.engine_unpinned`, so the card wins again everywhere.
- **Engine change → divider.** Each turn compares its engine with the one the conv last ran on (`engine_seen`). Any change appends a persisted `chat.notice {reason: "engine"}` ("New code client from here: codex · … (was claude-code · opus)"), returned by `/chat/conv/<id>/messages` like `chat.error`.
- **A new client gets the full briefing.** A fresh CLI knows nothing its predecessor was told, so the first turn after a client change is briefed as a first turn (role, member profile, project onboarding) plus a short "you are a new session" section. A model change on the same client is only marked, not re-briefed.
- Feature flag `chat.engine-pin.v1`.
- **A retired member id no longer loses the message.** A tab that had cached `architect-master` (renamed to `a01` by GA-9) got `400 unknown team member` on every turn. When the requested id is gone and the conv is bound to a member that exists, the dispatch uses the binding (`_heal_dispatch_member`).

## py-1.38.4 — 2026-09-27 — `/health.home` carries absolute start AND stop commands

Motivation: the Architect should print a complete start command (absolute path) and its matching stop command.

- `home.start` / `home.stop` are now `"<home>/meshctl.sh" start|stop` — absolute, runnable from any directory. The cockpit remembers both and shows them on the no-daemon screen and in Config.
- Alongside (meshkore-server): `meshctl.sh start` launches the daemon in its own session (`setsid`), so closing the VS Code / Terminal that ran it no longer takes it down. Verified by killing the launching shell: the daemon kept serving 8/8 projects.
- The launchd residency of py-1.38.2 is withdrawn on this machine: macOS privacy (TCC) blocked a launchd-spawned Python from `~/Documents` and 5 of 8 projects answered 500. `make install` now verifies and rolls itself back.

## py-1.38.3 — 2026-09-27 — `/health.home` is where daemon.py lives, not `~`

- py-1.38.2 derived the home from the global ledger root, which defaults to `~/.meshkore` — so the live daemon answered `home.path = /Users/<you>` and the cockpit would have sent the operator to their home folder. The home is where the running file lives (`<home>/.meshkore/scripts/daemon.py` → `<home>`), falling back to the boot root for a daemon run from a source checkout. Caught on the first live `/health` after the release; the test now refuses `~`.

## py-1.38.2 — 2026-09-27 — The version watcher was dead fleet-wide; the daemon says where it lives

After a reboot took the daemon down, every cockpit tab showed eight "start me" rows. The daemon is one process per machine, so one screen should say where it lives, how to start it, and keep it resident.

- **The version watcher had been failing on every tick for months.** `fetch_head_bytes` asked the CDN for `Range: bytes=0-8191` and delegated to `fetch_bytes(max_bytes=8192)`, whose contract is "raise on oversize". Cloudflare Pages ignores the Range and answers 200 with the whole 1.2 MB bundle, so each tick logged `response exceeds 8192 bytes` and no running daemon ever learned a new version existed — only the boot-time check (which fetches the whole file) updated anything, and only on a restart. The helper now reads at most `n` bytes and returns them, as its docstring always claimed.
- **`/health.home`** — `{path, start, resident}`: the server home (the folder whose `.meshkore` is the machine-global ledger), the exact command that starts the daemon from it (`cd "<home>" && make start` when the home has `meshctl.sh`, the plain interpreter form otherwise), and whether a launchd agent keeps it alive. The cockpit remembers it on every connection (`lib/daemon-home`, `mc-daemon-home-v1`) so that the "no daemon" screen — now ONE screen, because it is one daemon — can name the folder and the command while the daemon is down. Eight per-project rows telling the operator to start eight daemons on one port are gone.
- Alongside (meshkore-server, not this repo): `make install` writes `~/Library/LaunchAgents/com.meshkore.daemon.plist` (RunAtLoad + KeepAlive, log in `/tmp` because `~/Documents` is TCC-protected from launchd agents, PATH pinned from the installing shell); `make start/stop/status/logs` are launchd-aware; `make uninstall` removes it.

## py-1.38.1 — 2026-09-27 — Audit: the routers are dispatch, the policies live with their state

Goal: audit the architect and daemon and improve code, structure and modularisation. Daemon side of that pass. No behaviour change on the wire; every extracted function is covered by the existing live route tests plus new unit tests.

- **Eight route branches carried their whole policy inline** — `/auth/local-token` (the origin rule + cluster opt-out), `/debug/tail` and `/debug/log` (the debug query grammar and the cockpit-event shape), `/chat/conv/<id>/queue…` in both GET and POST (the queue URL grammar, ~70 lines, the only code that knew it), `/quota/<key>/pause|unpause`, and the two raw-bytes responders (`/chat/uploads/`, `/snapshots/…/files/`) each with its own copy of the header dance. None of it was reachable without spawning a daemon. They are now `QueryMixin.auth_local_token`, `debuglog.debug_tail_http` / `debug_ingest_http`, `chatqueue.queue_route_get` / `queue_route_post`, `quota.quota_pause_http`, `uploads.content_type_for` and one `_send_bytes` helper on the handler. `route_get` and `route_post` know a path prefix and nothing else: −190 lines between them.
- `tests/test_route_extractions.py` — 6 cases, dependency-free, pinning the local-token origin policy (the CORS allowlist is deliberately wider; a `pages.dev` preview is not this machine's cockpit), the opt-out flag semantics, the queue grammar including fall-through for unknown verbs, and MIME inference.
- Dead code removed: `team._coerce_int` (a GA-1 leftover), `GlobalLedger.ideas_dir` / `config_file` / `runtime_dir` (accessors nothing read).
- Also in this pass, outside the daemon: the cockpit's `deploy:prod` / `deploy:preview` now run `npm run check` (typecheck + lint + tests) before building — an `eqeqeq` error shipped in build 10019 because nothing gated it; and the API edge worker derives `STANDARD_VERSION` from the `version` file instead of a hand-mirrored string, which was the W1 surface that got missed on v36 (the CDN served "35" for a day).

## py-1.38.0 — 2026-09-27 — One agent per project (Standard v37); the reaper stops crying wolf on a turn that answered

Motivation: turns stopped with "subprocess-exited"; the idle window should be longer and depend on what the agent is doing.

### GA-6 — the roster starts at one

Initiative `generic-agents`, one day after v36 shipped the six-member base team. Goal: one general agent, A01 (Architect Agent); each project may have zero, one or many agents open in the vertical agent bar.

- **A project is seeded with ONE member: `a01` / "Architect Agent".** Six profiles nobody asked for is the same problem as ten, one order of magnitude quieter — the operator still opens a fresh project and finds a payroll of strangers to choose between. This costs no capability: the agent reads the roster as a catalog and either `⟦become⟧`s a profile or delegates one into its own session, and the cockpit's vertical bar lists SESSIONS, so "0, 1 or many agents open" was always a runtime fact and never a roster fact. `orchestrator`, `developer`, `deployer`, `tester` and `consultant` are no longer seeded.
- **`migrate_to_single_agent()` collapses every existing project**, on the same per-project resolve hook that migrated the cards to the minimal schema — no script to run. The Architect card becomes `a01` (same file, new id, `context:` preserved because those branches are data the operator tuned), and every other card whose id THIS DAEMON seeded moves to `.meshkore/team/.archive/`. Archived, not deleted: the folder is one `mv` from bringing a member back. An id the operator invented is not on the list and is never touched.
- The card's BODY is rewritten only when it is still prose we shipped, matched by md5 against `_SHIPPED_ARCHITECT_BODIES` (three historic Architect bodies). The frontmatter is the daemon's and the body is the operator's; a migration that cannot tell the two apart is one nobody should run unattended.
- **The conv sidecars follow the rename in the same breath** (`_team_collapse_to_single_agent`). A conv whose `member` no longer resolves does not fail — `bound_member()` swallows everything by design so a briefing never dies over a roster edit — it silently loses its model dial, its effort and its context slice. Convs bound to an ARCHIVED member keep their binding: that card is still on disk and repointing the thread at `a01` would rewrite history the cockpit shows as that member's own.
- **The Architect's injected no-code boundary is now conditional on an Orchestrator existing on the roster.** ORC3 injected "you do not write product code, hand it to the Orchestrator" unconditionally, which was safe only while every project was seeded with one. A project whose roster is one agent has nobody to hand it to, so that section would leave it unable to do anything at all — and it would read it directly under a card saying the plan and the build are both its job. A boundary that contradicts the card is worse than no boundary. Bring an Orchestrator back and it re-arms.
- `ARCHITECT_IDS` gains a third spelling (`a01`, `architect`, `architect-master`), newest first. The remote-control gate reads this, so all three resolve or the operator is locked out of their own master chat.

### LT-5 / LT-6 — the turn-lifetime fixes shipped in the same release

- **LT-5 — it was not a timeout, it was a false alarm.** Both occurrences on demo-clone were turns that HAD answered: `22:12:25.279 chat.assistant.final` with a full reply, `22:12:27.485 chat.error "the turn ended without a reply"` — 2.2 seconds apart; and a 3,647-character answer followed 0.3 s later by the same notice. Raising any period would have prevented neither. The cause: `_emit_final` puts the answer on the wire, and the reader loop then spends seconds on usage accounting, anchor handling, task resolution and auto-archive before setting `done` — throughout which the subprocess has already exited. ORC0 (py-1.36.1) silenced the same class of false alarm for `done-set-but-slot-held` and `runner-missing`, but its guard was "is `done` set", so it could not see this window. The runner now raises `final_emitted` the instant the final is broadcast, `reap_dead` reports `subprocess-exited-after-final` for that case, and the notice fires only when the process really did die with nothing said. The slot is still popped and `conv.activity` still goes false either way — the only thing suppressed is the bubble.
- **LT-6 — the idle budget now depends on what the turn is in the middle of.** LT-1 replaced the wall-clock kill with a flat 20 minutes of total silence (no stream events AND no CPU in the process group). "Silent" means different things in different phases, so there are two budgets: **45 minutes inside a tool call** — a `Bash` waiting on a slow upload, a remote build, a database restore emits nothing and may burn no local CPU while doing exactly what it was asked — and **10 minutes with no tool open**, where the turn is waiting on a model round-trip that takes minutes at the outside, so longer total silence is a hung call rather than thinking, and reaping it early hands the operator a resend instead of a spinner that will never resolve. CPU anywhere in the process group still means "working" under either budget, so a training job is untouchable regardless of phase. The cancellation notice now names the phase and the tool (`inside a \`WebFetch\` call`).

## py-1.37.0 — 2026-09-26 — Generic agents: one role, six fields, two verbs (Standard v36)

Initiative `generic-agents`. Rationale: a roster of many fixed roles (architect, roadmap orchestrator, deployer, API developer…) fills the agent list and confuses users; the fewer things needed to define an agent, the better.

- **GA-1 — the member schema drops from EIGHTEEN frontmatter keys to six**, four of which the operator types: `id`, `title`, `client`, `model`, `context`, `exposure`. `emoji` and `color` are now DERIVED from the id (`derived_look`) rather than stored — picking a hex code was never part of describing an agent, and it put a colour well in every create form. Retired and dropped on write: `name` (→ `title`), `kind`, `required`, `agent_type`, `pinned_order`, `owns`, `never`, `delegates_to`, `refs`, `credentials_hint`. The serialiser preserved unknown operator keys, so it had to learn to exclude `LEGACY_FIELDS` explicitly — without that the migration was a no-op on a round-trip. `migrate_to_minimal_schema()` rewrites cards in place with the BODY byte-identical, and the per-project boot hook runs it: no script, and no project that silently stays on the old shape. Nothing is undeletable any more (`required` is gone): a team of two agents is a working team.
- **GA-2 — eight agent_types collapse into ONE generic role.** `agent_type` was a second specialisation axis running in parallel to the team roster and invisible in every UI — no cockpit surface could set it, so every conv was born `custom` and the seven service prompts (`deploy`, `db`, `testing`, `audit`, `docs`, `review`, `roadmap-architect`, 1063 lines) were reachable only by hand-crafting a dispatch body. What specialises an agent is now the two things the operator can see: the prompt on its card and its context slice. The Orchestrator's SOP moved onto its member card; the system-section gates key on the bound MEMBER instead of the tag.
- GA-2 — **the tag vocabulary is no longer derived from the prompt registry.** It was `t in AGENT_PROMPTS`, which was correct with eight entries and became a silent failure with one: `roadmap-architect` turned "unknown", so the Orchestrator stopped receiving its `[architect-wake]` continuation and nothing failed loudly. `KNOWN_AGENT_TYPES` is declared in `agent_types.py` now — the tag vocabulary and the prompt registry are different things.
- GA-1 — **the two system member ids were hardcoded in nine places**, one of them the remote-control auth gate (`mid != "architect-master"` → 403). Centralised as `ARCHITECT_IDS` / `ORCHESTRATOR_IDS` / `resolve_system_member()` / `is_architect_id()`, so both the new short ids and the pre-v36 long ones resolve everywhere. The auth gate stays an explicit allow-list rather than resolving through mutable roster state.
- **GA-3 — `⟦become⟧ <member id>`: the verb that was missing.** An agent can now adopt a teammate's profile for its NEXT turn in the same conversation — no new session, no new row in the operator's rail, nothing to wait for. Before this the only way to act on the catalog was to spawn another session, which is why the old section spent 200 lines arguing about when not to. Same bracket-tolerant family as `⟦anchor⟧`; applied after the turn finalises (rebinding earlier would change the profile out from under the turn that asked); announced in the thread; and it deliberately does NOT change the CLI client, because switching clients discards the session.
- **GA-3 — the team catalog is DERIVED from the live roster**: title, the first sentence of the member's own prompt, and its context slice. `owns`/`delegates_to`/`never` are retired — a card opening "You own releases and deploys" already carries its catalog line, so authoring it twice guaranteed drift, and `delegates_to` was a hand-maintained graph that went stale on every delete. `forget_member()` and the delete-time rewiring are gone with it; `rewired_members` stays in the response as a permanently empty list for older cockpits.
- **GA-4 — `context:` maps a member to the knowledge tree.** `context: [deploy, workflows]` pins those `context/_index.yaml` branches AND their subtrees into that member's briefing, in addition to the project default (an agent that must deploy but does not know what it is deploying is worse off, not more focused). Unknown ids are ignored at spawn rather than rejected at save. The AI draft normaliser now suggests real branch ids from the project's own tree and filters what the model returns, instead of scraping file paths out of prose.
- GA-1 — the default team drops from ten members to **six**: `architect`, `orchestrator`, `developer`, `deployer`, `consultant`, `tester`. `api-developer`, `ui-developer`, `ui-reviewer`, `commit-pr-reviewer` and `seo` are no longer seeded — anything that specific belongs to the operator.

824 passed.

## py-1.36.3 — 2026-09-23

Initiative `long-turns`. A developer agent supervising an 11-hour training job was cancelled at 30:00, twice in a row (demo-clone, A035). The daemon was not detecting a hang — it was enforcing a stopwatch.

- **LT-1 — the reaper cancels a turn that is SILENT, not one that is long.** `ChatSessionReaper`'s Phase 2 compared wall-clock runtime against a flat 30-minute ceiling with no liveness check of any kind (its comment promised a pid check that lives in Phase 1 and never ran here), so a turn streaming a tool call every five seconds and a turn deadlocked since minute two died identically. Twelve victims in three days, every one of them between 1802 s and 1827 s — all threshold, no hangs. The sharpest: conv `general-09222211` emitted a `tool.result` at 00:00:35.077Z and was killed at 00:00:36.904Z for being "alive but going nowhere". Liveness is now two independent signals, either sufficient: stream events (`_last_progress_at`, stamped in the reader loop) and CPU burned anywhere in the child's process group — the only evidence available while a turn sits inside ONE long tool call, because a `Bash` running a training script emits `tool.use` and then nothing until it returns. Only silence on BOTH for 20 minutes is a hang. `ABSOLUTE_MAX_SECS` (24 h) remains as a backstop, not a work budget, and says so: if the work genuinely needs longer, it belongs in a job with a turn supervising it.
- LT-1 — **one death, one message.** Cancelling is SIGTERM to the process group, so the child exited 143 and the runner's own finalize path announced it a second time, 0.35 s after the reaper's notice: two alarming, unrelated-looking errors for one event. The reaper marks the runner it killed and the duplicate stands down.
- **LT-2 — `conv.progress`: the daemon reports what every live turn is doing**, once per turn per tick — `phase` (tool / streaming / waiting), the tool it is blocked in and for how long, elapsed, idle. Broadcast-only (a 4-hour turn would otherwise write ~480 timeline events saying nothing); `turn_snapshot` carries the same numbers so a cockpit opening onto a running turn describes it immediately instead of waiting for the next tick.
- LT-4 — debug stream retention 30 min → 12 h. A turn died at 02:00 and was investigated at 09:47; every debug event behind the incident had already been trimmed, and the diagnosis depended on the raw daemon stdout surviving. The byte cap still dominates on a busy day, so this costs nothing there and buys a night of history on a quiet one.

## py-1.36.2 — 2026-09-22

Initiative `orchestrator-that-plans`. The Orchestrator executed a public release while the product it releases scored 0.22 and its own release gate said NO-GO (demo-clone, 2026-09-21). It had not disobeyed an order — it never had one it could read.

- **ORC2 — the execution queue is server state (`GET/POST /roadmap/queue`).** It lived in one browser's `localStorage`, so the Orchestrator — which has no localStorage — could not read the list it was being asked to run: pressing "Run queue" pasted the order into its bootstrap, while the operator typing "run the queue" carried nothing and the agent invented an order. Both entry points now name the same per-project file, and so does a second tab. Public GET (same class as `/state`), gated POST, `roadmap.queue_updated` on the bus.
- **ORC1 — the Orchestrator's briefing carries the queue with per-task READINESS.** Its whole model of the roadmap was three count lines ("10 initiatives, 49 tasks") plus its own past narration, so it walked forward through a remembered list and never went back: `T-halt-contam` unblocked four tasks of #data-training at 12:43 and nobody returned to them for 2h30. The new `## Execution queue` section states, per task, READY / WAITING (naming the upstream) / BLOCKED, recomputed every turn — and the SOP and the `[architect-wake]` now say the same thing: **dispatch the first READY task reading the queue from the top**; an earlier position becoming ready is the normal case, not an exception. An empty queue makes it say so and stop instead of inventing a scope.
- **ORC3 — the Orchestrator can see the team and dispatches into it.** It dispatched by `agent_type` alone, and only a `singleton` member auto-binds, so all 18 `work-*` convs of that day ran daemon defaults: the operator's curated six-member roster changed nothing. Its briefing now carries `## Your team` (each member's `owns` line, CLI and model) and its dispatch body carries `member`.
- ORC3 — both SYSTEM agents get a boundary the daemon injects, so it holds on clusters seeded before the rule and whatever the member card's operator prose says: the **Architect** owns context + roadmap + priorities and never writes product code; the **Orchestrator** executes the queue, dispatches, verifies, and never writes code nor authors roadmap items.

## py-1.36.1 — 2026-09-21

- ATM20 — system agents renamed to Architect and Orchestrator (`team.py` + `agent_prompts/_roadmap_architect.py`, renames only; briefing goldens refreshed). ORC0 — the reaper stops crying wolf on a turn that already answered.

## py-1.36.0 — 2026-09-21

- **TMR1 — creating a team member from the cockpit was impossible.** `POST /team` derived the member id from a `id` field the New-member dialog never sends, so EVERY create the form ever made answered `400 {"error": "id must match ^[a-z][a-z0-9-]{1,31}$"}`. The daemon now mints the id from the member's NAME (`"SEO writer"` → `seo-writer`, accents folded) and uniquifies it (`developer-2`), so a second member with the same name is a legitimate thing to ask for instead of a 409. `_normalise_payload` also stopped dropping `owns`/`never`/`delegates_to` — a member created through the API used to be born outside the delegation contract, invisible in every other member's catalog.
- TMR1 — `POST /team/<id>/duplicate`: the whole card under a new id (engine, refs, delegation contract, init prompt, colour, emoji), named `<name> (duplicate)`. Three fields are deliberately NOT copied: `kind: singleton` (the twin would fight for the one live instance), `required` (the copy must be deletable) and `exposure: external` (no silently minted token).
- **TMR2 — deleting a member closes the circle.** The roster is what every agent reads to decide who to delegate to, so a delete now (a) strips the id from every other member's `delegates_to` on disk and re-broadcasts them, and (b) unbinds the live convs that were instances of it — they keep their engine dials and keep working instead of 400-ing `unknown team member` on every subsequent turn. The `## Your team` briefing section is filtered through the live roster too: a `delegates_to` entry pointing at a deleted member is not quoted back, and the privileged-role rule only names a deploy member that EXISTS — on a team without one it says so ("deploys are YOURS, follow the W-runbook").
- **TMR3 — an edited member reaches the sessions already open under it.** The init prompt is injected on turn 1 only, so rewriting a member's standing instructions never reached a running instance. Each conv now records the profile revision it was briefed with (`member_rev` in the conv sidecar); when the file moves, the next turn re-injects the profile under an `UPDATED (replaces your standing instructions)` heading. Engine dials keep their ATM14g push, and `PATCH /team/<id>` now answers with `applied: {convs, busy, engine_changed, profile_changed}` — which live instances took the change and which are mid-turn (a turn in flight keeps the argv it launched with and switches when it ends).

## py-1.35.29 — 2026-09-21

- REL1 — an EMPTY reply now explains itself in the thread. The reaper case (py-1.35.27) turned out not to be the one operators hit: when the CLI is killed, crashes or runs out of quota, the runner finalises the turn NORMALLY with empty text, so the chat showed a blank bubble and nothing else. The turn still emits its `chat.assistant.final` (the delegation rail and external asks wait on it) and now also a `chat.error` carrying the exit code and the last stderr lines. Verified by killing a live `claude -p` mid-turn.

## py-1.35.28 — 2026-09-21

- **REL2 — auto-update was dead across the fleet and nothing said so.** The bundle is one flat namespace: `jobs.py` (shipped in py-1.35.26) defines a YAML helper `def _q(v)` that landed after `crypto_ed25519.py`'s `_q = 2**255 - 19` and rebound the Ed25519 field prime to a function. `ed25519_verify` raised TypeError, caught it, returned False — so every key-pinned daemon from py-1.35.26 on refused every release with "signature does not verify against the pinned release key", while each source file looked perfect. Helper renamed to `_yaml_quote`. **A daemon already on py-1.35.26/.27 cannot self-update to this fix — it must be replaced manually (copy `daemon.py` + `daemon.py.sig` into `.meshkore/scripts/` and restart).**
- REL2 — `bundle.py` now REFUSES to build when two inlined modules define the same top-level name. It found five more live collisions, each one module silently imposing its value on another: `_ID_RE` (`providersvc` `{0,31}` vs `team` `{1,31}` — different id rules), `_PREAMBLE_BEGIN`/`_OPERATOR_BEGIN` (`render` holds match PREFIXES, `scaffold` the full marker LINES it writes), and a byte-identical `_iso_now` duplicated in `hub` and `timeutil`. All renamed to their intent; the END markers now have exactly one definition.

## py-1.35.27 — 2026-09-21

- REL1 (reliability): a turn that dies now SAYS SO in the chat. The session reaper emits `chat.error` {conv, reason, text} — persisted to the timeline, returned by `GET /chat/conv/<id>/messages`, broadcast on the WS — for both reap paths (subprocess exited without a final, 30-minute hard timeout). Before this a dead turn was a daemon log line and a `conv.activity` live=false; the operator just saw an agent that never answered.
- REL1 (prompt diet): the per-turn briefing dropped from ~313-331k chars to ~87-105k on this cluster (~57k tokens saved per turn, every agent). `_section_integrity` is capped at 6 items / 2.4k chars with a per-kind tally, and `integritycheck` no longer embeds the full initiative-id list in EVERY broken-reference hint (61 violations × ~3.7k chars = 228k chars of duplicated text in every prompt).
- REL1 (jobs are discoverable by agents): new `## Long-running processes → jobs` briefing section — the jobs control plane (JL-1) shipped with no mention anywhere in the prompt, so agents had no way to know a long-running process could outlive their turn. Names the endpoints and lists what is running right now.
- REL1 (observability): one `chat-turn.done` debug event per finished turn with client/provider/model, duration, output chars and an `empty` flag, so turn health is measurable instead of anecdotal.

## py-1.35.26 — 2026-09-20

- JL-6: jobs registry + bookmarks section (JL-1/JL-4) — persistent jobs with start/stop/restart/delete exposed over the daemon API, plus the bookmarks section backing the cockpit's Links/Bookmarks tabs.

## py-1.35.25 — 2026-09-19

- ATM18: drop stale cross-client model ids in non-Claude drivers — a pre-ATM17 member file can carry an Anthropic id (sonnet/opus/auto/claude-opus-4-6) or another client's id (glm-4.6, muse-spark-1.3) under codex/gemini/muse; forwarding it as `-m`/`--model` would fail, so the driver now coerces it to the CLI default. Cockpit heals the editor seed + header the same way (isStaleModelForClient).

## py-1.35.24 — 2026-09-19

- DM-CLI-18: singleton auto-bind for agent_type-only dispatches + runner error origin tag — Run All dispatches carry agent_type with no member, so the member's client/model/provider never applied and turns silently ran defaults; teamsvc binds exactly one idle singleton claimant, ambiguous/conflicting dispatches stay memberless. Runner config errors now tag conv/client/provider/model on the wall.

## py-1.35.23 — 2026-09-19

- DM-CLI-13: Meta mapping fix — base https://api.meta.ai without /v1, 5 env vars, /v1 path normalization. Windows accepts Meta only as a model fetch.

## py-1.35.22 — 2026-09-19

- DM-CLI-15: Windows-aware muse binary/auth probe — shutil.which over muse/muse.cmd/muse.exe plus per-user fallbacks (APPDATA npm, LocalAppData Programs, scoop shim) so a service-run daemon finds a Windows install; auth record also resolves under %APPDATA%/muse/auth.json.

## py-1.35.21 — 2026-09-19

- DM-CLI-14: one shared Meta/Muse switch + advertised alias — POST /config/providers mirrors enabled across the meta<->muse alias so the two Config rows can never disagree; both rows carry sharesKeyWith so the cockpit explains the shared credential.

## py-1.35.20 — 2026-09-18

- DM-CLI-13: Meta/Muse as a claude-code provider without the muse CLI — dispatch via API, no login or CLI install required.

## py-1.35.6 — 2026-09-12

- Add Meta Muse Code CLI dispatch, native OAuth/Keychain or managed API-key authentication, Spark model catalog and all reasoning efforts.
- Normalize verified Muse JSONL text, tool and terminal events. Deliver long briefings through a temporary regular stdin file, without argv limits or persistent prompt files.
- Reject unavailable/disabled Muse dispatches; expose configuration state to Architect. Preserve driver-specific effort values through conversation metadata.
- Verified against Muse Code 1.1.1 with real account login, model discovery, response and shell-tool probes.

# daemon — version changelog

- 1.35.19 — **A TEAM MEMBER IS ONE SESSION, NOT ONE PER ERRAND (HD-12).**
  `/chat/delegate` minted a fresh `dg-<member>-<hex>` conv per call, so five
  agents that each needed a deploy got five deployers deploying the same
  working tree at the same time, and an agents rail nobody could read. A
  brief now goes to the member's ONE session — created as `mb-<member>` on
  first use, reused for ever after, busy or not — and the existing chat
  queue merges it into that session's next turn, so the member sees the
  whole batch it is holding and decides that three frontend briefs are one
  deploy. Because a session now answers to many agents at once, the single
  `parent_conv` slot stops being the truth: each open brief is a row in an
  **open-request ledger** on the conv (`open_requests`, also surfaced in
  `/chat/snapshot`), carrying who asked, the anchor and the chain it came
  down. One `⟦report⟧` wakes every requester it covers — `"for":["rq-…"]`
  names a subset, omitting it answers the whole batch — and the cycle,
  depth and fan-out guards now read the request's own lineage, with
  fan-out counting SESSIONS rather than briefs (two deploys handed to the
  same deployer are one collaboration, not two). Legacy convs with a
  `parent_conv` and no ledger keep the old single-parent wake.
  `tests/test_member_sessions.py` (15).

  Same release, second fix — **"CUOTA EXCEDIDA" ON AN AGENT THAT MERELY
  SAID "RATE LIMIT".**
  `_RATE_LIMIT_PATTERNS` matched bare `rate limit`, bare `429` and
  `Anthropic API … limit` — ordinary vocabulary for an agent whose task is
  a rate-limited API. A child that only explained mempool.space's free tier
  was classified `rate-limited`, and that verdict is not cosmetic: it pauses
  the whole agent_type for 30 minutes and 503s every later dispatch. The
  patterns now require an error ENVELOPE — a code, a status or an exhausted
  resource. The cockpit half of the same bug (which hid two complete answers
  from the operator on 2026-09-16) shipped in `architect@a6d6a6b`.
  `tests/test_rate_limit_classifier.py` (5).

- 1.35.18 — **A CODEX TURN COULD FINISH `exit=0` AND ARRIVE EMPTY.**
  Single-delta clients (codex emits its whole reply as ONE TextDelta) whose
  reply carries no newline never tripped the LAL2 anchor head resolver, so the
  entire text sat in `_head_buffer` and the turn finalised with nothing to
  show — a silent, total loss of the answer that looked like a hung agent.
  The reader now resolves the head buffer unconditionally once the stream is
  over (`force=True` at finalize); genuinely textless turns still finalise
  empty. Regression test `tests/test_reader_head_flush.py` (red before, green
  after). Also refreshes the stale codex catalog comment with live 2026-09-16
  evidence (codex-cli 0.154.0, ChatGPT-plan auth).

- 1.35.17 — **WITHDRAWN, never consumed.** Its bundle was built while an
  unrelated in-flight edit sat uncommitted in `daemon.py`, so the signed
  artifact did not match what this entry described. Nothing had pulled it;
  the release rolled forward to 1.35.18 rather than republish a second
  artifact under one version number. Do not reuse this number.

- 1.35.16 — **FOUR OF SEVEN PROJECTS HAD A `CLAUDE.md` WIRED TO NOTHING.**
  Follow-on from 1.35.15: fixing WHO gets the §17 refresh exposed that most
  projects have no `.meshkore/public/AGENT_INSTRUCTIONS.md` at all. They were
  adopted, not scaffolded, so §17 never engaged: their `CLAUDE.md` is
  whatever a human typed once, connected to no standard, unreachable by any
  refresh. `refresh_from_remote` now self-heals — it creates the source file
  and **adopts the existing `CLAUDE.md` as the OPERATOR_CONTENT block**,
  which is precisely what that block is for, so the render reproduces the
  operator's rules with the canonical preamble above them and loses nothing.
  A previous render header or an already-rendered preamble in the adopted
  file is stripped rather than nested. No CLAUDE.md at all yields a
  placeholder block, never an empty one.

- 1.35.15 — **EVERY PROJECT'S `CLAUDE.md` WAS FROZEN AT ITS SCAFFOLD
  PREAMBLE.** The §17 refresh in the VersionWatcher read
  `self.daemon.instructions_renderer`, a per-request property that resolves
  to the DEFAULT project — so one shared daemon refreshed exactly one
  cluster's per-CLI files and every other project kept whatever preamble it
  was created with, forever. Measured on this machine: the boot project had
  the current text, a sibling still pointed agents at `.meshkore/protocols/`,
  a folder renamed away on 2026-06-21. Same shape as the coordinator-binding
  bug (ATM14g): a per-project property called from a daemon-global loop. The
  watcher now walks every BUILT context (building them all here would do work
  the operator never asked for — a project gets its refresh on the next tick
  after its first request). Also fixes the stale path at the canonical
  source: the published preamble now names `.meshkore/workflows/` and the
  W-numbered runbooks.

- 1.35.14 — **THE TEAM CARD NOW SAYS WHO TO HAND WORK TO, AND A TREE OF
  AGENTS LEAVES ONE TRACE.** Standard v33 (§28), initiative
  `hierarchical-delegation` (HD-9/10/11 + HD-5's `tester`). py-1.35.13 gave
  any agent the ability to delegate; nothing told it WHO existed or what
  they were for — the briefing catalog was built by truncating each member's
  init prompt to 140 chars, which reads as a job title, not as an answer to
  "delegate to me when…". Member cards gain three optional fields — `owns`
  (one line, the catalog entry every other member reads), `delegates_to`,
  `never` (the hand-off boundary) — validated as one line of ≤240 chars
  because they are injected into every other member's system prompt on every
  spawn. `TeamStore.upgrade_delegation_fields` backfills the canonical
  values into rosters that predate the fields **without touching the prose
  body** (it is the operator's, hand-edited and git-tracked) and skips
  members the contract doesn't know rather than guessing;
  `ensure_canonical_members` offers a newly-canonical member ONCE and
  records it, so a deletion sticks. Both run on the first touch of every
  project the shared daemon serves. The canonical team gains a tenth member,
  `tester` (agent_type `testing`), whose first rule is to follow
  `.meshkore/workflows/W10-verify-<project>.md` and report `no-recipe`
  rather than improvise a suite. Documentation duties across a tree are now
  enforced where they can be: `POST /chat/delegate` makes the child INHERIT
  the parent's `(initiative, task)` (an explicit body field still overrides)
  and states them, the commit trailers (`Agent: <member id>`,
  `Parent: <parent>@<conv>`) and the no-diary-entry rule in the brief, so one
  unit of work stays on one roadmap entry instead of minting a near-duplicate
  per delegated step. The `## Your team` briefing section now renders the
  catalog from `owns`, adds the member's own boundary, and splits its closing
  duties by position — a child owes its parent a report, a root owes the
  operator one diary entry covering its children's work.

- 1.35.13 — **ANY AGENT CAN DELEGATE TO THE TEAM CATALOG; CHILDREN WAKE THEIR
  PARENT.** Initiative `hierarchical-delegation` (HD-1/2/3). The wake on a
  child's final was roadmap-architect-only, with a note that generalising it
  "needs cycle-protection design first" — the guards now exist, in the daemon,
  not in prompts. `_dispatch_mutex_check` refuses, for ANY parented dispatch, a
  cycle (409 `delegation-cycle`), a depth beyond `cluster.yaml#delegation.max_depth`
  (409, default 3) and more live children per parent than `architect.wave_cap`
  (429); `depth` lives in the conv sidecar; re-entering an existing child is
  not a new edge; the coordinator conv is always a root. `⟦report⟧
  {outcome, commit, files, tests, next}` is the child's last line — same marker
  family as `⟦anchor⟧`, captured on the delta and the final path, never shown
  in the chat, persisted on the conv and quoted verbatim in the wake; no report
  is an explicit `no-report` failure and a non-zero exit overrides a happy
  report. A `[delegate-wake]` user turn resumes any parent with a verdict per
  outcome; a wake to an archived parent is dropped and logged. The architect
  branch keeps its `[architect-wake]` shape and matrix, fed by the report.
  `POST /chat/delegate {parent_conv, member, brief, …}` creates a bound child
  with the tree fields filled in and rides the normal dispatch path. Custom
  convs get a `## Your team` briefing section: the catalog (singletons out),
  the three delegation triggers, the call, "end your turn after delegating",
  the report contract; a conv at max depth may not delegate. Verified with a
  spawned daemon: a custom parent delegates in one call, the child reports and
  wakes it exactly once; cycle + depth refused over HTTP.

- 1.35.12 — **THE MASTER CHAT OF EVERY PROJECT BUT ONE WAS BOUND TO NO MEMBER.**
  Five rounds of "the team card says muse, the chat header says Auto" (ATM14),
  four of them fixed in the browser, and the defect was never there. The
  operator types in the fixed coordinator conv `_onboarding_v1`; binding it to
  the `architect-master` member ran ONCE, at startup, against the boot project
  only — while one shared daemon serves every project on the machine. In a
  second project that conv carried no `member` at all, so there was no card to
  resolve: the header had nothing to show and every turn started the default
  CLI instead of the one on the card. Fixed in three places: the coordinator
  conv resolves `architect-master` in every project from its first turn
  (`chatsvc`), the binding runs when each project's context is first built
  rather than only at boot and stamps the card's engine into the sidecar that
  `/chat/snapshot` — and therefore the header — reads (`registry`,
  `teamsvc`), and the coordinator never loses the singleton race against a
  duplicate conv. Second half: saving a member's engine (client / LLM / effort
  / provider) now writes it onto every live conv bound to that member — on
  disk, so it survives a restart; broadcast per conv, so every open cockpit tab
  follows within ~1s; and already in the sidecar a CHAINED turn reads, which
  closes the queued-turn gap ATM14 had documented since 2026-09-12. Gated on a
  real engine change, so saving a prompt never releases a conv the operator
  retuned by hand. Regression test spawns a real daemon, registers a SECOND
  project and reproduces the report end to end.

- 1.35.11 — **A WORKING MUSE TURN LOOKED EXACTLY LIKE A HUNG ONE.** Operator
  field report: two headless Muse agents "producing no output for 10 minutes".
  They were not hung — both turns completed on their own, one with a 2,843-char
  answer, and the daemon's state was correct throughout. The defect is
  visibility. Muse does NOT stream token deltas: reproducing a headless run with
  this driver's exact flags, a trivial "reply with OK" turn emits exactly ONE
  `run.output.delta`, carrying the whole answer, at the very end (same shape as
  the Codex driver, which documents it). Real turns measured in this cluster run
  1.2–30.4 minutes, median ~5. So between the first tool call and the final
  answer the cockpit had literally nothing to draw. `MuseDriver` was also
  discarding the one event that IS a pulse: `task.lifecycle.status`, whose
  `event.details.facets[].external_attempt` carries `attempt`/`max_attempts` —
  Muse retries a model call up to 10 times, which is what a multi-minute silence
  is actually made of. Now surfaced on the `opening_stream` phase as `ToolUse`
  (the only primitive the cockpit already renders as a progress line): "muse ·
  thinking" on the first attempt, "muse · retrying model stream (3/10)" on a
  retry — an unexplained silence becomes a diagnosis. `stream_succeeded` is
  deliberately skipped: it would double every line for no added information.
  Replayed against real captured NDJSON: 1 rendered event before, 3 after.
  Tests: 4 new cases in `test_clidrivers_muse.py` (29 in that file); suite
  633 → 634. **This release also finally publishes 1.35.10** (AX23), whose bump
  shipped to `constants.py` on 2026-09-12 and never reached the CDN — the
  dangling-bump incident that W9 exists to prevent. Clusters go 1.35.9 → 1.35.11
  and get both.

- 1.35.10 — **DUP-PATH GUARD ON POST /projects** (AX23, initiative `multi-project-parallel`). Field report 2026-09-12: two rail entries (umbrella + hooli) for overlapping folders. `project_register` now (a) returns the existing entry (200 + `already_registered`) when the folder is already served — idempotent re-add, no second row; (b) refuses with 409 when a different folder claims an already-registered cluster id (covers nested `<repo>/.meshkore` vs `<repo>/engine/.meshkore` sharing one id). Cleanup for the report itself was a runtime `DELETE /projects/umbrella` (registry-only, disk untouched; hooli at `hooli/engine` verified intact). Tests: `test_register_same_folder_twice_is_idempotent` + `test_register_same_cluster_id_elsewhere_is_rejected` in `tests/test_multiproject.py` (13/13 green).

Moved out of daemon.py (Phase E4) so the composition root stays clean.
Newest first. Canonical version = `constants.DAEMON_VERSION`.

- 1.35.5 — **A THIRD ANTHROPIC CATALOG, ALSO WITHOUT THE FLAGSHIP** (FM-1b).
  Found while verifying 1.35.4 against the live daemon: `GET /clients` serves
  TWO Anthropic lists — the provider registry (fixed in 1.35.4) and
  `ClaudeCodeDriver.models_catalog`, which a picker reads when no provider is
  selected. The driver's offered `auto/opus/sonnet/haiku` and nothing else,
  under a comment claiming it mirrored `models.ts`. Since Fable has no ALIAS,
  `opus` cannot reach it: the flagship stayed unreachable from that surface
  even after 1.35.4 landed. The driver now carries the same eight ids as the
  registry, and NEW `test_clidrivers_claudecode.py` asserts the two agree —
  the drift check, because the driver cannot import the registry (bundle.py
  inlines `clidrivers` BEFORE `providers.py`) and a comment promising a mirror
  is what failed here twice. Suite 600 -> 601.

- 1.35.4 — **THE MODEL CATALOG NEVER OFFERED THE FLAGSHIP** (FM-1, FM-4).
  `providers.py`'s Anthropic catalog stopped at `claude-opus-4-8` /
  `claude-sonnet-5`: it listed no Fable at all, not even the 5. Since there is
  no `fable` ALIAS — the family is reachable ONLY as a pinned id — every member
  and every agent created through the daemon was capped below the strongest
  model available on the account, and the comment claiming this list "mirrors
  the cockpit's PROVIDER_CATALOG" was false (the cockpit had Fable 5). NEW:
  `claude-fable-5-1` (flagship) and `claude-fable-5`. Verified on the operator's
  machine with real `claude -p --model <id>` turns rather than from docs:
  `claude-fable-5-1` answers on claude-code 2.1.267 and 400s on 2.1.212
  ("version 2.1.251 or newer is required" — so an old CLI, not a wrong id, is
  what a failure here usually means), and `claude-fable-5.1` with a dot does not
  exist. `contextpolicy.py` gains explicit 1M entries for `claude-fable-5-1`
  and its `[1m]` variant: the prefix fallback happens to land on 1M today, but
  a Fable variant with a smaller window would silently inherit the wrong number
  and misread the context gauge by 5x — the same bug the bare `claude-fable-5`
  entry was added to fix. `clidrivers/codex.py#models_catalog` gains
  `gpt-6-astra` and `gpt-5`, both probed against the operator's own key
  (`gpt-6-astra` echoed its id back); `gpt-5-codex`, the obvious pick for a
  Codex driver, is deliberately absent because that probe returned DEPRECATED,
  and `gpt-5-pro` because it lives only on `v1/responses`. The empty
  "Default (CLI config)" id stays first, so a fresh member still inherits
  whatever `codex login` configured, and the client still reports itself
  unavailable wherever the binary is missing. `STRONGEST_MODEL_ALIAS` stays
  `opus` on purpose: it is the default for every new member, and a Fable
  default has already cost a real session (`429 You've reached your Fable 5
  limit`, 2026-09-06). Tests: `test_contextpolicy.py` covers the two new
  windows; 600 pass.

- 1.35.3 — **THREE QUARTERS OF THE "ACTIVE" ROADMAP WAS SKETCHES** (RSV1).
  Two bugs, the first hiding the second. (a) `normalize_status` recognised
  five values and silently returned `backlog` for everything else; this repo's
  roadmap files use 17. (b) TASK status was normalised before publication but
  INITIATIVE status was not — it went out as the raw frontmatter literal, and
  the cockpit's `InitiativeCard` tests `done`/`backlog`/`next` and treats
  anything else as ACTIVE. Measured against the live daemon: **48 initiatives
  rendered ACTIVE, of which 36 were `draft`/`planned`/`ready`** plus one
  `archived`; only 12 were genuinely active. `cluster-admin-lifecycle`
  (`shipped`) and `openclaw-marketplace` (`archived`) — both delivered — also
  showed as live work. NEW `cluster.STATUS_ALIASES` + `CANONICAL_STATUSES`:
  `shipped`/`archived`/`completed`/`complete` → `done`;
  `draft`/`planned`/`ready`/`pending`/`todo`/`new` → `backlog`;
  `cancelled`/`canceled`/`dropped`/`wontfix`/`superseded`/`obsolete` →
  `cancelled` (now a SIXTH canonical value, published for the first time);
  `doing`/`wip`/`in_progress` → `active` (`doing` is used in this repo's own
  task files and was reading as untouched). Add an alias here rather than
  teaching a consumer a new spelling. Initiatives now publish the normalised
  `status` like tasks do, plus `status_raw` carrying the literal so nothing is
  destroyed and a future draft column has something to read. An unrecognised
  value still resolves to `backlog` — failing toward "there is work here",
  never toward "this is finished" — but `StateIntegrityChecker` now raises
  `unknown_status` for it instead of swallowing it, which is precisely how
  `shipped` went unnoticed. The archive reconciler skips `cancelled`
  initiatives alongside `backlog` ones: an abandoned initiative must not be
  flipped to `done`, which would record work as delivered that never happened.
  `stats` gains a `cancelled` bucket. Cockpit half shipped FIRST
  (architect@HEAD, mandatory order): `lib/task-status.ts` — cancelled tasks
  leave BOTH sides of the progress fraction, so an initiative with six
  delivered and one cancelled reads 6/6 rather than 6/7 forever; `TaskRow`
  gains a `cancelled` visual state (struck-through, the quietest on the row —
  neither an achievement nor work owed). Two call sites in the cockpit already
  tested for `'cancelled'` and had been dead code since they were written,
  waiting for a daemon that would send it. Tests: NEW
  `test_status_vocabulary.py` (28) — every alias that was actually wrong in
  this repo, the table's own invariants (no alias shadows a canonical value,
  every alias lands on one), fail-toward-pending, and the publication shape
  asserted through `build_state` rather than the mapper alone.
- 1.35.2 — py-1.35.1's fix DID NOTHING in production, and the tests said it
  worked (DAH7b). `is_resolved_status` was handed `task["status"]` — the value
  `build_state` has ALREADY normalised — so `cancelled` reached it as
  `backlog` and the predicate could not see the distinction it exists to make.
  The unit tests passed because they called `_reconcile_initiative_archive`
  with raw frontmatter dicts, which is not how the build calls it: a test
  whose fixtures are shaped more conveniently than production is a test that
  cannot fail for the production reason. Caught by watching the live daemon
  after publishing: the initiative kept reverting to `active`, and `/state`
  showed the daemon's own view — `DAH3 → 'backlog'`. Task records now carry
  `status_raw` (the frontmatter literal) alongside the normalised `status`,
  and the reconciler judges by that, falling back to `status` for records
  written by an older daemon. Additive field; a consumer that only knows
  `status` is unaffected. The tests were rebuilt to construct records the way
  `build_state` does — `status` normalised, `status_raw` literal — and now go
  red against py-1.35.1. Verified live: `daemon-audit-hardening`
  auto-archived with `completed_at` + `commit_sha`, its last open child being
  cancelled rather than done.
- 1.35.1 — A task closed as `cancelled` pinned its initiative `active`
  FOREVER (DAH7). `_reconcile_initiative_archive` runs on every `/state` build
  and asked `all(normalize_status(k) == "done")` — and `normalize_status`
  recognises exactly six values (`backlog`/`next`/`active`/`blocked`/`done`,
  plus `in_progress` → `active`) and silently collapses everything else to
  `backlog`, i.e. *pending*. So a deliberately-closed child made the
  py-1.12.4 backward path revert its initiative to `active` on every build,
  with no way out. Found by hitting it while closing
  `daemon-audit-hardening`: set to `done`, reverted within seconds, and
  toggling DAH3 between `done` and `cancelled` flipped the initiative on and
  off on demand. The backward path itself is right and stays — it exists
  because the architect declared victory on partial initiatives (field report
  2026-05-31, "Visual identity v2" archived at 5/7); what was wrong is what
  counts as pending. NEW `cluster.is_resolved_status()` — "is there work
  left?", deliberately NOT folded into `normalize_status`, which answers a
  different question ("what should the board render?"). True for `done` and
  for the terminal vocabulary (`cancelled`, `canceled`, `dropped`, `wontfix`,
  `superseded`, `obsolete`). The reconciler now needs every child resolved AND
  at least one actually `done`, so an initiative whose tasks were ALL
  abandoned is not auto-archived as if it had been completed; an unrecognised
  status still reads as open, so a typo can never silently archive live work.
  Tests: NEW `test_initiative_reconcile.py` (21), verified red against the
  previous code. NOT fixed here and filed as DAH8 with the survey: the wire
  vocabulary itself. The repo uses 17 distinct status values and the daemon
  knows 6 — an initiative marked `shipped` currently renders as `backlog`, as
  do 22 `draft` and 11 `planned` ones. Widening what `normalize_status`
  returns changes the contract the cockpit consumes (it has no notion of
  `cancelled` today), so it needs the cockpit half first, in that order.
- 1.35.0 — **THE WEBSOCKET UPGRADE NOW AUTHENTICATES** (DAH4), and the RFC-6455
  frame codec is written once instead of three times (DAH5). `route_get`
  resolved the `/events` (and `/ws`) upgrade BEFORE the HTTP auth gate, on the
  strength of an in-code comment reading "Handled (and authenticated) by
  `_handle_ws` itself". `_handle_ws` authenticated NOTHING: it read
  `Sec-WebSocket-Key`, answered 101, and joined the caller to the Hub. So the
  daemon streamed every `hub.broadcast` — `chat.assistant.delta` /
  `.final`, timeline events, anchors, `verify.result` — to anyone able to open
  a socket, for ALL projects on the machine at once (`ProjectHub` tags the
  event with `project_id` and delegates to the ONE global Hub; per-project
  filtering is the cockpit's, not the wire's). Verified against the live
  py-1.34.1 daemon with no token and `Origin: https://evil.example.com`: 101,
  then the `hello` frame and live events. The loopback bind is not a perimeter
  against this — WebSockets are exempt from the same-origin policy and get no
  CORS preflight, so any page in any tab of the operator's browser could
  subscribe; textbook cross-site WebSocket hijacking. It also never passed
  through `_cors()`, because `_handle_ws` writes its 101 with raw
  `send_header` calls. This is the push half of the same surface DAH2(b)
  closed on the pull side, and the worse half: live, no conv id needed,
  whole-machine. NEW `Handler._ws_authorized()`, called as the first statement
  of `_handle_ws`: an `Origin`, when present, must pass the existing CORS
  allowlist (a browser cannot forge it, so a miss is decisive), and the portal
  token must match under `hmac.compare_digest` — from `Authorization: Bearer`
  for header-capable clients, or `?token=` for browsers, which cannot set any
  header on a `new WebSocket(...)`. **No coordinated cockpit release was
  needed**, unlike DAH2(b): `lib/ws.ts` has always appended `?token=` (its own
  docstring says so) — the emitter existed, the receiver never looked, which
  is precisely why the false comment survived review. Portal token only; the
  CPL-2 remote-control token is scoped to `/projects` + the `architect-master`
  ask/poll pair, and a firehose of every project's chat is not in that scope.
  `daemon.token` is machine-global, so the check never depends on the
  `X-MeshKore-Project` routing a browser cannot participate in. NEW
  `wsframe.py` (DAH5) — `encode`/`encode_text`/`close_frame`/`read_frame`, the
  frame arithmetic that `hub.WSClient.send_text`, `routes._ws_read_frame` and
  `verify._WS` each carried privately. The three classes STAY (they are three
  different halves of the protocol: unmasked server writer with the py-1.31.4
  per-connection `RLock`, masked-aware server reader, full masking client);
  only the codec is shared. That buys a payload ceiling in ONE place: both
  readers used to hand the wire-declared length straight to their
  `recv_exact`, so a peer announcing 2**63 bytes had the process growing a
  buffer until the socket died — `read_frame` refuses above `MAX_PAYLOAD_BYTES`
  before reading a single body byte, and `_ws_pump` drops such a client with
  one log line. NEW feature flag `ws.authed.v1`. DAH3 (move `verify.py` out of
  the bundle) is CLOSED as `cancelled`: measured at 36.911 B of a 1.047.352 B
  bundle — 3,5 %, inert at runtime — a lazily-fetched signed sidecar would add
  a second versioned artefact and new offline/drift failure modes for no real
  gain, and its one true finding (the triplicated WS code) is what DAH5 fixes
  properly. Tests: NEW `test_ws_auth.py` (10 — anonymous, hostile origin with
  and without a valid token, wrong token, empty `?token=`, both aliases, and
  the three channels that must keep working) and `test_wsframe.py` (30 —
  round-trips across the 125/126/65535/65536 length boundaries masked and
  unmasked, multibyte UTF-8, mask symmetry and per-frame randomness, the
  ceiling, control opcodes, fragmentation, truncation). `test_ws_pool.py`'s
  helper now passes the token, which is itself the regression record: it used
  to open a credential-free socket and that was accepted. Also DAH6 — the
  external gateway's per-member concurrent cap could be exceeded: the check ran
  under `_teamext_lock`, released it, dispatched, and inserted the record under
  a SECOND acquisition, so two asks arriving at `active == cap - 1` both passed
  and both inserted. The 2026-08-26 audit filed it as harmless (cap 6, one
  local operator) — wrong frame: this cap is the ONLY rate limit TEG-2 ships
  ("loopback binding is the perimeter; no rate limiting beyond this in v1"),
  and the gateway exists to be driven by third parties, where simultaneous
  asks are the normal shape. Measured at 8 admitted against a cap of 6 with 10
  concurrent asks. The slot is now RESERVED inside the same lock that counts
  it (the `rid` is minted first, the entry inserted with `conv: ""`, and the
  post-dispatch write fills it in rather than creating it), and released
  explicitly when the dispatch fails so a 503 does not cost the member a slot
  until the 24 h TTL reaps it. NEW `test_teamext_cap_race.py` (3), which parks
  every caller on a barrier inside `chat_dispatch` to force the interleaving
  rather than hope for it — verified red against the previous code.
- 1.34.1 — `/self-update` SWAPS THE RUNNING BINARY, not one in whatever project
  the caller named. Found by triggering it during the py-1.34.0 release, which
  is the only way this surfaces. `self_update` resolved its target through
  `self.paths.scripts_dir`, and `self.paths` is the DC-4 PER-REQUEST accessor —
  it follows the `X-MeshKore-Project` header. But there is one daemon per
  machine (Standard v28), so a self-update is a MACHINE-level operation. Sent
  with `X-MeshKore-Project: meshkore-main`, it downloaded the new bundle into
  `meshkore/.meshkore/scripts/` — a member project that per the centralized
  model must carry no daemon code at all — "backed up" that project's stale
  months-old leftover (py-1.30.3) as the rollback point instead of the
  py-1.33.0 that was actually running, re-exec'd from there, and left the real
  install dir in `meshkore-server/` orphaned a version behind. So the install
  location wandered between project folders on every update and the reported
  `old_backup` pointed at the wrong bytes; it "worked" only because any
  directory is a valid place to run a self-contained script from. Now resolved
  from `sys.argv[0]` — the script this process was launched with, which is by
  definition the file to replace — and the 202 reports `install_dir` so a
  wandering swap is visible instead of silent. `tests/test_selfupdate_install_dir.py`
  pins it.

- 1.34.0 — GET IS FAIL-CLOSED (initiative `daemon-audit-hardening`, task DAH2).
  DAH1 measured the problem; this closes it. **(a)** `route_get` had no global
  auth gate: every route opted in with its own `if self._need_auth(): return`,
  23 of them, so a GET added without that line was PUBLIC and nothing failed
  when it happened — the opposite default from `route_post`, which has had one
  global gate all along. There is now a single gate driven by declarative
  `PUBLIC_GET_EXACT` / `PUBLIC_GET_PREFIXES` tables at the top of
  `routes_get.py`: a new GET is private unless someone deliberately publishes
  it, in review, with a reason. Two routes stay in the public table because
  they authenticate INSIDE their handler and would 401 before reaching it —
  `/auth/local-token` (origin-gated, stricter than a token) and
  `/team/requests/<rid>` (member token, or the CPL-2 remote token).
  `test_auth_matrix.test_get_is_fail_closed` pins both halves of the invariant:
  exactly one `_need_auth()` call in the file, and declared-public == observed-
  public for every route the endpoint warranty knows.
  **(b)** Riding on that: `/chat/snapshot`, `/chat/convs` and everything under
  `/chat/conv/` now REQUIRE the portal token. `/chat/conv/<id>/messages`
  returns message BODIES — the operator's full transcripts with the agents —
  and was anonymous; the in-code justification ("conv ids are not secrets")
  was true of the ids and not of the bodies. This needed a coordinated
  two-repo change in a mandatory order, because the cockpit fetched them with
  `requireAuth: false`, a flag that SUPPRESSES the Authorization header even
  when a token is in hand (and skips the 401 self-heal). Cockpit shipped first
  (architect@bdc8dd4 — sending a token to a daemon that does not require one is
  a no-op), daemon second. Reversed, every cockpit still on the old bundle
  would have lost its chat history until the Pages deploy landed. Advertised as
  `chat.reads.authed.v1` so a stale cockpit's 401s are diagnosable rather than
  mysterious. `cluster.yaml` also gained the explicit Standard §20
  `snapshots: {enabled, retention_days}` block — same values the daemon
  defaults to, but worth making visible now that the endpoint exists.
  Tests: 497 → 500 passing.

- 1.33.0 — DEEP-AUDIT PASS (initiative `daemon-audit-hardening`, task DAH1). A
  full audit of the daemon as it stands after gaining three surfaces since the
  last architecture pass (Team External Gateway, master-copilot remote control,
  multi-provider/multi-CLI agents). Correctness: (a) an EXTERNAL ask could be
  answered with ANOTHER turn's text — `_teamext_latest_final` matched on
  `(conv, ts >= started_at)` only, so an ask queued behind a running turn (the
  normal shape for a singleton like `architect-master`, i.e. the remote-control
  path) resolved against that turn's final; it now matches on `stream_id`,
  which every final emitter already stamped, and the watcher latches its own
  stream the moment its turn goes live. A request still waiting for its own
  turn also gets a queue-length grace instead of erroring after 20 s. (b) A
  POST body over `MAX_BODY_BYTES` was left UNREAD on the socket — precisely the
  keep-alive desync the up-front drain exists to prevent — and the handler then
  ran against a silently empty body; it is now drained and answered 413. (c)
  The portal token compares in constant time like the other two bearer classes.
  NEW: Standard §20 file snapshots (`POST/GET/DELETE /snapshots*`) — mandated
  since v19 and instructed in every project's CLAUDE.md, but never implemented,
  so the endpoint 404'd. Dedup: one outbound-fetch helper (`nethttp.py`) behind
  nine hand-rolled `urlopen` call-sites, with a scheme allow-list and a read
  ceiling; one version comparator (two lived in `bootupdate.py` with different
  semantics for malformed input); one TLS-bundle refresh and one backup policy
  shared by the boot and HTTP update paths (the HTTP path kept 1 rollback point
  vs the boot path's 3); one `ProjectSweeper` base behind `ChatSessionReaper` +
  `QuotaProber`; one `_PollingRegistry` base behind `LinksRegistry` +
  `WorkflowsRegistry`; one `_emit_final` behind the runner's three copies; one
  `split_frontmatter` behind four frontmatter readers; one `MAX_BODY_BYTES`;
  one credentials-write handler for PUT and POST. Removed dead code and ~20
  orphaned section headings in `daemon.py` left over by the v2 refactor.
  `ARCHITECTURE.md` re-synced (it documented 15 mixins; there are 24). Not
  changed, deliberately, and written up in
  `.meshkore/docs/architecture/daemon-audit-2026-08.md`: GET auth is still
  per-route opt-in while POST is default-deny; `/chat/conv/<id>/messages`
  serves transcripts anonymously; the CORS allowlist still accepts any
  `*.pages.dev`. SECOND PASS, same session: rather than leave all three to a
  blind decision, the cockpit client was read to find out what actually breaks.
  The CORS one needed no decision at all — the cockpit deploys to the Pages
  project `meshkore-portal`, so narrowing the allowlist from the whole hosting
  domain to `meshkore-portal.pages.dev` + `*.meshkore-portal.pages.dev` keeps
  every legitimate preview and drops every third party;
  `MESHKORE_EXTRA_CORS_ORIGINS` is the escape hatch. The GET fail-open policy is
  now MEASURED instead of argued: `tests/test_auth_matrix.py` probes every route
  in the endpoint warranty's own table without a token against a live daemon and
  diffs it against an explicit record where each public route carries the reason
  it is public — it immediately surfaced 7 anonymous routes a manual read of the
  543-line if-chain had missed. Closing `/chat/conv/<id>/messages` stays open on
  purpose: the cockpit requests it with `requireAuth: false`, which suppresses
  the header even when a token exists, so it is a coordinated two-repo change
  with a mandatory deploy order (cockpit first) — a release call, not a code one.
  Tests: 359 → 497 passing (new: snapshots, teamext stream matching, body limit,
  auth matrix, CORS allowlist).

- 1.32.2 — CONV-META MEMBER SURFACE FIX (field report 2026-07-13). Switching `architect-master` to `provider: zai` / `model: glm-4.6` had NO effect on normal chat turns to its own long-lived system conv (`_onboarding_v1`, created 2026-05-30) — verified end-to-end: the daemon-side provider/client/model resolution is correct and was proven working via a fresh `/team/architect-master/ask` test (conv_meta correctly showed `client: claude-code`, `provider: zai`, `model: glm-4.6` afterward), but the SAME conv dispatched from the cockpit's normal chat UI produced `model: opus` with no `client`/`provider` at all. Root cause: `chatread.py`'s `chat_convs()` (feeding `/chat/snapshot`) never surfaced the per-conv `member` field, so the cockpit's `hydrateFromSnapshot` had no way to learn/heal a pre-existing conv's member binding — every dispatch from the chat UI on such a conv silently omitted `member`, so `_member_dispatch_prep` never ran and the member's client/model/provider dial never applied (only the external ask/poll gateway, which always resolves the member fresh from the file, was actually honoring it). FIX: `chat_convs()` now includes `member` + `provider` in its per-conv entry (additive, no wire-format break). Companion cockpit fix (architect repo): `hydrateFromSnapshot` seeds both on a fresh conv AND heals `member` into any existing local convMeta entry missing it, mirroring the pre-existing `agentId`-healing pattern — this retroactively fixes already-stale entries (like `_onboarding_v1`) without requiring a localStorage wipe. Targeted tests (snapshot/chatread/member/conv_meta): 24 passed; full suite verified before deploy.
- 1.31.2 — MULTI-CLI-CLIENTS FOLLOW-UP #2 (same live-smoke-test session as 1.31.1). PATCHing the codex smoke-test member's `model` to `""` (the correct empty-model sentinel per 1.31.1's own fix) round-tripped to `model: {}` on the very next GET. Root cause: `team.py:serialise_member()` wrote a bare `key:` with nothing after the colon for an empty string, and this project's simplified YAML parser reads "nothing on this line" as a nested block mapping (`{}`), matching real YAML's block-mapping heuristic — no prior field had ever legitimately held an empty string, so this never surfaced until the multi-cli-clients empty-model sentinel existed. Fixed: `serialise_member` explicitly quotes any empty value as `""` regardless of whether the field is in `_QUOTED_FIELDS`. New `test_serialise_roundtrip_preserves_empty_model_as_string`. Suite: 330 passed.
- 1.31.1 — MULTI-CLI-CLIENTS FOLLOW-UP (live smoke test on py-1.31.0, same-day). Dispatching a real `client: codex` member through the FULL daemon path (not just DM-CLI-03's raw-CLI spike) surfaced two real bugs synthesized unit tests hadn't caught. **(a)** `CodexDriver.parse_stream_line` didn't recognize `{"type":"error"}`/`{"type":"turn.failed"}` at all — an invalid `-m <model>` produced a clean `exit=1` with COMPLETELY EMPTY final text and zero diagnostic. Fixed: both event types now surface their message as `Final(text="[codex error] ...")`, the same convention claude-code's own "API Error: ..." final text already uses (and it correctly does NOT trip the transient-retry shield for a 400 invalid-request). **(b)** `team.py`'s `_normalise_payload` unconditionally defaulted an omitted `model` to `opus` regardless of `client` — a `client: codex` member with no explicit model got `-m opus`, which Codex rejects ("not supported when using Codex with a ChatGPT account"). Fixed: the default is now driver-relative — a client whose own `models_catalog()` declares `""` as a legitimate "use account default" (codex, gemini) gets an empty model when omitted; claude-code (no such catalog entry) is unchanged. `validate_member`'s mandatory-model check gets the matching exemption. Also fixed 3 more hardcoded `claude(...)` log labels in `runnerloop.py` missed in 1.31.0 (cosmetic). New: `test_parse_error_and_turn_failed_surface_as_final_text` (real captured NDJSON) + `tests/test_team_client_model.py` (9 cases). Suite: 329 passed.
- 1.31.0 — MULTI-CLI-CLIENTS (initiative `multi-cli-clients`, DM-CLI-01..08). Team members can be dispatched via Claude Code (default, unchanged), Gemini CLI, or Codex CLI — selected per member, with the frontend's model/effort pickers switching to that client's real catalog. New `clidrivers/` package: a `ClientDriver` interface (`find_binary`/`auth_configured`/`models_catalog`/`efforts_catalog`/`build_args`/`write_prompt`/`parse_stream_line`/`is_transient_error`), with `ClaudeCodeDriver` a VERBATIM extraction of the pre-existing `runnerspawn.py`/`runnerloop.py` logic — zero behavior change, confirmed by the full suite's passing count only ever growing (297→320) across every step of the refactor. `parse_stream_line()` normalizes each client's raw stdout into 4 shapes (`TextDelta`/`ToolUse`/`ToolResult`/`Final`) that the reader loop already understood; anchor-marker buffering, tool-timeline persistence, and usage/cost capture all stayed generic in `runnerloop.py`, untouched — so they work for any future driver without duplication. `team.py` gained a `client` field (absent = claude-code, zero migration for existing member files); `effort` validation is now driver-relative (delegates to the resolved driver's own `efforts_catalog()`) instead of one hardcoded global 6-value enum. `convmeta.py`/`teamsvc.py`/`chatspawn.py`/`chatsvc.py`/`chatread.py` thread `client` through dispatch end-to-end, mirroring the existing `model`/`effort` plumbing exactly (same override rules, same conv-sidecar persistence, same WS broadcast shape). New `GET /clients` (no auth, like `/agents` — catalogs carry no secrets) returns every registered driver's `{id, label, installed, authConfigured, models, efforts}`; `installed`/`authConfigured` are LIVE local probes (`shutil.which` + env/credentials-file presence), computed fresh on every call, never cached. Real findings from live-testing on the operator's own machine (not assumed from docs): a throwaway spike confirmed Codex CLI's `codex exec --json` survives the daemon's exact spawn shape (piped stdin, no TTY) cleanly with real, captured NDJSON now used verbatim in `test_clidrivers_codex.py` — but it does NOT stream token-level deltas (one `item.completed` per finished message, whole-text-at-once) and tool calls map cleanly to `command_execution` items (better fidelity than assumed going in). Installing Gemini CLI 0.49.0 fresh to verify (rather than trusting pre-implementation research) caught that the research was WRONG about a reasoning-effort CLI flag — none exists — so `GeminiDriver.efforts_catalog()` honestly reflects a single no-op `default` instead of inventing levels; its `parse_stream_line()` remains an explicitly-flagged best-effort guess (no `GEMINI_API_KEY` on this machine to capture real model output). Architect cockpit (separate repo, deployed alongside): Client picker in `NewMemberDialog`/`MemberDetailPanel` (dynamic model/effort catalog sourced from `/clients`, graceful fallback to the existing claude-code-only catalog when an older daemon 404s), a roster badge shown only for non-default clients, and catalog-aware `ChatScopeStrip` inline pickers. Explicitly NOT done this round: no cross-turn native session/resume for any client (every turn is a fresh spawn — the daemon owns history via the briefing, unchanged from today); no tool-call UI fidelity GUARANTEE for non-Claude clients (real final text is the hard requirement, rich tool timeline entries are best-effort); no live upstream model-list fetching (catalogs are static daemon source, updated via normal version bumps); no per-member credential-setup UI (the cockpit only reports installed/auth state, never configures it). Two open verification gaps carried forward as follow-ups, not silently closed: a live dispatched turn through the FULL daemon path (not just the raw CLI) on Gemini/Codex, and a live browser click-through of the new pickers (blocked in the build environment by a pre-existing dev-server↔daemon connection quirk, unrelated to this change). Suite: 320 passed (22 new driver tests).
- 1.30.4 — TEAM-EXT CAP + STALE-REQUEST SELF-HEAL, PORT-STABILITY DOC FIX (field report 2026-07-08, one incident, two fixes). A shared-daemon restart moved the daemon from port 5573 (where it had been running for the whole session, and where the Reddit project's `consultant` client hardcoded its expectation) to 5570 per the documented playbook, breaking that external integration with a 502. Root-caused, daemon restarted back on 5573 with the operator's confirmation. Two follow-ups from the incident: **(a) `teamext.py` self-heal.** A `_teamext_watch` observer thread has no persisted registry of its own — when the daemon PROCESS dies mid-turn (the restart above, or any crash/`/shutdown`), the thread dies with it and its request sits `queued`/`running` in `.meshkore/.runtime/team-requests.json` forever, silently occupying an `EXT_ASK_CONCURRENT_CAP` slot until the 24h GC eventually erases the entry outright (found live: one such orphan, ~2h old, was enough to trip the cap). New `_teamext_reap_stale()` — age is the tell, since no legitimate watcher survives past its own `_WATCH_MAX_SECS` (1h) hard-timeout branch — flips any `queued`/`running` entry older than that to `error`, called at both read sites (`POST /team/<id>/ask`'s cap check, `GET /team/requests/<rid>`'s poll) so a client polling an orphan gets a terminal status immediately instead of hanging, and the cap slot frees right away instead of after 24h. Also raised `EXT_ASK_CONCURRENT_CAP` 2 → 6 (operator: a single local operator legitimately fires several ask/poll probes back-to-back while debugging; 2 was tight enough that ONE orphan alone locked the member out). New `tests/test_teamext_reap.py` (pure-logic, no daemon boot): stale running→error, fresh running left alone, terminal states never touched, cap raised. **(b) `scaffold.py` doc fix.** The generated `cluster.yaml`'s transport comment claimed "it may shift between restarts — that is normal" — false since py-1.15.0's sticky-port registry (`daemon-port-stability`/D-PORT-01) shipped, but nobody had corrected the template, which is exactly why a real drift wasn't suspected as a bug sooner. Comment now describes the actual sticky behavior; new templated `architect.port` block seeds `_pick_port`'s from-scratch fallback (only consulted when the registry has no entry yet for this cluster_id) so a wiped registry or a first boot on a new machine lands on a durable, intentional port instead of "first free in range". `meshkore-server/.meshkore/public/cluster.yaml` (not in the bundle — local, ungitted) hand-pinned to `architect.port: 5573` to match. Neither fix touches the wire protocol or `_pick_port`'s core algorithm. Suite 297 passed.
- 1.30.3 — SERVER-HOME NEVER A PROJECT (durable, env-independent; recurring field report 2026-07-07). The central daemon's own home (`meshkore-server` — its `.meshkore` IS the machine-global store: ideas, the projects registry, external creds) kept reappearing in `/projects` and the cockpit rail as if it were a project. **Root cause:** the only exclusion signal was the STRUCTURAL test `_is_home_context` (compares the resolved context root's `.meshkore` to the global-ledger root) — which is only correct when `MESHKORE_GLOBAL_ROOT` resolves to the home's `.meshkore`. Launch the daemon any other way and the test returns False, so the home is treated as a real project. That launch-dependence is exactly why it returned after differently-launched restarts. **Fix — an env-independent id backstop layered on the structural test:** `projectsapi._DEFAULT_HOME_IDS = {"meshkore-server"}` (extendable per machine via `MESHKORE_HOME_IDS`), combined in one `is_home(pid, root)` gate used on EVERY /projects path: `_real_project_ids`/`projects_list` exclude it; `rehydrate_projects` never re-registers a home id from a stale `projects.json` and calls the new `_prune_home_from_projects` self-heal (rewrites the file without any home row, no-op on a clean/empty file); `project_register` returns 409 (the home can't be adopted). `readapi` `/health.server_home` now ORs the id denylist too, so the cockpit's `markHome` gets a reliable signal regardless of launch flags. Cockpit companion (`known-projects.ts`, NOT in the bundle): the same id is hardcoded into the client-side home set so the rail filters it even if a `/health` signal is ever missed — unconditional on both ends. Pure exclusion/guard logic — no wire/schema change. `tests/test_multiproject.test_server_home_id_backstop` proves exclusion + 409 when the structural test is deliberately blind.
- 1.30.2 — TEAM-EXT AUTO-ARCHIVE (initiative `team-external-gateway` follow-up, field report 2026-07-06). External asks to a PROFILE member (`consultant`, etc.) were never archived once their turn finished, so `ext-<member>-<session|stamp>` convs piled up forever as non-archived rows in `chat_snapshot` and cluttered the operator's chat-rail agents column with one-shot/session API artifacts that were never real operator-facing sessions (the cockpit's rail filter on `archived` was always correct — the daemon simply never set the flag). FIX (`teamext.py`): `_teamext_watch` gains an `auto_archive` flag — `True` for `kind: profile` members, `False` for singletons (`architect-master`/`roadmap-orchestrator` keep their ONE visible working conversation, unchanged) — computed at the ask call site from the member's `kind` and threaded through the watcher thread's args. A single `_teamext_archive_conv` helper (mirrors `chatsvc.chat_archive_set`'s broadcast) runs in the watcher's `finally` block, so it fires on EVERY terminal path — done, idle-timeout error, watch-deadline error, and even an unexpected exception in the watcher body — with no duplicated call sites. Archiving is purely cosmetic: `chat_dispatch`/`chatspawn` never check the `archived` flag, so a later ask reusing the SAME `session` still lands in and resumes the same conv exactly as before (it just gets re-archived on that turn's completion too); the full history stays inspectable via History → Archived. No Standard bump (daemon-local capability, same as TEG-2/CPL-1).
- 1.30.1 — MASTER COPILOT (initiative `master-copilot`, CPL-1/CPL-2). The operator's `mando a distancia` over the whole Architect: ONE machine-level remote-control token + singleton-aware ask routing + create-from-scratch projects. REMOTE TOKEN (`remotectl.py`, `RemoteTokenStore` + `RemoteControlMixin`): a single **non-expiring** bearer (32 urlsafe bytes) stored at the machine-global ledger root `~/.meshkore/remote-token` (mode 600, outside every repo; the suite's `MESHKORE_GLOBAL_ROOT` redirects it so tests never touch the operator's home), minted on first boot after upgrade (idempotent — re-boots never rotate). Lifecycle is PORTAL-gated (cockpit only, never reachable with the remote token itself): `GET /remote/token` (404 when absent), `POST /remote/token/rotate` (old value dies with the mint), `DELETE /remote/token` (revoke → the daemon 401s every remote call until re-minted). AUTH CLASS (three clean credential classes now: portal / per-member TEG / remote): `Authorization: Bearer <remote-token>` authorizes EXACTLY `GET /projects`, `POST /projects`, and `POST /team/architect-master/ask` + `GET /team/requests/<rid>` on ANY registered project (routed by `X-MeshKore-Project`) — `architect-master` is askable via the remote token WITHOUT flipping its `exposure: external` (the remote token IS the operator; `exposure` + member tokens remain the third-party TEG surface, untouched). Asks to any NON-master member with the remote token → 403 (`remote_token_master_only`); every other route → 401 at the unchanged portal gate. POST /projects is matched before the portal-only gate and accepts EITHER token; the ask/poll handlers classify the bearer via `_remote_token_matches` and pass a `remote` flag that bypasses the exposure + member-token checks for the master only. CPL-1 SINGLETON ROUTING (`teamext.py`): an ask to a `kind: singleton` member now lands in ITS one bound conversation (the non-archived conv whose `conv_meta.member == id`) — live → dispatch a normal turn into it, archived → unarchive + use it (the singleton's history IS the value), none → create + bind (stable slug = the member id) letting the init prompt inject on turn 1. `session` is meaningless for a singleton and ignored; the 202 returns the real conv; a second ask while a turn runs queues into the SAME conv via the existing dispatch queue (never a duplicate conv). Profiles keep today's `ext-<member>-<session|stamp>` behaviour EXACTLY. CREATE-FROM-SCRATCH (`projectsapi.py` `project_register`): `POST /projects` now accepts `{parent, name}` (slugified) OR a not-yet-existing `path`; when the folder is absent it is `mkdir -p`'d under an ALLOWLISTED parent (default = the parent dir of every already-registered real project, so a stray order can't scaffold anywhere on disk; extend with `MESHKORE_PROJECT_ROOTS`, os.pathsep-joined), then the existing `scaffold_cluster` seeds the full v26 tree + the 9-member team (incl. `consultant`), then it registers — returns `{id, path, scaffolded}`. A parent outside the allowlist → 403; adopting an EXISTING dir is unrestricted and unchanged. `bundle.py` MODULES += `remotectl.py`; `daemon.py` inherits `RemoteControlMixin` + calls `_ensure_remote_token()` on boot; route-coverage warranty extended (`/remote/token`, `/remote/token/rotate`). No Standard bump (machine-local capability; the remote token is the credential that will travel when off-Mac access unparks, CPL-3).
- 1.30.0 — TEAM EXTERNAL GATEWAY (initiative `team-external-gateway`, TEG-1/TEG-2/TEG-4). Team members become consumable as a SERVICE by other software on this machine (first consumer: the Reddit content engine asking `consultant` for MeshKore facts). SCHEMA (TEG-1, `team.py`): new frontmatter field `exposure: internal | external` — default `internal` when absent (all pre-existing member files validate unchanged), enum-validated in `validate_member`, MUTABLE via PATCH (unlike kind/required), committed with the member file (config, not a secret). TOKENS (`teamext.py` `TeamTokenStore`): per-member **non-expiring** bearer tokens (32 urlsafe random bytes; no TTL anywhere — lifecycle is operator-driven) stored at `.meshkore/credentials/team-tokens.yaml` `{member_id: token}` (chmod 600; credentials/ is §2.2 deny-listed — secrets never touch `.meshkore/team/`). Minted on the PATCH internal→external transition and at seed/boot for members seeded external (idempotent: an existing token is never silently rotated); `POST /team/<id>/token/rotate` (portal-token gated) mints a fresh one and the old dies with the write; REVOKE = `PATCH {exposure: internal}` deletes the token entry atomically so any in-flight external caller 403s on its next request. `GET /team/<id>` additionally returns `token` for PORTAL-token callers when the member is external (Team UI show/copy); `GET /team` NEVER includes tokens. NINTH DEFAULT MEMBER: `consultant` (kind profile, required false, agent_type custom, model opus, effort default, pinned_order 70, `exposure: external`, 🛎) — the project-agnostic standing info point for external agents (social-network bots, collaborators, integrators): answers about THIS project from its docs (`.meshkore/docs/`, `.meshkore/context/`), README and source; always cites paths/URLs/sections; checks before answering; says "not implemented / I don't know" rather than inventing; produces raw factual material (voice/formatting/publishing belong to the caller); read-only. Seed stays idempotent (never overwrites existing files); its token is pregenerated at scaffold/first-boot. ASK/POLL (TEG-2, `TeamExtMixin`): `POST /team/<id>/ask` `{text, session?, context_docs?}` with `Authorization: Bearer <member-token>` + `X-MeshKore-Project` → `202 {request_id, conv}`; 401 bad/missing token · 403 member internal · 404 unknown member · 429 over the per-member concurrent cap (default 2). Conv slug `ext-<member>-<session>` (continuity — same session = same conv = the member remembers the thread) or `ext-<member>-<stamp>` one-shot; internally a thin façade over the EXISTING `chat_dispatch(member=<id>)` path, so external convs are ordinary instances (init prompt on turn 1, member model/effort, visible in the chat rail, singleton rules for free — no parallel runner). `GET /team/requests/<rid>` (same member bearer; a token can only read its own member's requests) → `{status: queued|running|done|error, result_text?, error?, conv, started_at, finished_at?}` where `result_text` is the turn's `chat.assistant.final` text — observed by a per-request watcher thread over ChatSessions + the timeline (FC-2 project re-bind). Requests index at `.meshkore/.runtime/team-requests.json` (not committed), GC'd after ~24 h. The member token authorizes ONLY the ask + its own request polls; every other route still compares against the portal token → 401. WS `team.request.created|done|error {member, request_id, ts}` for the cockpit. A2A CARD (TEG-4): `GET /team/<id>/.well-known/agent.json` (no auth — cards are public metadata; the loopback bind is the perimeter) serves an A2A Public Card for exposed members: name, description = first paragraph of the init prompt, `url` = the ask endpoint with the required headers documented (skill description + `metadata.required_headers` + a runnable curl example), one `ask` skill, text I/O modes, bearer security scheme, metadata id/kind/model/exposure/project + poll_url; 404 for internal/unknown members. `build_member_card` is PURE (no I/O) so Phase 2 (`exposure: mesh`, identity-unification) republishes the same card to hub.meshkore.com by changing only WHERE it's sent. `bundle.py` MODULES += `teamext.py`; boot (`projectctx.py`) + scaffold mint tokens for external members via `ensure_for_external`. Route-coverage warranty extended (ask/rotate/requests/card). No Standard bump yet (cluster-local convention; §25 amendment lands with v30 once proven with the Reddit consumer).
- 1.29.0 — AGENT TEAM (initiative `agent-team`, ATM2/ATM9/ATM10/ATM5). Wires the previously-inert `team.py` `TeamStore` end-to-end. STORAGE/SEED (ATM2): a per-project `team_store` on `ProjectContext`; boot AND `daemon.py init`/scaffold now seed the canonical 8-member roster into `.meshkore/team/` when the folder is missing/empty — idempotent, never overwrites operator edits/deletions. HTTP + WS (ATM9, `teamsvc.py` `TeamMixin`, routed in `routes_get.py`/`routes_post.py`/`routes.py`): `GET /team` (frontmatter list sorted by `pinned_order` + per-member live `instances` count = non-archived convs whose `conv_meta.member==id`), `GET /team/<id>` (frontmatter + init-prompt body), `POST /team` (create; model mandatory), `PATCH /team/<id>` (partial frontmatter/body; `kind` + `required` immutable → 409), `DELETE /team/<id>` (409 when `required: true`). TeamStore exceptions map to HTTP codes (NotFound→404, Conflict/Protected→409, Validation→400). Every mutation broadcasts `team.created|updated|deleted {id, ts}` on the same WS bus as `chat.*`. INSTANCES/DISPATCH (ATM10): `POST /chat/dispatch` accepts optional `member` — persisted to `conv_meta` beside type/model/effort (`convmeta.py`), resolving `agent_type` from the member and filling `model`/`effort` from it UNLESS the dispatch body overrides (overrides allowed on any turn); the member's init-prompt body is injected into the FIRST turn's system prompt (`prompts.py` `_section_member`). The binding is FROZEN after the first message (409 on rebind) and singleton members reject a second live instance (409 `singleton_instance_exists`). The coordinator conv `_onboarding_v1` is backfilled to `member=architect-master` on boot. DRAFT (ATM5): new read-only `POST /team/draft` turns free text into a structured member draft via the project's Anthropic key (stdlib `urllib` call to the Messages API, model defaults to the strongest alias, kind always `profile`); returns 503 `llm_unavailable` when no key is configured. No Standard bump (daemon-local capability).
- 1.28.5 — MODEL CATALOG (Claude 5 family). `contextpolicy.py`'s context-window map gained `claude-sonnet-5` (200k tier) plus 1M-variant ids `claude-sonnet-5[1m]` / `claude-opus-4-7[1m]` / `claude-opus-4-6[1m]`, and **fixed `claude-fable-5`**: Fable 5's 1M context is NATIVE — the API default and maximum are both 1M, there is no 200k tier — so the bare id now maps to `1_000_000`, and a `claude-fable-5[1m]` variant no longer inherits 200k via the longest-prefix fallback (the cockpit context-fill gauge was reading ~5× too full for Fable agents). This is a pure data change to the per-platform window map that feeds the `chat.usage` `context` block — no wire/schema/routing change. No allowlist gates models (`--model <id>` is passed straight through to the CLI), so the new ids already dispatched; this only makes the fill-gauge math and the picker correct. Companion OUTSIDE the bundle: cockpit `models.ts` `MODEL_CATALOG` gained pinned Fable 5 + Sonnet 5 options and a `modelShort` family fallback for unlisted fable/mythos variants. `test_contextpolicy` asserts the new windows.
- 1.28.4 — DOCS/CLEANUP (DC-7, initiative `daemon-centralized`): purge the RETIRED per-project-daemon model from copy the daemon EMITS + from project docs. The centralized runtime (ONE daemon per machine, `ProjectContext` registry, `X-MeshKore-Project` routing) was already shipped at Standard v28 and is UNCHANGED — this release is copy/docs only, ZERO runtime/routing change. Daemon-source copy: `scaffold.py`'s `public/README` template now describes the CENTRALIZED model (a project carries no daemon code, is ADOPTED via `POST /projects`, has no `.meshkore/scripts/daemon.py` and binds no port) instead of "run your local daemon"; its module docstring reframed to adoption; `daemon.py`'s entrypoint docstring drops the "multi-instance / architect lists every daemon" line for "one shared daemon serves every project; the rail lists PROJECTS". (Launch-command copy still naming `.meshkore/scripts/daemon.py` as the executable path was intentionally LEFT — the canonical machine-daemon install path is the operator's to confirm.) Companion cleanup OUTSIDE the bundle: `.meshkore/context/{product,stack,glossary,roadmap}`, `workflows/W4-daemon-upgrade`, `docs/conventions/closure-protocol` R6.1 (+ webapp public mirror → single signed-channel release), webapp public onboarding prompts + `editor-rules/.github/copilot-instructions` + `stacks/cluster-dev-claudecode`, and the `custom` agent role-memory (stale per-project notes pruned). The Standard was already centralized at v28 → no bump. Also removed dead per-project-daemon remnants (`.pyc` + `.bkp/` copies). No test surface changed (no new routes, no briefing change) — suite green.
- 1.28.3 — LIVE-TASK OVERLAY. New tiny `GET /roadmap/live` returns the tasks each live subagent is working on right now (task_id/initiative_id/agent_id from the live ChatSessions + conv_meta, per-project). The cockpit polls it (~2.5s) and UNIONS it into activeTaskIds/activeEntriesByInitiative/activeAgentByTask, so the roadmap shows a per-task loader RELIABLY even if a conv.* WS event was missed (reconnect / project switch). conv.* WS stays the instant signal; this is the WS-independent safety net. Route-coverage exercise added; suite 278 passed.
- 1.28.2 — CENTRALIZED-DAEMON BRIEFING. Agents (notably the Roadmap Architect) still ran the per-daemon mental model — probed the daemon, saw /health report a different cluster_id (the central daemon's default), concluded "my project's daemon is down", and tried to git-checkout + launch `.meshkore/scripts/daemon.py` on another port (which member projects no longer have post-centralization). FIX: the universal briefing (`## Daemon endpoints`) teaches the CENTRALIZED model — ONE daemon serves MANY projects, routed by `X-MeshKore-Project: <cluster id>`; every request must carry it; a bare /health|/state reporting another cluster_id is EXPECTED, not 'daemon down'; there is NO per-project daemon to restore. The architect SOP /chat/dispatch step mandates BOTH headers so subagents land in the right project. Golden briefing SHAs regenerated.
- 1.28.1 — TASK FAILURE RESOLUTION. `_persist_task_resolution` (anchorprogress.py) now records a `## Resolution` for FAILED turns too, not just `done`. A non-zero exit (after the TR1 transient-retry shield) marks the anchored task `blocked` + `failed_at` and writes the failure reason (+ files touched) into the body. Before, failed/blocked tasks carried NO resolution → the cockpit's RES line was empty. Now every terminal task turn has content: SUCCESS → blue RES, FAILURE → red RES, so the operator sees WHY a queue item stopped and can intervene. Already-`done` tasks aren't reopened on a late non-zero. Success branch unchanged; suite 277 passed.
- 1.28.0 — CONTEXT-WINDOW AWARENESS (CTX1, initiative `active-context-management`). New `contextpolicy.py`: a per-PLATFORM context policy (claude-code knows its model→window map + self-compacts within a turn; an unmodelled runtime gets a null policy — no gauge, no compaction claim). `chat.usage` events carry a `context` block {platform, window, prompt_tokens, fill_ratio, threshold(0.5), should_compact} → cockpit paints a context-fill gauge. ARCHITECTURE: each turn is a fresh `claude -p` fed a daemon-built briefing (no persistent session since the py-1.6.1 hotfix) — within a turn Claude owns the window, across turns the daemon owns context. Measurement+signal layer; CTX2 (model-delegated frozen compaction at threshold + `context.compressing` event) is the follow-up. bundle MODULES += contextpolicy.py; tests/test_contextpolicy.py; suite 277 passed.
- 1.27.6 — LOCAL auto-unlock. A token for your OWN local daemon is pointless friction (the unlock prompt is only for the future CLOUD daemon). New `GET /auth/local-token` (routes_get.py) hands the bearer token to the SAME-ORIGIN cockpit page over loopback so a local project never prompts — tightly gated to EXACT cockpit/loopback origins (architect.meshkore.com / localhost / 127.0.0.1, NOT the broad `*.pages.dev` CORS allowlist); a malicious site gets a different Origin (refused + CORS-unreadable). Opt out via `cluster.yaml daemon.local_token_auto: false`. Pairs with cockpit self-healing reconnection (the left projects rail is NEVER hidden by a project-scoped dialog).
- 1.27.5 — SIGNED SELF-UPDATE. Auto-update was unsigned (only `ast.parse` + a DAEMON_VERSION marker), so a CDN compromise/MITM could swap in code that runs as the operator. Now every release is Ed25519-signed; the daemon pins the PUBLIC key (`RELEASE_PUBKEY_HEX`) and BOTH update paths (boot + HTTP `/self-update`) call `verify_release_bundle()` (fetch `<url>.sig`, verify the detached sig over the bytes) and REFUSE the swap on missing/invalid sig. Stdlib-only: vendored pure-Python Ed25519 (`crypto_ed25519.py`, RFC-8032, cross-checked vs `cryptography`). Signing is automatic in bundle.py (off-CDN seed `daemon/.release-signing-key` → `dist/daemon.py.sig`); release MUST publish daemon.py + daemon.py.sig.
- 1.27.4 — TRUST/HARDENING pass (field report: a security-conscious onboarding agent flagged adversarial changelog wording + a real CORS gap). (a) CORS: `_cors` no longer sends `Access-Control-Allow-Origin: *` — the OPEN read routes (/state //agents //info //storage/usage) were cross-origin-readable by any site the operator visited; now reflects an ALLOWLISTED origin only (*.meshkore.com + *.pages.dev + loopback) via `_allowed_origin` + `Vary: Origin`. New test_cors.py. (b) HONEST FRAMING: the onboarding split is a SAFETY property — the coding agent only does reversible/inspectable work; the HUMAN starts the long-lived daemon. Corrected the 1.27.2 "agent NEVER prompted" phrasing.
- 1.27.3 — scaffold offline gate + test_scaffold.py. `scaffold._fetch` short-circuits to the offline fallback when `MESHKORE_OFFLINE` (air-gapped first boot no longer hangs ~16s) or `MESHKORE_DAEMON_NO_BOOT_UPDATE` (hermetic test flag → init/auto-scaffold deterministic + network-free). New tests/test_scaffold.py (in-process unit + subprocess init/auto-scaffold-on-boot).
- 1.27.2 — AUTONOMY FIX (even with init, the onboarding agent still asked questions — running `daemon.py init` is "executing downloaded code" + init refusing to clobber forced a --force question). (a) AUTO-SCAFFOLD ON FIRST BOOT — main() no longer SystemExits when cluster.yaml is missing but `.meshkore/` exists; it scaffolds then serves (still refuses if `.meshkore/` is wholly absent). (b) `daemon.py init` on an already-scaffolded cluster is a GRACEFUL no-op (exit 0). genPrompt.ts reduced to create-folder + curl daemon+TLS + print the launch command for the operator.
- 1.27.1 — init .gitignore: ignore `.meshkore/scripts/` wholesale (was scripts/__pycache__ + scripts/tls/privkey.pem only). The downloaded daemon.py auto-updates (committing it churns diffs) + the TLS bundle is re-fetchable + privkey is secret. Matches Standard v27 folder_layout (scripts committed:false) + §2.2 deny-list.
- 1.27.0 — `daemon.py init` SELF-BOOTSTRAP. The Architect "Add a project" prompt hand-wrote the entire .meshkore tree and DRIFTED hard (pinned STANDARD_VERSION=7 while live was v26; `mkdir -p ${name}` broke on spaces; wrote `id: <display name>` violating the slug pattern; stopped to ask for a description). FIX moves scaffolding INTO the daemon: new scaffold.py + `daemon.py init --name … [--id] [--desc] [--force]` writes the full v26 layout schema-correct and pins STANDARD_VERSION to the LIVE published version (offline-fallback DEFAULT_STANDARD_VERSION) — so the drift class is structurally impossible. bundle: scaffold.py added (after cluster.py).
- 1.26.1 — cockpit → "Architect IDE" in the agent briefing (prompts.py + _roadmap_architect). Golden briefing SHAs regenerated. Internal method/var/CSS identifiers + historical changelog entries keep the legacy codename (product-rename practice). Committed; NOT deployed.
- 1.26.0 — RENAME "protocols" → "workflows". "protocol" is reserved for agent-comms standards (A2A/MCP/HTTP); an ordered operational runbook is a **workflow**. `protocols.py`→`workflows.py` (`WorkflowsRegistry`, `ProtocolsRegistry` alias kept); `paths.workflows_dir`/`workflows_log` (reads `.meshkore/workflows/`, legacy `protocols/` fallback); globs `W<N>-`+legacy `P<N>-`; `GET /workflows*` canonical with `/protocols*` deprecated aliases; broadcasts `workflows.updated` + (deprecated) `protocols.updated`. Cluster folder + P1–P7→W1–W7 + convention doc renamed. Route-coverage warranty extended. Back-compat throughout so the cockpit keeps working pre-update. Standard §14 + cockpit panel follow.
- 1.25.3 — AOF1 autonomous-output-feed (roadmap-architect chat = one continuous event feed).
- 1.25.2 — VRF8: the auto-downloaded Chrome-for-Testing now drives reliably. Root cause was NOT the CDP transport: `zipfile.extractall` drops unix exec bits, so CfT's helper binaries (`chrome_crashpad_handler`, Framework Helpers) unpacked non-executable → `FATAL …: Permission denied` → unstable browser whose ws reset on `Target.attachToTarget`. Fix: `_download_chrome_for_testing` restores each entry's mode from the zip `external_attr`. With perms intact the existing stdlib WS transport drives CfT end-to-end — no pipe transport needed. No-host-browser path now fully works (download CfT into `.meshkore/.runtime/browser/` + drive). Removed the 1.25.1 "experimental" download caveat. No Standard bump.
- 1.25.1 — Verify hardening (operator review). (a) Downloaded browser now lives INSIDE the cluster at `.meshkore/.runtime/browser/` (was OS cache) — `browser_dir` threads through; `$MESHKORE_BROWSER_DIR` overrides. (b) Credentialed pages: `state` accepts `headers`/`basic_auth`/`cookies` (set before navigation) on top of `localStorage` — login-walled URLs reachable; never bypasses auth. (c) On-demand discovery: every agent's universal briefing lists `POST /verify` as an on-demand capability (call when asked / when a render looks broken, NOT per-edit) — golden briefing SHAs regenerated. (d) CDP launch hardened: connect via DevToolsActivePort port + ws-path line directly (immediate poll-and-connect), skipping the racy `/json/version` round-trip. KNOWN GAP (VRF8): driving the auto-downloaded Chrome-for-Testing headless is still unreliable (CfT 150 resets ws on attachToTarget) — a host browser (Windows=Edge, mac/linux=Chrome) is the supported path. No Standard bump.
- 1.25.0 — MeshKore Verify VRF1+VRF2 (initiative `meshkore-verify`, local-first visual+functional verification). NEW `verify.py`: a **stdlib-only Chrome DevTools Protocol client** (hand-rolled WebSocket over `socket`/`struct`/`ssl` — NO Playwright, NO pip dep, preserves the single-`.py` zero-install distribution) that discovers a host browser (Chrome/Brave/Edge on macOS; Edge ships with Windows → zero download) or downloads portable Chrome-for-Testing into the OS cache (a `.zip`, no installer, outside the project). `verify(spec)→evidence`: multi-viewport full-page screenshots, console/network capture, layout heuristics, a step DSL (goto/click/fill/waitFor/assert), api checks, verdict; standalone CLI too. NEW `verifysvc.py` (`VerifyMixin`): `POST /verify` (embedded, or proxy to a remote A2A verify agent when `cluster.yaml#verify.mode=agent`), shots stored under `.meshkore/.runtime/verify/<conv>/`, served via `GET /verify/shot` (path-confined loopback), `verify.result` WS broadcast (VRF7). `cluster.yaml#verify` config block. `bundle.py`: two new MODULES + `_strip_main_block` so an inlined module's `__main__` can't hijack the daemon's argv (caught by test_parity). Engine decision supersedes VRF1's original Playwright plan. Post-task auto-hook deferred to VRF4 (`run_for_spec` core in place). Tests: route-coverage + parity extended for the two routes; full suite 223 passed.
- 1.24.1 — QX5 execution-registry: a finished task records what it CHANGED. Runner captures HEAD at turn start (`runnerspawn._turn_start_sha`); `_persist_task_resolution(start_sha=…)` diffs `start..HEAD` → writes `commit_shas` (v26 frontmatter field) + a "Ficheros modificados" list into the `## Resolution` body (no schema change → no Standard bump). Empty when the turn committed nothing; caps 60 files / 25 commits; quiet on any git failure. Feeds the cockpit archived registry (QX4). Tests: route-coverage gains the `/knowledge` GETs (pre-existing gap from 1.24.0); spawn-argv characterization stays green (git probe is best-effort, never breaks spawn).
- 1.12.8 — architect curation-vs-execution rule. Field report 2026-06-02: after asking the architect to "review the roadmap", tasks the architect curated (trimmed body, fixed frontmatter cosmetic fields) ended up with `status: active` and stayed yellow/blinking in the cockpit, with no agent alive on them. Added explicit FORBIDDEN rule: setting `status: active` on a task purely to claim it for editing/curation is forbidden. `active` means a coder subagent is dispatched against this task RIGHT NOW (`activeTaskIds().has(task.id)`). Curating the body / fixing tags / trimming verbose intros is curation — leave `status` untouched. Pairs with TaskCard.tsx fix that removed the pulse animation from `status: active` alone — pulse is now reserved for the live-agent branch.
- 1.12.7 — architect no-disguised-no-ops rule. Field report 2026-06-02: a 2-min Run-all pass closed 3 initiatives looking like real work — architect had only touched mtimes (re-wrote 21 files with identical content) to kick the daemon's stale in-memory `serverStore` view. Disk + HEAD both already said `status: done` for everything; the rewrite was cosmetic. Added explicit FORBIDDEN rule + correct behaviour spec (cite SHA, recommend /reload, no fake diary entry). 1.12.4 initiative status consistency guard preserved.
- 1.12.3 — deploy escalation boundary. Added to architect's DECISION MATRIX 3 dedicated rows for handling `deploy` agent `✗` returns: (a) build/code error in app source → dispatch focused custom coder + re-dispatch deploy; (b) infra-only issue → re-dispatch deploy with edit-authorisation; (c) post-deploy verification mismatch → diagnose propagation, then `blocked: deploy-unverified` after 2 attempts. The `deploy` agent prompt gained an explicit BOUNDARY section listing files it CAN edit (wrangler.toml, fly.toml, links.yaml, deploy scripts, READMEs) vs files it CANNOT edit (apps/*/src, packages/*/src, business logic, tests, migrations). Closes the operator field-report bug where the deploy agent silently failed on a Next.js edge-incompat import and reported `✓ deploy done` while initech.com served the previous version for 13h.
- 1.12.2 — agent honesty pass. Two prompt fixes from field report 2026-05-31:
-   (a) `deploy` agent prompt completely rewritten — mandatory read of `.meshkore/links.yaml` + `.meshkore/modules/<id>/README.md` + `.meshkore/credentials/` BEFORE acting; mandatory post-deploy verification via provider CLI OR curl-against-prod.url with version match; explicit "deploy isn't done until verified" rule. Closes the bug where the agent shipped a `partial-pass` smoke + a `web-build-failed` component and still reported `✓ deploy done` on the top line.
-   (b) Commit cadence in the architect prompt now mandates VERIFY-BEFORE-CLAIMING-DONE for ALL agent types (code → build exit 0, deploy → curl/CLI version match, db → SELECT read-back, testing → actual test run) + HONEST REPORTING with `✓` vs `✗` as the first character. Stops the false-positive success pattern across the whole fleet.
- Periodic VersionWatcher (py-1.12.1) + 4 dispatch invariants (py-1.12.0) preserved.
- 1.12.1 — periodic VersionWatcher thread polls the CDN for upgrades every cluster.yaml.daemon.auto_update_check_interval_sec (default 1800s / 30min). When a newer DAEMON_VERSION is published AND no chat session is in flight AND cluster.yaml.daemon.auto_update is true, the watcher self-invokes /self-update so the cluster stays current without operator action. Designed for fleet-scale operation: 100 daemons keep themselves fresh on the same cadence the CDN ships. The 4 safety nets from 1.12.0 still apply. Architect prompt strengthened with explicit phase-order (foundation→build→test→ship) + depends_on reading instruction (field report 2026-05-31: architect picked tasks in apparent random order).
- 1.12.0 — roadmap safety net. 4 NEW invariants on top of the 1.10.25/.28 set, all enforced server-side at chat_dispatch time:
-   Invariant 4 — Wave cap. At most WAVE_CAP (default 3, cluster.yaml.architect.wave_cap) work-* subagents alive at once per parent_conv. Bounds quota burn during a wave + prevents architect prompt bugs from spawning 7 parallel.
-   Invariant 5 — Required join keys. work-* conv dispatch MUST carry both initiative_id AND task_id. Closes the bypass where dispatch without these fields skipped Invariants 2+3.
-   Invariant 6 — Depends-on gate. Task being dispatched must have its `depends_on:` frontmatter satisfied (every referenced task is `done`). Refuses 409 with the missing list. Prevents the architect from racing a downstream task before its upstream finishes.
-   Invariant 7 — Claimed-commit verification. The wake hook classifier now runs `git cat-file -e <sha>` on every commit hash the subagent claimed. If the sha doesn't exist in the repo, the verdict is downgraded from 'success' to 'no-commit' so the architect doesn't credit phantom work. Catches subagents that hallucinate commit SHAs.
- Together: tighter token spend (wave cap), no ghost commits accepted as done (verification), no impossible dispatches accepted (depends_on), no bypasses of the linear-init policy (required join keys). py-1.11.3 credentials CRUD preserved.
