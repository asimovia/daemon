"""Prompt composition for one agent turn — the briefing pipeline.

Everything that turns a project (its store, read through the project tool)
+ the operator's message into the markdown prompt piped to `claude -p`:

* ``AGENT_PROMPTS``           — declarative per-agent-type registry
                                (role / focus / redirect / storage / quota).
* ``_agent_manifest`` +
  ``_agent_type_normalised`` +
  ``_agent_type_from_conv_slug`` — agent-type resolution helpers.
* ``_conversation_history``   — last-N-turns rolling-summary reader.
* ``BriefingPipeline``        — stacks the sections into the final prompt.

Composition only — no subprocess, no sockets, no locks. The inputs are a
``Paths`` + ``Cluster`` + per-turn args and read-only calls to the project
tool; the only output is a string.

Bundler note: imports its shared helpers from utils/paths (stripped by
``bundle.py``; the names resolve in the bundle's flat namespace).
daemon.py re-exports ``AGENT_PROMPTS`` / ``_agent_manifest`` /
``_agent_type_*`` / ``BriefingPipeline`` so ``daemon.X`` stays stable
for callers and tests. quota.py imports ``AGENT_PROMPTS`` +
``_agent_manifest`` from here directly."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from agent_prompts import AGENT_PROMPTS
from agent_types import (  # noqa: F401 — re-exported for the ~7 importers + daemon/tests
    _agent_manifest,
    _agent_type_from_conv_slug,
    _agent_type_normalised,
)
from paths import Paths
from storesvc import StoreError, ToolRefused, store_json, store_rows
from utils import (
    _daemon_base_url,
    _iter_timeline_files,
    _read_timeline_file,
)

# The daemon's ``Cluster`` type lives in daemon.py (loaded after this module
# + after the bundle's prompts section), so it can't be imported here. Like
# storage.py, prompts annotates cluster params as ``Any`` — the only access
# is duck-typed (``cluster.data``). A TYPE_CHECKING import is NOT used: the
# bundler strips sibling/daemon imports, which would leave an empty
# ``if TYPE_CHECKING:`` block and break the single-file build.


def _conversation_history(
    paths: "Paths",
    conv: str,
    limit: int = 12,
    rolling_summary_threshold: int = 12,
    summary_head_chars: int = 200,
) -> List[str]:
    """Walk timeline files newest→oldest, return last `limit` turns of
    `conv` formatted as 'USER: …' / 'YOU (last turn): …'.

    py-1.5.0 — Rolling-summary compaction. If the conv has more than
    `rolling_summary_threshold` turns total, the older turns (beyond
    the most-recent `limit`) are collapsed into a single 'EARLIER:'
    block listing one truncated line per turn so the agent still has
    *some* awareness of what was discussed before its recent window,
    without paying the full token cost. Previous behaviour: silently
    drop everything beyond turn 12, the agent had amnesia past that.
    """
    if not paths.timeline_dir.exists():
        return []
    # Collect ALL turns for the conv, oldest → newest, scanning all
    # timeline files (jsonl + jsonl.gz from rotation). Bounded by the
    # caller's overall history dataset size; cheap on small projects.
    all_turns: List[Tuple[str, str]] = []
    for f in sorted(_iter_timeline_files(paths)):
        for ev in _read_timeline_file(f):
            if ev.get("conv") != conv:
                continue
            t = ev.get("type")
            if t not in ("chat.user", "chat.assistant", "chat.assistant.final"):
                continue
            who = "USER" if t == "chat.user" else "YOU (last turn)"
            text = str(ev.get("text") or "").strip()
            if not text:
                continue
            all_turns.append((who, text))
    if not all_turns:
        return []
    # Split into "earlier" (everything beyond `limit`) and "recent".
    if len(all_turns) <= max(limit, rolling_summary_threshold):
        recent = all_turns
        earlier: List[Tuple[str, str]] = []
    else:
        recent = all_turns[-limit:]
        earlier = all_turns[:-limit]
    out: List[str] = []
    if earlier:
        # Collapsed view of older turns — one short line each, prefixed
        # so the agent knows these are summarised.
        head_lines = [
            f"  • {w}: {t[:summary_head_chars]}{'…' if len(t) > summary_head_chars else ''}"
            for w, t in earlier
        ]
        out.append(
            f"EARLIER turns in this conversation ({len(earlier)} compacted, oldest first):"
        )
        out.extend(head_lines)
        out.append("")  # blank line before recent block
    # Recent turns at full 800-char truncation (same as before).
    out.extend(f"{w}: {t[:800]}" for w, t in recent)
    return out


# ───────────────────────────────────────────────────────────────────────
# Briefing pipeline (py-1.4.0)
#
# The agent's prompt is composed by stacking small, independent sections.
# Each section is a method on BriefingPipeline returning a markdown block
# (or "" to skip itself). Project data comes from the project tool
# (`base`, `query`), never from files.
#
# Adding a new section is a one-line append in `build()`. Each section
# is small enough to maintain without touching others, which makes
# evolution safe even as the briefing grows.
#
# Main sections, in order (see build() for the full list):
#   1. project_context    — the tool's `base` (map, now, pinned docs, the
#                           bound member's slice + role prompt)
#   2. role               — who you are + where
#   3. core_rules         — stable hard rules (don't push, don't edit creds)
#   4. cluster_snapshot   — N initiatives, M tasks, P modules
#   5. project_mode       — bootstrap brief if empty, ø otherwise
#   6. cockpit_context    — operator-attached context_docs[] from /chat/dispatch
#   7. history            — last N turns from .meshkore/timeline/
#   8. user_turn          — what the user just typed
#
# All sections are separated by `\n\n---\n\n` so the LLM reads them as
# discrete blocks rather than one flat wall.


# py-1.4.1 — Stopwords for the context-coverage heuristic. These are
# tokens that pass the capitalised-token regex but are uninformative
# (sentence starters, generic acronyms). Lowercased for comparison.


# py-1.7.0 — Specialised agent prompt registry. Each agent type gets a
# role + focus + redirect + storage rules block. The default "custom"
# (a.k.a. General coder) keeps the original coordinator behaviour: full
# roadmap / module / task authority. Service agents (deploy / db /
# testing / audit / docs / review) get a tight focus + an explicit
# "redirect to General coder" clause so they refuse out-of-scope work
# cleanly instead of bumbling into roadmap edits.
#
# Why declarative: scaling. Adding a new agent type later = one entry
# here, no `if agent_type == 'foo':` branches scattered across the
# briefing pipeline. The pipeline reads from this dict.


# AGENT_PROMPTS relocated to agent_prompts.py (DM-modularize-3) — ~940
# lines of prompt text; imported above and re-exported so callers that
# do `from prompts import AGENT_PROMPTS` (quota.py, daemon.py) are unchanged.


def _fmt_request_amendments(req: Dict[str, Any], indent: str = "  ") -> str:
    """BT-13 — the amendments recorded on one open request, as indented
    lines to append under that request wherever a batch is shown. "" when
    it has none."""
    amends = req.get("amendments") if isinstance(req, dict) else None
    if not isinstance(amends, list) or not amends:
        return ""
    out = []
    for a in amends:
        if not isinstance(a, dict):
            continue
        text = " ".join(str(a.get("text") or "").split())
        if len(text) > 300:
            text = text[:300] + "…"
        out.append(f"\n{indent}- AMENDED {str(a.get('at') or '')[:16]}: {text}")
    return "".join(out)


class BriefingPipeline:
    """Composes the prompt sent to `claude -p` for one agent turn.
    See module-level comment above for the section order + rationale."""

    SECTION_SEP = "\n\n---\n\n"

    def __init__(
        self,
        *,
        paths: "Paths",
        cluster: Any,
        identity: str,
        conv: str,
        user_text: str,
        context_docs: Optional[List[Dict[str, Any]]] = None,
        agent_type: Optional[str] = None,
        agent_id: Optional[str] = None,
        engine_switched: Optional[str] = None,
        daemon_port: Optional[int] = None,
        daemon: Any = None,
    ):
        self.paths = paths
        self.cluster = cluster
        # daemon-centralized — the LIVE port the central daemon is listening on,
        # injected by the runner from its daemon back-ref. This is the SINGLE
        # source of truth for the in-briefing base URL. Reading a per-project
        # `.runtime/port` file instead was fragile: an ADOPTED project never gets
        # one written, so the read fell back to a hardcoded 5570 and every agent
        # probed a dead port ("daemon down" false alarm, field 2026-07-09).
        self.daemon_port = daemon_port
        # REL1 — optional back-ref, used only to report which jobs are
        # running right now. Never required: every non-dispatch caller
        # (tests, tooling) constructs the pipeline without it.
        self.daemon = daemon
        self.identity = identity
        self.conv = conv
        self.user_text = user_text
        self.context_docs = context_docs or []
        # py-1.7.0 — agent_type drives role / focus / redirect / rules
        # selection from AGENT_PROMPTS. Defaults to 'custom' (General
        # coder) when missing/unknown so older cockpits and direct API
        # callers keep working.
        self.agent_type = _agent_type_normalised(agent_type)
        self.agent_id = (agent_id or "").strip() or None
        self._counts: Optional[Dict[str, int]] = None
        # py-1.7.0 — cadence: detect whether this conv has had any prior
        # assistant turn. The full role+rules block is sent on the first
        # turn (so the agent gets the complete onboarding); on subsequent
        # turns we send a tight role reminder only, saving tokens and
        # keeping the conversation snappier.
        self.is_first_turn = self._detect_first_turn()
        # ES-1 — a new code client has none of what the previous one was
        # told: no role block, no member profile, no project onboarding. Its
        # first turn gets the FULL briefing again, as if the conv were new;
        # the history section still carries what was said.
        self.engine_switched = (engine_switched or "").strip() or None
        if self.engine_switched:
            self.is_first_turn = True

    def _detect_first_turn(self) -> bool:
        try:
            for f in _iter_timeline_files(self.paths):
                for ev in _read_timeline_file(f):
                    if ev.get("conv") != self.conv:
                        continue
                    if ev.get("type") in (
                        "chat.assistant.final",
                        "chat.assistant.delta",
                    ):
                        return False
            return True
        except Exception:
            return True

    def build(self) -> str:
        sections = [
            # Standard §46 — the project's base layer from the tool,
            # prepended BEFORE the role block (with the bound member's slice
            # and role prompt).
            self._section_project_context(),
            self._section_role(),
            self._section_engine_switch(),
            self._section_team(),
            # BT-13 — what this agent has handed out that is still open, so an
            # operator message that changes its scope gets to it.
            self._section_in_flight(),
            self._section_run_to_completion(),
            self._section_core_rules(),
            self._section_jobs(),
            self._section_agent_focus(),
            # ORC1/ORC3 (orchestrator-that-plans) — the Orchestrator's SOP
            # is above; these two are the STATE it executes against, rebuilt
            # every turn: the operator's queue with per-task readiness, and
            # the roster it may dispatch to. Before this the roadmap reached
            # it as three count lines and the team as nothing at all, so its
            # only model of both was its own past narration.
            self._section_execution_queue(),
            self._section_orchestrator_team(),
            self._section_agent_redirect(),
            self._section_agent_memory(),
            self._section_cluster_snapshot(),
            self._section_project_mode(),
            self._section_cockpit_context(),
            self._section_anchor_nudge(),
            self._section_history(),
            # py-1.10.8 — only non-empty when user_text starts with
            # `[architect-consult]` on the `_onboarding_v1` conv. Forces
            # A001 to decide instead of bouncing the question back.
            self._section_consult_addendum(),
            self._section_user_turn(),
        ]
        brief = self.SECTION_SEP.join(s for s in sections if s and s.strip())
        # Substitute the live daemon version into the architect's commit-
        # trailer SOP. DAEMON_VERSION lives in the leaf `constants` module
        # (DA-CONST-01) — a dependency-free import, no cycle, available at
        # module load. No-op for agent types whose briefing lacks the token.
        from constants import DAEMON_VERSION

        return brief.replace("__MESHKORE_VERSION__", DAEMON_VERSION)

    # ── sections ──────────────────────────────────────────────────

    def _section_project_context(self) -> str:
        """Standard §46 — the project's base layer, from the project tool:
        the map, what is happening now, the pinned docs and, for a conv bound
        to a member, that member's knowledge slice and role prompt
        (`base --for <member>`). Its size is reported by the tool, never
        capped here. "" when the store cannot answer (the briefing must
        never fail on it)."""
        member = self.bound_member()
        argv = ["base"] + (["--for", member] if member else [])
        try:
            text = str(store_json(self.paths.root, argv).get("text") or "")
        except (StoreError, ToolRefused) as e:
            if not member:
                return ""
            try:
                text = str(store_json(self.paths.root, ["base"]).get("text") or "")
            except (StoreError, ToolRefused):
                return ""
            text += f"\n(member `{member}` has no card in this project: {e})\n"
        if not text.strip():
            return ""
        return (
            "Everything between the markers below is the project's base "
            "layer (MeshKore Standard §46), read from the project tool. Treat "
            "it as authoritative — do not re-derive or re-debate it.\n\n"
            "=== PROJECT BASE ===\n" + text.strip() + "\n=== END BASE ==="
        )

    def _section_role(self) -> str:
        # py-1.7.0 — Role text is now driven by AGENT_PROMPTS so service
        # agents (deploy / db / testing / ...) get their own framing,
        # not a generic "coordinator" label.
        prompt = AGENT_PROMPTS.get(self.agent_type) or AGENT_PROMPTS["custom"]
        role = prompt["role"]
        # On subsequent turns, send a tight role reminder only.
        if not self.is_first_turn:
            return (
                f"## Role reminder\n\n{role}\n\n"
                f"Cluster root: `{self.paths.root}` · Identity: "
                f"`{self.identity}` · Conv: `{self.conv}`"
                + (f" · Agent: `{self.agent_id}`" if self.agent_id else "")
            )
        return (
            f"## Role\n\n{role}\n\n"
            f"Cluster root: `{self.paths.root}`\nIdentity: `{self.identity}`"
            f" · Conv: `{self.conv}`"
            + (f" · Agent: `{self.agent_id}`" if self.agent_id else "")
        )

    def _section_engine_switch(self) -> str:
        """ES-1 — say it once, on the first turn after the operator moved
        this conv to another code client, so the agent does not assume
        tool state, plans or files it never saw."""
        if not self.engine_switched:
            return ""
        return (
            "## New code client for this conversation\n\n"
            f"Until now this conversation ran on `{self.engine_switched}`. The "
            "operator switched it; you are a fresh session that has only this "
            "briefing and the recent turns below. Do not claim to remember "
            "anything that is not written here — re-read files before acting "
            "on them."
        )

    def _delegation_position(self) -> Dict[str, Any]:
        """HD-3 — where this conv sits in the delegation tree, read from the
        conv sidecar (cheap: one small JSON).
        `{depth, parent, member, max_depth}`."""
        depth, parent, member = 0, None, None
        requests: List[Dict[str, Any]] = []
        # The coordinator conv is the operator's root by definition, whatever
        # linkage the architect-consult protocol left in its sidecar.
        if self.conv == "_onboarding_v1":
            return {
                "depth": 0,
                "parent": None,
                "member": self._sidecar_member(),
                "max_depth": self._max_depth(),
                "requests": [],
            }
        try:
            meta = (
                json.loads(
                    (self.paths.runtime / "conv_meta.json").read_text(encoding="utf-8")
                    or "{}"
                ).get(self.conv)
                or {}
            )
            parent = str(meta.get("parent_conv") or "") or None
            member = str(meta.get("member") or "") or None
            depth = int(meta.get("depth") or (1 if parent else 0))
            # HD-12 — a member session has no single parent: it has a ledger
            # of open requests. Its depth is the deepest one it is holding,
            # and the requests themselves are what it owes an answer to.
            reqs = meta.get("open_requests")
            if isinstance(reqs, list) and reqs:
                requests = [r for r in reqs if isinstance(r, dict)]
                depth = max([depth] + [len(r.get("chain") or []) for r in requests])
                parent = (
                    parent
                    or str(
                        requests[-1].get("parent_label")
                        or requests[-1].get("parent_conv")
                        or ""
                    )
                    or None
                )
        except Exception:  # noqa: BLE001 — no sidecar = a root
            pass
        return {
            "depth": depth,
            "parent": parent,
            "member": member,
            "max_depth": self._max_depth(),
            "requests": requests,
        }

    def _sidecar_member(self) -> Optional[str]:
        """The team member this conv is an instance of, from the sidecar."""
        try:
            meta = (
                json.loads(
                    (self.paths.runtime / "conv_meta.json").read_text(encoding="utf-8")
                    or "{}"
                ).get(self.conv)
                or {}
            )
            return str(meta.get("member") or "") or None
        except Exception:  # noqa: BLE001
            return None

    def _max_depth(self) -> int:
        try:
            raw = (self.cluster.data.get("delegation") or {}).get("max_depth")
            if raw is not None:
                return max(1, min(8, int(raw)))
        except Exception:  # noqa: BLE001
            pass
        return 3

    def _is_operator_agent(self) -> bool:
        """The project's one coordinator: `_onboarding_v1`, or a conv at
        depth 0 bound to the Architect member. Never a worker."""
        if self._is_orchestrator():
            return False
        if self.conv == "_onboarding_v1":
            return True
        pos = self._delegation_position()
        if pos.get("depth") or pos.get("parent"):
            return False
        from team import ARCHITECT_IDS

        return pos.get("member") in ARCHITECT_IDS

    def _section_run_to_completion(self) -> str:
        """RUN-1 / BT-19 — the Architect runs the queue itself.

        acme, 2026-09-28: a separate Orchestrator ran in parallel to the
        Architect and both briefed the same developer. There is ONE
        coordinator now: this agent delegates the queue's READY tasks to the
        members, is woken by each report, and keeps going."""
        if not self._is_operator_agent():
            return ""
        port = self.daemon_port
        if not port:
            try:
                port = int(self.paths.port_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                port = 5570
        base = _daemon_base_url(port)
        cluster_id = getattr(self.cluster, "id", "") or ""
        return (
            "## Running the queue\n\n"
            "You are the project's only coordinator. When the operator says run "
            'it end to end — *"hazlo todo"*, *"no pares"*, the Run queue button '
            "— you run the `## Execution queue` yourself:\n\n"
            "1. The roadmap must say what to run (initiatives `active`/`next`, "
            "tasks with `depends_on`). Fix that first if it does not. To stage a "
            f"different set: `POST {base}/roadmap/queue` "
            '`{"initiatives":["<id>",…]}` (headers `Authorization: Bearer <token '
            "from .meshkore/credentials/portal-token>`, `X-MeshKore-Project: "
            f"{cluster_id}`).\n"
            "2. Delegate EVERY `READY NOW` task at once, each to the member that "
            "fits (`## Your team`): each brief gets its own session and they run "
            "in parallel, up to your fan-out cap. Group tasks into one brief only "
            "when they touch the same files.\n"
            "3. END YOUR TURN. Each report wakes you: apply it (task done / "
            "blocked), re-read the queue — a finished task can make an earlier one "
            "ready — and delegate what is ready now. A progress update needs one "
            "sentence to the operator, nothing else.\n"
            "4. Stop only when nothing is ready and nothing is in flight (then "
            "summarise the pass: shipped / blocked / decisions), or when a "
            "decision is genuinely the operator's. Never stop just because a turn "
            "is long."
        )

    def _in_flight_requests(self) -> List[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """(child conv, its sidecar, request) for every open request THIS
        conv handed out."""
        try:
            all_meta = (
                json.loads(
                    (self.paths.runtime / "conv_meta.json").read_text(encoding="utf-8")
                    or "{}"
                )
                or {}
            )
        except Exception:  # noqa: BLE001
            return []
        out = []
        for conv, meta in all_meta.items():
            if not isinstance(meta, dict) or conv == self.conv:
                continue
            for r in meta.get("open_requests") or []:
                if isinstance(r, dict) and str(r.get("parent_conv") or "") == self.conv:
                    out.append((conv, meta, r))
        out.sort(key=lambda t: str(t[2].get("at") or ""))
        return out

    def _section_in_flight(self) -> str:
        """BT-13 — `## In flight`: the open requests this conv holds on
        others, and, for the operator's own agent, the rule that every
        operator message is checked against them before answering.

        acme, 2026-09-28: the operator narrowed #SEL1 from 20 clubs to
        LaLiga's 42 while the developer was already on it; the Architect
        answered with 20 and the change never reached anyone."""
        items = self._in_flight_requests()
        if not items:
            return ""
        rows = []
        for conv, meta, r in items:
            who = f"`{conv}`" + (
                f" ({meta.get('member')})" if meta.get("member") else ""
            )
            task = r.get("task_id") or ""
            inits = r.get("initiatives") or []
            scope = (
                f" · task `{task}`"
                if task
                else (f" · initiatives {', '.join(map(str, inits))}" if inits else "")
            )
            first = " ".join(str(r.get("brief") or "").split())[:140]
            rows.append(
                f"- `{r.get('id')}` → {who}{scope} — {first}"
                + _fmt_request_amendments(r)
            )
        body = (
            "## In flight — what you handed out that is still open\n\n"
            + "\n".join(rows)
            + "\n\nIf the scope of any of these changes, `amend` it (`## Your team`) "
            "— the child gets it at its next step and passes it down to whatever it "
            "delegated in turn."
        )
        if self._is_operator_agent():
            body += (
                "\n\n**Before you answer, check the operator's message(s) against "
                "this list.** If several arrived while you were working they reach "
                "you as `Message 1/N`, `Message 2/N`, … — every one of them is a "
                "requirement, not only the last. For each message that changes the "
                "scope of something above (narrows it, widens it, changes a number, "
                "a target, a constraint):\n"
                "1. `amend` that request FIRST;\n"
                "2. update the task file's spec so the roadmap says the new scope;\n"
                "3. THEN answer, saying in one line what you amended."
            )
        return body

    def _section_team(self) -> str:
        """GA-3 (`generic-agents`) — `## Your team`: the roster as a catalog
        of things this agent can DO, with exactly two verbs.

        What this replaces: a 200-line section that quoted an authored
        delegation contract (`owns` / `never` / `delegates_to`) and spent
        most of its length on rules about when handing off was permitted.
        It read like a permissions system, it needed three hand-maintained
        fields per member to say anything at all, and it offered exactly
        one move — spawn another session — for every situation.

        The two verbs now:

          * **become** — adopt a teammate's profile for the next turn. No
            new session, no new row in the operator's rail, no report to
            wait for. This is the right move most of the time and it did
            not exist before, which is why the old section had to argue so
            hard about when NOT to delegate.
          * **delegate** — the existing rail (HD-3): the member's own
            session does the work, appears in the rail, reports back, and
            the daemon wakes this agent when it does. For work that should
            run in parallel, or that belongs to somebody else's judgement.

        The catalog line is DERIVED (title + the first real sentence of the
        member's prompt), so adding a teammate is writing a card and
        nothing else."""
        try:
            from team import TeamStore

            store = TeamStore(self.paths)
            roster = store.team_list()
        except Exception:  # noqa: BLE001 — no roster, no section
            return ""
        if not roster:
            return ""
        pos = self._delegation_position()
        port = self.daemon_port
        if not port:
            try:
                port = int(self.paths.port_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                port = 5570
        base = _daemon_base_url(port)
        cluster_id = getattr(self.cluster, "id", "") or ""
        me = pos.get("member") or ""

        def _one_line(m: Dict[str, Any]) -> str:
            """The member's own first sentence. GA-1 removed the authored
            `owns` field: a prompt that opens "You own releases and
            deploys" already says what the member is for, and deriving it
            means the catalog can never drift from the card."""
            try:
                body = (store.team_get(str(m.get("id"))).get("body") or "").strip()
            except Exception:  # noqa: BLE001
                return ""
            for para in body.split("\n\n"):
                line = " ".join(para.split())
                if not line or line.startswith("#"):
                    continue
                # First SENTENCE, not the first paragraph: cards open with
                # one-line missions and this is quoted into every spawn.
                for stop in (". ", "; "):
                    if stop in line:
                        line = line.split(stop)[0] + "."
                        break
                return (line[:160] + "…") if len(line) > 160 else line
            return ""

        rows = []
        for m in roster:
            mid = str(m.get("id") or "")
            if not mid or mid == me:
                continue
            ctx = [str(c) for c in (m.get("context") or [])]
            ctx_s = f" · knows {', '.join(ctx)}" if ctx else ""
            rows.append(f"- `{mid}` · {m.get('title') or mid} — {_one_line(m)}{ctx_s}")
        if not rows:
            # A one-member team is a legitimate setup, and telling that
            # agent to look for teammates it does not have is how it ends
            # up inventing one.
            return (
                "## Your team\n\n"
                "You are the only member of this team. Everything is yours to "
                "do directly — there is nobody to hand work to, and that is a "
                "working configuration, not a gap to route around."
            )

        head = (
            "## Your team\n\n"
            "These are the other agent profiles defined for this project. Treat "
            "them as tools you can pick up, not as colleagues you must ask "
            "permission from."
        )
        catalog = "### Catalog\n\n" + "\n".join(rows)

        # BT-3 (base-team, v38) — delegate is the default, become the
        # exception. v37 had it the other way round, and on a real project
        # (acme) one thread ended up carrying the developer's diff, the
        # commit rules and the deploy runbook at once: *"puede llevar a un
        # contexto grande y confuso"*. A delegated teammate loads its own
        # profile and only its slice; the coordinator keeps the plan.
        become = (
            "### `become` — only for a quick switch\n\n"
            "For a single short step squarely in another profile, when "
            "spinning up its session is not worth it, put "
            "`⟦become⟧ <member id>` on its own line and end the turn: your "
            "next turn is briefed as that member, in this same conversation. "
            "Do not use it to chain a whole pipeline through one thread — "
            "that is what `delegate` is for."
        )

        delegate = (
            "### `delegate` — the default way to use a teammate\n\n"
            "Hand a step to the member whose profile fits it. It runs in that "
            "member's own session, with its own standing instructions and only "
            "its slice of the context, and reports back to you; you chain the "
            "next step from the report (build → commit → deploy). Give "
            "independent steps to different members at once.\n\n"
            f"`POST {base}/chat/delegate` with BOTH headers "
            "`Authorization: Bearer <token from .meshkore/credentials/portal-token>` "
            f"and `X-MeshKore-Project: {cluster_id}`. Body:\n\n"
            '```json\n{"parent_conv":"'
            + self.conv
            + '","member":"<id from the catalog>",'
            '"brief":"<what to do, its acceptance, where the relevant code is>"}\n```\n\n'
            "The brief INHERITS your initiative and task — pass "
            "`initiative_id`/`task_id` only to override. It answers "
            "`202 {conv, request_id, open_requests, reused}`. **Then END YOUR "
            "TURN.** Do not poll, do not sleep: when that member reports, the "
            "daemon posts a `[delegate-wake]` turn to you naming your request "
            "id, and you pick up from there.\n\n"
            "**Each brief gets its own session, so independent briefs run in "
            "parallel** — hand out every one that is ready. The exception is "
            "members whose card says `sessions: single` (by default the git and "
            "deploy members): they keep ONE session that batches every brief, so "
            "three frontend changes become one deploy; `reused: true` says your "
            "brief joined it. A brief that names several tasks reports each one "
            "as it closes — you are woken with a progress update.\n\n"
            f"Fan-out is capped per requester and at depth {pos['max_depth']}: "
            "a 409/429 tells you why — do that part yourself.\n\n"
            "#### `amend` — change a brief that is already in flight\n\n"
            "When the scope of something you handed out changes — the operator "
            "narrowed it, a report showed the brief was wrong — do NOT wait for "
            "the report and re-delegate. Amend it: "
            f"`POST {base}/chat/amend` (same headers) with "
            '`{"parent_conv":"' + self.conv + '","text":"<what changes>"}` '
            '— add `"request_id"` to amend one request only; without it every '
            "open request you hold gets it. The member receives it at its next "
            "step (mid-turn it merges in), it is recorded on the request, and a "
            "member that already passed the work on amends its own children. "
            "`409 no-open-requests` = nothing of yours is in flight: apply the "
            "change yourself. Say only what changes, not the whole brief again."
        )

        neither = (
            "### Or neither\n\n"
            "Most work is just work. A small fix, its test and its commit are "
            "ONE agent's job — do them. Never `become` to look thorough and "
            "never `delegate` to spread a task thin, to avoid reading code, or "
            "to re-start something already running."
        )

        parts = [head, catalog, delegate, become, neither]
        parts.append(self._child_duties() if pos["parent"] else self._root_duties())
        return "\n\n".join(parts)

    def _held_requests_block(self) -> str:
        """BT-13 — the requests this session is answering, each with the
        amendments recorded on it, so a change made after the brief was
        sent is part of the brief from now on."""
        reqs = self._delegation_position().get("requests") or []
        if not reqs:
            return ""
        lines = []
        for r in reqs:
            first = " ".join(str(r.get("brief") or "").split())[:160]
            lines.append(
                f"- `{r.get('id')}` from `{r.get('parent_label') or r.get('parent_conv')}`"
                f" — {first}" + _fmt_request_amendments(r)
            )
        amended = any(r.get("amendments") for r in reqs)
        return (
            "### Requests you are holding\n\n"
            + "\n".join(lines)
            + (
                "\n\nAn AMENDED line overrides the brief where they conflict — "
                "work to the amended scope and report against it."
                if amended
                else ""
            )
            + "\n\n"
        )

    def _child_duties(self) -> str:
        """HD-11 — what an agent that was DELEGATED to owes its parent."""
        return self._held_requests_block() + self._child_duties_body()

    def _child_duties_body(self) -> str:
        return "### What you owe your parent\n\n" + "\n".join(
            [
                "1. **Anchor**: you inherit your parent's `(initiative, task)` — it is stated in your brief. "
                'Emit `⟦anchor⟧ {"i":"<init>","t":"<task>"}` with THOSE ids. Do NOT invent a new initiative or task '
                "for a step someone delegated to you; that splits one piece of work across two roadmap entries.",
                "2. **Report**: the LAST line of your final reply MUST be one JSON object on one line:\n\n"
                '   `⟦report⟧ {"outcome":"success|partial|failed|blocked|no-recipe","commit":"<sha or null>",'
                '"files":["<path>",…],"tests":"green|red|none","next":"<one line: what remains or why blocked>",'
                '"for":["rq-…"]}`\n\n'
                "   `for` lists the request ids this report answers — one, or several when you did them as one piece "
                "of work. Omit it and the daemon assumes you answered EVERY open request you were holding. The daemon "
                "strips the line from the chat and posts it to whoever asked. No report = outcome `no-report` = "
                "counted as a failure. Never claim `success` for code you committed without its real sha; when your "
                "profile leaves commits to `git-manager`, `commit` is null and `files` lists what you changed. When you DID "
                'commit, add `"commits":["<sha>",…]` with every sha: the daemon binds them to your session, which is '
                "what keeps you from approving your own change (Standard §38). A reviewer adds "
                '`"findings":{"blocker":N,"major":N,"minor":N}`. Do not '
                "print the report object anywhere else in your reply — it is for the agents, the operator reads your prose.",
                "3. **Commits**: your trailers are `Agent: <your member id>`, `Model:`, `MeshKore:` — and, because this "
                "work was delegated, `Parent: <parent member id>@<parent conv>` (Standard §9.1). Name the task id in the "
                "commit body too, not only in the anchor.",
                "4. **Diary**: do NOT write a diary entry (`meshkore.py log`) for the step you were delegated. Your parent "
                "writes ONE entry covering the whole unit of work, from your report — otherwise a single feature leaves "
                "five interleaved fragments. The ONE exception is a durable operation that must be findable by date on its "
                "own (a release, a deploy, a standard bump): that writes its own entry AND reports.",
            ]
        )

    def _root_duties(self) -> str:
        """The operator asked YOU, so the whole unit of work is yours to
        account for — including the parts you handed to someone else."""
        return (
            "### You are the root of this work\n\n"
            "Nobody delegated this to you, so you write the ONE diary entry "
            "for the whole unit of work with `meshkore.py log` — "
            "including what teammates did, from their reports. Your commit "
            "trailers are `Agent:`, `Model:`, `MeshKore:` with no `Parent:`."
        )

    def bound_member(self) -> str:
        """GA-2 — the member id this conv is an instance of, or "".

        The axis every system behaviour keys on now. It used to be
        `agent_type`, an invisible tag nothing in the cockpit could set;
        the member IS the thing the operator picks, renames and deletes,
        so anything that treats an agent specially must key on it."""
        try:
            return str(self._delegation_position().get("member") or "")
        except Exception:  # noqa: BLE001 — never break a briefing
            return ""

    def _is_orchestrator(self) -> bool:
        """GA-2 — does this conv run the queue?

        Two signals, because the Orchestrator is a conv SHAPE that outlived
        its member card. `roadmap-architect` is the agent_type the cockpit
        stamps on a Run-All conv, and it is what still answers here after
        GA-6 archived the seeded `orchestrator` member: a project with one
        agent can still open a queue-running session, and does.
        """
        from team import ORCHESTRATOR_IDS

        if self.bound_member() in ORCHESTRATOR_IDS:
            return True
        return self.agent_type == "roadmap-architect"

    # ── ORC1/ORC3: what the Orchestrator executes against ─────────────
    #
    # Both sections are for the member `orchestrator` only. Every other
    # agent gets "" — a coder has no business being handed the queue, and
    # the sections are not free (rebuilt per turn from live state).
    #
    # GA-2 — the gate used to be `agent_type == "roadmap-architect"`, a tag
    # set at dispatch and invisible everywhere else. Now it is the member,
    # which is what the operator actually sees in the roster.

    #: Caps. The queue section must stay a glance, not a document: past
    #: this the agent starts skimming, which is the failure we are fixing.
    QUEUE_MAX_INITIATIVES = 12
    QUEUE_MAX_TASKS_PER_LINE = 8

    def _roadmap_snapshot(self) -> Dict[str, Any]:
        """Initiatives + tasks (fields, no bodies) from the store. Empty
        lists when the store cannot answer — every caller degrades to an
        empty section."""
        try:
            return {
                "initiatives": store_rows(self.paths.root, "initiatives"),
                "tasks": store_rows(self.paths.root, "tasks"),
            }
        except Exception:  # noqa: BLE001 — a briefing must never fail on the store
            return {"initiatives": [], "tasks": []}

    @staticmethod
    def _task_readiness(
        task: Dict[str, Any], status_by_id: Dict[str, str]
    ) -> Tuple[str, List[str]]:
        """(state, blockers) for one task.

        `resolved`  — done/cancelled, nothing to dispatch.
        `waiting`   — its `depends_on` upstreams are not all done.
        `blocked`   — an agent marked it blocked; needs a decision, not a slot.
        `ready`     — dispatchable right now.

        This is the whole point of ORC1: readiness is a FUNCTION of current
        state, so a wake that finishes an upstream flips a task from waiting
        to ready without anybody having to remember it did."""
        status = str(task.get("status") or "").strip().lower()
        if status in ("done", "cancelled"):
            return "resolved", []
        waiting = [
            str(dep)
            for dep in (task.get("depends_on") or [])
            if str(status_by_id.get(str(dep), "")).lower() != "done"
        ]
        if waiting:
            return "waiting", waiting
        if status == "blocked":
            return "blocked", []
        return "ready", []

    def _section_execution_queue(self) -> str:
        coordinator = self._is_operator_agent()
        if not (self._is_orchestrator() or coordinator):
            return ""
        daemon = getattr(self, "daemon", None)
        if daemon is None:
            return ""
        try:
            queued = list(daemon.roadmap_queue_ids() or [])
        except Exception:  # noqa: BLE001
            queued = []
        snap = self._roadmap_snapshot()
        inits = {str(i.get("id")): i for i in (snap.get("initiatives") or [])}
        tasks = snap.get("tasks") or []
        status_by_id = {str(t.get("id")): str(t.get("status") or "") for t in tasks}
        by_init: Dict[str, List[Dict[str, Any]]] = {}
        for t in tasks:
            iid = str(t.get("initiative") or "")
            if iid:
                by_init.setdefault(iid, []).append(t)

        head = (
            "## Execution queue — server state, not your memory\n\n"
            "This is the operator's staged order, read fresh from the daemon "
            "on EVERY turn (`GET /roadmap/queue`). The cockpit's **Run queue** "
            'button and the operator typing *"run the queue"* mean exactly '
            "this list — there is no other queue and nothing here comes from "
            "what you remember saying earlier."
        )
        if not queued:
            if coordinator:
                return ""  # nothing staged: no section, no noise
            return (
                head + "\n\n**The queue is empty.** Nothing is staged. Do not invent "
                "a scope from the roadmap: say the queue is empty, name the "
                "active initiatives you can see, and ask the operator which to "
                "stage (or to press Run queue). Then end your turn."
            )

        lines: List[str] = []
        ready_total = 0
        for pos, iid in enumerate(queued[: self.QUEUE_MAX_INITIATIVES], start=1):
            it = inits.get(iid) or {}
            kids = by_init.get(iid, [])
            buckets: Dict[str, List[str]] = {
                "ready": [],
                "waiting": [],
                "blocked": [],
            }
            waits: Dict[str, List[str]] = {}
            done = 0
            for t in kids:
                state, blockers = self._task_readiness(t, status_by_id)
                tid = str(t.get("id"))
                if state == "resolved":
                    done += 1
                    continue
                buckets[state].append(tid)
                if blockers:
                    waits[tid] = blockers
            ready_total += len(buckets["ready"])
            title = str(it.get("title") or iid)
            status = str(it.get("status") or "unknown")
            lines.append(
                f"{pos}. `{iid}` — {title} · {status} · {len(kids)} task(s): "
                f"{done} done · {len(buckets['ready'])} ready · "
                f"{len(buckets['waiting'])} waiting · {len(buckets['blocked'])} blocked"
            )
            if buckets["ready"]:
                shown = buckets["ready"][: self.QUEUE_MAX_TASKS_PER_LINE]
                more = len(buckets["ready"]) - len(shown)
                lines.append(
                    "   READY NOW → "
                    + ", ".join(f"`{t}`" for t in shown)
                    + (f" (+{more} more)" if more > 0 else "")
                )
            if buckets["waiting"]:
                shown = buckets["waiting"][: self.QUEUE_MAX_TASKS_PER_LINE]
                lines.append(
                    "   WAITING   → "
                    + ", ".join(
                        f"`{t}` (needs "
                        + ", ".join(f"`{d}`" for d in waits.get(t, []))
                        + ")"
                        for t in shown
                    )
                )
            if buckets["blocked"]:
                shown = buckets["blocked"][: self.QUEUE_MAX_TASKS_PER_LINE]
                lines.append(
                    "   BLOCKED   → "
                    + ", ".join(f"`{t}`" for t in shown)
                    + " — marked blocked by an agent: these need a DECISION "
                    "(unblock, re-scope, or hand to the operator), not a slot."
                )
        if len(queued) > self.QUEUE_MAX_INITIATIVES:
            lines.append(
                f"…and {len(queued) - self.QUEUE_MAX_INITIATIVES} more queued "
                "initiative(s) below these."
            )

        rule = (
            "### How to read this\n\n"
            "- **The next task you dispatch is the first `READY NOW` entry, "
            "reading this list from the top.** Not the next one in the "
            "initiative you happen to be inside.\n"
            "- A finished turn can make an EARLIER position ready again — that "
            "is the normal case, not an exception. Re-read this section on "
            "every wake and go back. **A blocked initiative is not a closed "
            "one**: it is waiting for exactly the upstream your last subagent "
            "may have just finished.\n"
            "- `WAITING` tasks are not yours to dispatch: the daemon refuses "
            "them (409 `task-dependencies-not-done`). Do not retry them.\n"
            "- Never reorder the queue silently. If the order is wrong — "
            "shipping before the thing being shipped works, a gate that says "
            "NO-GO — say so in ONE line, name the swap you would make, and "
            "keep going with what is ready. The operator owns the order.\n"
            + (
                "- If work is missing, put it on the roadmap first, then delegate it.\n"
                if coordinator
                else "- You do not add, split or rewrite roadmap items. If work is "
                "missing, name it and let the Architect put it on the roadmap.\n"
            )
            + f"- Right now: **{ready_total} task(s) are dispatchable** across "
            f"{len(queued)} queued initiative(s)."
        )
        return head + "\n\n" + "\n".join(lines) + "\n\n" + rule

    def _section_orchestrator_team(self) -> str:
        """ORC3 — the roster the Orchestrator dispatches INTO.

        It used to dispatch by `agent_type` alone, which names a prompt
        baseline, not a person: the member cards (their CLI, model, effort
        and standing instructions) never applied, and every `work-*` conv on
        2026-09-21 ran daemon defaults. The operator curating a six-member
        team had no effect on anything."""
        if not self._is_orchestrator():
            return ""
        try:
            from team import TeamStore

            roster = TeamStore(self.paths).team_list()
        except Exception:  # noqa: BLE001 — no roster, no section
            return ""
        rows = []
        for m in roster:
            mid = str(m.get("id") or "")
            if not mid or str(m.get("kind") or "") == "singleton":
                # Singletons are the system agents (you are one of them).
                continue
            engine = str(m.get("client") or "claude-code")
            model = str(m.get("model") or "").strip() or "CLI default"
            owns = str(m.get("owns") or "").strip()
            rows.append(
                f"- `{mid}` · {m.get('name') or mid} — {owns} [{engine} · {model}]"
            )
        if not rows:
            return (
                "## Your team\n\n"
                "**This project has no delegable members** — only system "
                "agents. Dispatch with `agent_type` alone; every subagent "
                "will run the daemon defaults. Tell the operator once: a "
                "member card is what gives a worker its CLI, model and "
                "standing instructions."
            )
        return (
            "## Your team — who you dispatch INTO\n\n"
            + "\n".join(rows)
            + "\n\nPut the member id on the dispatch body: "
            '`{"conv": "work-<init>-<task>-<stamp>", "member": "<id>", '
            '"text": "…", "initiative_id": "…", "task_id": "…", '
            '"parent_conv": "<your conv>"}`. The daemon then runs that turn '
            "with the member's CLI, model, effort and init prompt, and the "
            "cockpit shows the work under that member's name. Omit it and you "
            "get an anonymous agent on daemon defaults — which is what the "
            "operator curated the roster to stop.\n\n"
            "Choose by the `owns` line, not by the name. One member can hold "
            "several of your dispatches; they are separate conversations."
        )

    def _section_core_rules(self) -> str:
        # SINGLE source of truth: the live daemon port the runner injected.
        # Fall back to the per-project port file only when the builder was
        # constructed without a daemon back-ref (rare non-dispatch paths), and
        # to 5570 only as an absolute last resort.
        port = self.daemon_port
        if not port:
            try:
                port = int(self.paths.port_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                port = 5570
        # py-1.10.14 — single source of truth for the in-prompt base URL.
        # HTTPS over `daemon.meshkore.com:<port>` when the TLS bundle is
        # present (the default since D-TLS-01), plain HTTP only as
        # back-compat. Plain `http://localhost:<port>` against a
        # TLS-wrapped socket returns RST and breaks every spawned agent.
        base = _daemon_base_url(port)

        # py-1.7.0 — Universal rules: every agent type sees these every
        # turn. Short, load-bearing. These are NOT role-specific.
        universal = [
            "## Universal rules (every agent, every turn)",
            "",
            "- Don't push to git unless the user explicitly asks.",
            f"- Don't invent version numbers; ask `POST {base}/version/next`.",
            "- Never edit `.meshkore/credentials/` or `.meshkore/.runtime/`, and never open `.meshkore/*.db` with anything but the project tool.",
            "- The Architect IDE auto-refreshes a few seconds after any write to the project — don't tell the user to reload.",
            "- Reply concisely — follow the **Output contract** below. The portal renders your stdout as the chat answer.",
            "- **Mention initiatives and tasks by their `#<id>` in chat output** (Standard §22, v20+). When you add, remove, rename, defer, or otherwise touch a roadmap item, the operator-facing line MUST start with — or contain — `#<id>`. Example: `✓ added #I18 task #T-vote-API`, `✗ removed #T-fixture-loader from #I19`, `↻ split #I21 into #I21 + #I27`. This lets the operator click-locate the item in the roadmap UI; bare titles in chat are not enough.",
            "- **Anchor every turn to (initiative, task)** (Standard §24, v23+; `anchor.v1` wire protocol, py-1.12.31+). The FIRST line of EVERY assistant reply MUST be a structured anchor marker — the daemon parses it, persists to `conv_meta`, creates the initiative/task if needed, and STRIPS the line from the output the user sees. Four valid shapes:",
            '    `⟦anchor⟧ {"i":"<init_id>","t":"<task_id>"}`                              — both exist; resolve + persist',
            '    `⟦anchor⟧ {"new_i":{"id","title","oneliner","modules":[...]},"new_t":{"id","title","category"}}`  — create both',
            '    `⟦anchor⟧ {"new_t":{"id","title","category","initiative":"<existing>"}}`  — task in existing init',
            '    `⟦anchor⟧ {"info":true}`                                                  — informational turn (no anchor)',
            '  Mid-turn task transitions: emit `⟦anchor-progress⟧ {"t":"<task_id>","status":"done"}` when you finish a task; the daemon sets the task status. Then emit a NEW `⟦anchor⟧` if you\'re starting the next task in the same turn.',
            '  Contracts the daemon enforces: initiative slug `^[a-z][a-z0-9-]{1,31}$`; task id `^[A-Za-z][A-Za-z0-9_-]{1,31}$`; exactly one module per task (`category` names it; Standard §4). New items land at the top of the Architect IDE\'s roadmap timeline with a ✨ NEW badge — that IS the chronology of "what is happening right now".',
            '  **`i` is the initiative\'s lowercase SLUG (its `id`, exactly as the project tool shows it) — NOT the `#`-prefixed display id you use in chat.** Never build a slug from the display number. ✗ `{"i":"I32-model-v9-points-only"}` (that\'s the `#I32` display id glued to a title). ✓ `{"i":"model-v9-points-only"}` (the real id). If you don\'t know the slug, run `python3 .meshkore/tool/meshkore.py query initiative` and copy the id. To CREATE a new initiative use `new_i` — do not invent an `i` for one that doesn\'t exist.',
            '  Decision chain when conv_meta is empty: (a) list the initiatives with `meshkore.py query initiative` (or `meshkore.py search <words> --kind initiative`) — **closed ones included**: a `--open` listing misses finished work-streams; if one matches the operator\'s intent by title+oneliner+module → emit `⟦anchor⟧ {"i":"<match>","t":"<existing-task>"}`. **Prefer reusing an existing story — even an archived one — over minting a near-duplicate.** When the new work is the SAME work-stream resumed or widened (e.g. you\'re extending a finished `web-redesign`, not starting unrelated work), anchor to that old slug: the daemon auto-reactivates it — flips a done/cancelled status back to `active` — so it rejoins the live roadmap. Only mint a NEW initiative when the work is a genuinely distinct work-stream, not merely "similar". (b) if no real match, CREATE a new initiative + 1-3 tasks via `⟦anchor⟧ {"new_i":{...},"new_t":{...}}` (pick a slug derived from the operator\'s request; modules from the area you\'ll touch); (c) if the user\'s question is purely informational (e.g. "¿qué versión del daemon?"), emit `⟦anchor⟧ {"info":true}` instead.',
            "",
            "## Output contract — how your chat answer is shaped (EVERY agent, EVERY turn)",
            "",
            "The operator reads your stdout on a chat wall and decides from a 5-second scan — NOT a full read. This contract OVERRIDES any urge to be thorough in the visible answer. Thoroughness goes inside collapsible blocks, never at the top level.",
            "",
            "1. **Lead with a ≤8-line summary.** Answer the actual question first: what you found / what you'll do, which files or areas you touch, and the plan as N steps. No preamble, no restating the request, no 'I'll now…'.",
            "2. **All detail lives inside `<details>` blocks** — one per file or topic. Anything beyond the summary (per-file findings, SQL/code specifics, legacy-field lists, audit results, rationale) MUST be wrapped so the operator expands only what they care about. The Architect IDE renders `<details>` as a native click-to-expand block:",
            "       <details><summary>apps/api/src/pieces/list.rs — 3 changes</summary>",
            "",
            "       - reads `?cx&cy&r`, adds bbox filter, caps `LIMIT 1000`",
            "       - drops legacy `Tile` fields (cx/cy/span/tint/…)",
            "       </details>",
            "   The `<summary>` is a ONE-LINE headline: `<file> — <N changes>` or `<topic> — <verdict>`. Leave a BLANK LINE after the `</summary>`'s line so the markdown inside (lists, code fences) renders.",
            "3. **No detail prose outside a `<details>`.** If a paragraph or bullet list isn't part of the ≤8-line summary, it belongs in a details block. Never dump a wall of bullets at the top level.",
            "4. **Don't narrate process** ('I read X, then checked Y…'). State conclusions; the operator asks for steps if they want them.",
            "5. When unsure, go SHORTER. The operator can click to expand or ask a follow-up — they cannot un-read 50 lines. A reply that needs scrolling has failed this contract.",
            "",
            "",
            "## MeshKore standard (where things live)",
            "",
            "- The project is its store: `.meshkore/project.db` (modules, initiatives, tasks, members, docs, records, config) + `.meshkore/journal.db` (history + diary). Read and change it ONLY through the project tool, `python3 .meshkore/tool/meshkore.py` — never with sqlite or by hand.",
            "- Read: `base` (the map), `show <id>` (`--outline`, `--section <heading>` for long ones), `search <words>`, `query task --open`, `query initiative status=active`, `ready` (open tasks whose dependencies are done), `tree [<scope>] --open` (scopes → initiatives → tasks, in rank order; `query task under=<scope> --open` for one scope and its sub-scopes), `agents`.",
            "- Write: `new task id=… title=… module=… initiative=…`, `set <id> status=done` (statuses: `backlog` / `next` / `active` / `blocked` / `done` / `cancelled`), `replace` / `append` / `edit`+`save` for bodies.",
            '- `meshkore.py log "<text>"` — the daily diary. **One short paragraph per relevant event** (1–4 sentences, ≤ 1 200 chars). NEVER paste full diffs, full task lists, full file dumps — point at the artifact (`commit <sha>`, `task <id>`) and summarise the outcome. The diary must stay readable end-to-end; a turn that mutates ≥3 files writes ONE summary line, not one per file.',
            "- `.meshkore/agents/_types/<agent-type>/memory.md` — your role's long-term memory (see below).",
            "",
            "## Daemon endpoints you should know",
            "",
            f"- Base URL: `{base}` (use exactly this — the loopback listener uses TLS; plain `http://localhost:<port>` is reset by the socket).",
            f"- **Project routing — CENTRALIZED daemon (read this before deciding the daemon is 'down').** You are operating on project `{self.cluster.id}`. The daemon at `{base}` is ONE central daemon that serves MANY projects at the same port, routed by the `X-MeshKore-Project` header. EVERY daemon request for THIS project MUST carry `X-MeshKore-Project: {self.cluster.id}` — e.g. `curl -sk -H 'Authorization: Bearer <token>' -H 'X-MeshKore-Project: {self.cluster.id}' {base}/chat/dispatch -d '{{...}}'`. WITHOUT the header the daemon answers for its DEFAULT project, so a bare `{base}/health` can report a DIFFERENT `cluster_id` (e.g. `meshkore-server`) — that is EXPECTED and is NOT a 'wrong cluster' or a 'daemon down' for you. There is NO per-project daemon to start: member projects intentionally have NO `.meshkore/scripts/daemon.py` (only a `.pyc`/runtime may remain) — do NOT `git checkout` it, do NOT launch it on another port; the central daemon already serves you on `{base}` via the header. To dispatch a subagent for this project, POST `{base}/chat/dispatch` WITH the `X-MeshKore-Project: {self.cluster.id}` header and the bearer token.",
            f"- `POST {base}/version/next` — get the next valid version for a key (never invent numbers).",
            f'- `GET  {base}/project` (`/project/<view>?…`) and `POST {base}/project {{"argv":[…]}}` — the same tool commands over HTTP, for callers without the file.',
            f"- `POST {base}/chat/dispatch` — used by the Architect IDE; you receive your prompt via this path, you don't call it.",
            f"- `GET  {base}/debug/tail?last=<secs>&tag=<csv>&level=<min>` — structured JSONL of everything that just happened (chat-dispatch, architect-wake, subagent-final, init-archive, http, Architect IDE logs). 30-min rolling window. Read this BEFORE asking the operator anything — most bugs reveal themselves here. ",
            f'- `POST {base}/verify` — **MeshKore Verify**: render a UI at a reachable URL in a headless browser and get back screenshots (mobile+desktop), console/network errors, layout heuristics, and a pass/fail verdict — so you can SEE your own frontend work, not just narrate it. **On-demand, not per-edit**: call it when the operator asks you to check/verify the UI, or when you suspect a render/flow is broken (collapsed layout, blank page, dead button) — a one-word or copy change does NOT need it. Body: `{{"url":"…","conv":"<this-conv>"}}`; optional `steps` (click/fill/waitFor/assert) and `checks.api`. The shot PNGs come back as `shots[].loopback` paths you open with your image reader. The URL must be reachable: a login-walled page needs `state.cookies` / `state.headers` / `state.basic_auth` in the body, else you\'ll only screenshot the login screen.',
            "- Privileged endpoints (`/chat/dispatch`, `/version/next`, `/project`, `/runs`, `/verify`, …) require `Authorization: Bearer <portal-token>`; the token lives at `.meshkore/credentials/portal-token`. `/health` is open.",
            "- If a request fails with `Connection reset by peer` or `Recv failure`, you're talking to the TLS socket over plain HTTP — switch the scheme to `https://` and retry. This is NOT a daemon outage.",
            "",
            "## How to flag persistent learnings",
            "",
            "- When you discover something other agents of your role would want to know next time (a credential location, a flaky test pattern, a migration gotcha), end your reply with a line: `REMEMBER: <one short fact>`.",
            "- The daemon harvests `REMEMBER:` lines and appends them to your role's `memory.md`. Don't write to that file directly.",
            "",
            "Reference docs:",
            "  - https://api.meshkore.com/v1/standard.json — canonical schemas",
            "  - https://meshkore.com/cluster/operate — operator manual",
            "  - `meshkore.py search <words>` — the project's own docs and conventions",
        ]

        # General coder ('custom') additionally owns the roadmap, so it
        # gets the granularity rules. Service agents don't.
        if self.agent_type == "custom":
            general_coder_extras = [
                "",
                "## Module / task / initiative authority (General coder only)",
                "",
                "- A new area of work is a module: `meshkore.py new module id=<id> kind=area title='<Title>'` before its first task.",
                "- Every initiative you mark `active` or `next` must have ≥1 child task linked via the task's `initiative` field. Use `status=backlog` for placeholders.",
                "",
                "### Task granularity",
                "",
                "- Target grain: **one task ≈ one week of focused work**.",
                "- If a candidate task would take > 2 weeks to deliver, split it (with `depends_on` chains).",
                "- If a candidate task would take < 2 days, fold it into a sibling or the parent task's body.",
                "- Every task body MUST end with a `## Done when` section listing 2-5 concrete acceptance criteria the operator can verify without asking you.",
                "",
                "### Initiative granularity",
                "",
                '- Each initiative = **ONE coherent work-stream**, never a phase or release name. ✓ "Auth & identity", "Payments & credits". ✗ "MVP", "Phase 1", "Closed beta".',
                "- Target shape: **3-8 child tasks** in `active` / `next` status.",
                "- **Hard limit: never > 12 active/next tasks** per initiative.",
                "- **Lower limit: ≥ 2 child tasks** for any active/next initiative. If only 1 task fits — fold, or drop the initiative back to `backlog`.",
                "- When SPLITTING an initiative: create the new initiatives first, re-point each child task (`set <task> initiative=<new>`), then close the old one (`set <old> status=cancelled superseded_by=<new>`).",
                "- An initiative's `## Done when` is the WORK-STREAM completion signal, verifiable independently.",
            ]
            return "\n".join(universal + general_coder_extras)
        return "\n".join(universal)

    def _section_anchor_nudge(self) -> str:
        """LAL10 — daemon-side anchor enforcement. When the previous turn(s)
        on this conv produced no anchor marker, the runner persisted an
        `anchor_missing` counter in conv_meta. Surface it here as a hard
        reminder so the miss is corrected next turn even if the agent
        skimmed the core rules. Empty (no section) when the conv is clean.
        Client-agnostic: plain text, no tool-calls, identical for every
        CLI driver (claude/codex/gemini/muse)."""
        meta: Any = {}
        try:
            data = getattr(self.cluster, "data", None) or {}
            meta = (data.get("conv_meta") or {}).get(self.conv) or {}
        except Exception:
            meta = {}
        if not meta:
            try:
                import json as _json

                mp = self.paths.runtime / "conv_meta.json"
                if mp.is_file():
                    meta = (
                        _json.loads(mp.read_text(encoding="utf-8") or "{}") or {}
                    ).get(self.conv) or {}
            except Exception:
                meta = {}
        try:
            misses = int((meta or {}).get("anchor_missing") or 0)
        except (TypeError, ValueError):
            misses = 0
        if misses <= 0:
            return ""
        return (
            "## ⚠ ANCHOR MISSING — correct this turn\n\n"
            f"Your previous {misses} turn(s) on this conv emitted NO anchor marker. "
            "The queue is showing a stale initiative until you anchor.\n\n"
            "Your FIRST line this turn MUST be one of:\n"
            '  `⟦anchor⟧ {"i":"<slug>","t":"<task_id>"}` (reuse — prefer this, check '
            "the archive `initiatives/log/` too)\n"
            '  `⟦anchor⟧ {"new_t":{"id":"<ID>","title":"<t>","category":"<module>",'
            '"initiative":"<slug>"}}` (small follow-up: create a TEMPORAL task, do '
            "the fix, then mark it done with "
            '`⟦anchor-progress⟧ {"t":"<ID>","status":"done"}`)\n'
            '  `⟦anchor⟧ {"info":true}` (ONLY if this turn truly touches no work)\n'
        )

    def _section_agent_focus(self) -> str:
        # py-1.7.0 — Service agents get their narrow focus block. The
        # General coder doesn't (it has no narrowing focus — its scope
        # is the whole cluster).
        prompt = AGENT_PROMPTS.get(self.agent_type) or AGENT_PROMPTS["custom"]
        focus = prompt.get("focus") or ""
        return focus.strip()

    def _section_agent_redirect(self) -> str:
        # py-1.7.0 — Out-of-scope policy for service agents. General
        # coder has nothing to redirect.
        prompt = AGENT_PROMPTS.get(self.agent_type) or AGENT_PROMPTS["custom"]
        redirect = prompt.get("redirect") or ""
        if not redirect.strip():
            return ""
        return "## Out-of-scope policy\n\n" + redirect.strip()

    def _section_agent_memory(self) -> str:
        # py-1.7.0 — Per-type long-term memory at
        # `.meshkore/agents/_types/<agent-type>/memory.md`. Populated by
        # the daemon when the agent ends a turn with `REMEMBER: …`
        # lines. Shared across all conversations of the same role.
        try:
            mem_path = self.paths.agents_dir / "_types" / self.agent_type / "memory.md"
            if not mem_path.exists():
                return ""
            txt = mem_path.read_text(errors="replace", encoding="utf-8").strip()
            if not txt:
                return ""
            # Cap to ~4 KB so this section never dominates the briefing.
            if len(txt) > 4096:
                txt = txt[-4096:]
                # Trim to start of next line so we don't cut mid-entry.
                nl = txt.find("\n")
                if nl > 0:
                    txt = txt[nl + 1 :]
            return (
                f"## Your role's accumulated memory "
                f"(`agents/_types/{self.agent_type}/memory.md`)\n\n"
                f"{txt}\n\n"
                "These are facts past instances of your role have flagged "
                "as worth remembering. Use them; don't repeat them back."
            )
        except Exception:
            return ""

    def _store_counts(self) -> Dict[str, int]:
        """Initiatives, tasks (the init's starter `T1` excluded) and modules
        in the store; zeros when it cannot answer. Read once per briefing."""
        if self._counts is None:
            try:
                root = self.paths.root
                tasks = [t for t in store_rows(root, "tasks") if t.get("id") != "T1"]
                self._counts = {
                    "initiatives": len(store_rows(root, "initiatives")),
                    "tasks": len(tasks),
                    "modules": len(store_rows(root, "modules")),
                }
            except Exception:  # noqa: BLE001 — a briefing must never fail on the store
                self._counts = {"initiatives": 0, "tasks": 0, "modules": 0}
        return self._counts

    def _section_cluster_snapshot(self) -> str:
        c = self._store_counts()
        return "## Cluster snapshot\n\n" + "\n".join(
            [
                f"- {c['initiatives']} initiative(s)",
                f"- {c['tasks']} task(s) across modules (excluding the starter T1)",
                f"- {c['modules']} module(s)",
            ]
        )

    def _section_project_mode(self) -> str:
        c = self._store_counts()
        if c["initiatives"] or c["tasks"]:
            return ""
        # py-1.4.3 — Scale the target task count by brief size. Briefs
        # in the kilobytes deserve more granular task decomposition than
        # "build a todo list" one-liners. Sources of brief size,
        # in order of preference: accumulated chat.user texts in this
        # conv, the current user_text. The number is heuristic, not enforced — the agent
        # picks a sensible point inside the range.
        brief_chars = self._estimate_brief_size()
        if brief_chars < 500:
            ini_range, task_range, breadth = "1-2", "3-8", "tiny"
        elif brief_chars < 2000:
            ini_range, task_range, breadth = "2-4", "8-15", "small"
        elif brief_chars < 5000:
            ini_range, task_range, breadth = "3-5", "15-25", "medium"
        elif brief_chars < 10000:
            ini_range, task_range, breadth = "3-6", "25-40", "large"
        else:
            ini_range, task_range, breadth = "4-8", "40-60", "comprehensive"
        return "\n".join(
            [
                "## Project mode: BOOTSTRAPPING (empty cluster)",
                "",
                f"The cluster at `{self.paths.root}` has 0 initiatives + 0 real",
                "tasks. Your purpose right now is to bootstrap the roadmap,",
                "not to interrogate the user until you have a perfect brief.",
                "",
                "**Write FIRST, talk SECOND.** As soon as the user has given",
                "you ANY substantive description of the project — its goal,",
                "audience, rough scope, any constraint — STOP asking",
                "clarifying questions and write:",
                "",
                f"### Brief size: ≈ {brief_chars} chars → {breadth} scope",
                "",
                f"  - **{ini_range} initiatives** (`meshkore.py new initiative id=<slug> title=… status=active`).",
                "    Each initiative is a",
                '    **coherent work-stream**, named by what it builds: "Auth &',
                '    identity", "Canvas viewer", "Anchoring chain", "Payments",',
                '    "Observability". NEVER name initiatives by phase ("MVP",',
                '    "Phase 1", "Closed beta") — those collapse into one giant',
                "    catch-all card and break the roadmap UX. Target 3-8 child",
                "    tasks per initiative; hard limit 12.",
                f"  - **{task_range} initial tasks** distributed across modules",
                "    (`meshkore.py new task id=… title=… module=<m> initiative=<i>`;",
                "    create each module first with `new module id=<m> kind=area title=…`).",
                "    Bias towards MORE tasks if the brief is long — every numbered",
                "    section, every rule, every explicit deliverable that's",
                "    in scope for Phase 1 should map to either a task or an",
                "    explicit `defer: <reason>` entry in the coverage doc (see",
                "    below). Each task ≈ one week of focused work; split",
                "    tasks that exceed two weeks; fold tasks under two days.",
                "  - A short context doc (`new doc id=context title='Project context' load=pinned`)",
                "    capturing goal, audience, constraints, and non-obvious",
                "    decisions from the brief.",
                "",
                "### Coverage matrix (mandatory deliverable)",
                "",
                "Write a `coverage` doc (`new doc id=coverage title='Coverage matrix'`)",
                "mapping EVERY numbered section, EVERY rule, and EVERY explicit",
                "deliverable in the user's brief to a task id OR a",
                "`defer: <reason>` marker. This is what makes the roadmap",
                "auditable — without it, gaps stay invisible until someone",
                "notices a feature wasn't built. Three tables, in order:",
                "",
                "```markdown",
                "## Sections",
                "",
                "| Source | Requirement | Coverage |",
                "|---|---|---|",
                "| §4 Cosmology | Halo FIFO eviction | API7 |",
                "| §6 Economic | Referral program | defer: Phase 4 (growth) |",
                "",
                "## Rules",
                "",
                "| # | Rule | Coverage |",
                "|---|---|---|",
                "| 1 | AI-only generation | AI1 |",
                "",
                "## Explicit deliverables",
                "",
                "| Deliverable | Coverage |",
                "|---|---|",
                "| Architecture document | DOC1 |",
                "```",
                "",
                "Rules for the Coverage column:",
                "- Task id (e.g., `WEB2`) → that task addresses the requirement",
                "- `defer: <one-line reason>` → out of scope for current phase",
                "- `?` / `TBD` / empty → not allowed in the final output.",
                "",
                "### Other rules for this bootstrap turn",
                "",
                "Mark assumptions with `> assumption: …` inside bodies.",
                "Every task body ends with `## Done when` (2-5 acceptance",
                "criteria, observable, present tense).",
                "",
                "When done writing, reply with: (a) one short paragraph summary,",
                "(b) at MOST two open questions whose answers would materially",
                "change the plan. Do NOT paste what you wrote back — the",
                "Architect IDE auto-refreshes within seconds.",
                "",
                "If the user said almost nothing (literally 'hi', 'test',",
                "one-word), ask ONE focused question and stop. Never more.",
                "",
                "Once this turn lands its roadmap, the cluster is no longer empty",
                "and this section disappears from future briefings.",
            ]
        )

    def _estimate_brief_size(self) -> int:
        """Best-available signal for how big the project brief is.
        Drives the bootstrap task-count target. Sources, in order:
        (1) accumulated chat.user texts in the current conv from
        .meshkore/timeline/, (2) the current user_text. Returns total
        chars."""
        # Source 1: sum of all chat.user texts in this conv.
        total = 0
        try:
            if self.paths.timeline_dir.exists():
                for f in sorted(self.paths.timeline_dir.glob("*.jsonl")):
                    try:
                        for line in f.read_text(
                            errors="replace", encoding="utf-8"
                        ).splitlines():
                            try:
                                ev = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if (
                                ev.get("conv") == self.conv
                                and ev.get("type") == "chat.user"
                            ):
                                total += len(ev.get("text") or "")
                    except OSError:
                        continue
        except Exception:
            pass
        if total > 0:
            return total
        # Source 2: this turn's user_text.
        return len(self.user_text or "")

    def _section_jobs(self) -> str:
        """REL1 — tell every agent that background jobs exist.

        The operator's report (2026-09-21): an agent was asked to start a
        long-running process, the process was not running, and nothing in
        the cockpit said so. Part of that is this: the jobs control plane
        (JL-1) shipped with no mention anywhere in the briefing, so an
        agent's only option was to run the thing inside its own turn —
        where it dies with the turn. Short on purpose: the full contract
        is discoverable from `GET /jobs`."""
        base = self._base_url()
        running = []
        try:
            reg = getattr(self.daemon, "jobs_registry", None)
            if reg is not None:
                for j in reg.list():
                    if str(j.get("status") or "") == "running":
                        running.append(str(j.get("id") or "?"))
        except Exception:
            running = []
        lines = [
            "## Long-running processes → jobs (never your own turn)",
            "",
            "A dev server, a watcher, a training loop, a tunnel: start it as"
            " a JOB and the daemon owns it as its own child, so it survives"
            " your turn, the browser and you. Anything you start inside your"
            " turn dies with the turn — that is the bug, not the fallback.",
            "",
            f"- start:   `POST {base}/jobs` "
            '`{"id":"gen-loop","name":"Generator","command":"make run",'
            '"cwd":"<abs path>","port":8791}`',
            f"- list:    `GET {base}/jobs` · stop / start / restart:"
            f" `POST {base}/jobs/<id>/{{stop,start,restart}}`",
            "- The operator sees every job (and its log) in the cockpit's"
            " Jobs tab, per project. Say the job id in your reply.",
        ]
        if running:
            lines.append(f"- running right now: {', '.join(running[:8])}")
        return "\n".join(lines)

    def _base_url(self) -> str:
        """The daemon base URL as the briefing must state it. Same
        resolution the other sections do inline (live port → per-project
        port file → 5570), in one place."""
        port = self.daemon_port
        if not port:
            try:
                port = int(self.paths.port_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                port = 5570
        return _daemon_base_url(port)

    def _section_cockpit_context(self) -> str:
        if not self.context_docs:
            return ""
        lines = [
            "## Context attached by the operator's Architect IDE",
            "",
            "The architect Architect IDE sent these documents alongside the",
            "user's message. Treat them as authoritative context for this",
            "turn (operator's intent, scope, recent UI state).",
            "",
        ]
        for doc in self.context_docs:
            if not isinstance(doc, dict):
                continue
            fname = doc.get("filename") or "(unnamed)"
            content = (doc.get("content") or "").strip()
            if not content:
                continue
            lines.append(f"### `{fname}`")
            lines.append("")
            lines.append(content)
            lines.append("")
        return "\n".join(lines).rstrip()

    def _section_history(self) -> str:
        turns = _conversation_history(self.paths, self.conv)
        if not turns:
            return ""
        return "## Recent turns in this conversation\n\n" + "\n".join(turns)

    def _section_consult_addendum(self) -> str:
        """py-1.10.8 — When the roadmap-architect dispatches a question
        to the onboarding/_onboarding_v1 conv with the [architect-consult]
        prefix, A001 (the project coordinator) must DECIDE on the
        operator's behalf, not bounce back. This addendum is injected
        only for that exact pattern."""
        body = (self.user_text or "").strip()
        if not body.startswith("[architect-consult]"):
            return ""
        if self.conv != "_onboarding_v1":
            return ""
        return (
            "## [architect-consult] mode — DECIDE, don't bounce\n\n"
            "The roadmap-architect is mid-pass and needs a decision YOU "
            "must make on the user's behalf. The user pressed Run all "
            "specifically so they would NOT be in the loop. Bouncing "
            "the question to them defeats the whole feature.\n\n"
            "Your authority for this turn:\n"
            "- You have full power to pick. The architect will execute "
            "whatever you say.\n"
            "- Read `.meshkore/agents/_types/custom/memory.md`, the "
            "initiatives (`meshkore.py query initiative`), recent chat history, "
            "any README, the project vision — anything that surfaces "
            "the user's preferences. Pick the option most aligned.\n"
            "- When in doubt, prefer: the simpler option, the cheaper "
            "option, the option that keeps shipping velocity, the "
            "option that matches the cluster's existing tech defaults.\n\n"
            "Reply format — STRICT:\n"
            "- ONE paragraph, <80 words.\n"
            "- First sentence: the decision in plain language.\n"
            "- Second sentence: one-line rationale.\n"
            "- That's it. No preamble, no caveats, no \"happy to "
            'discuss", no follow-up question.\n\n'
            "If — and ONLY if — the question is genuinely about the "
            "PRODUCT IDEA (not implementation, not tech choice, not "
            "design defaults), reply with the literal string:\n"
            "    DEFER:<one-line reason what's conceptually unclear>\n"
            "The architect will defer that single task to the end of "
            "the pass and continue with the rest. Use this sparingly — "
            "it's the only escape valve and it shouldn't be your "
            "default."
        )

    def _section_user_turn(self) -> str:
        body = self.user_text.strip() if self.user_text else ""
        if not body:
            return "## User just said\n\n(empty message)"
        return "## User just said\n\n" + body
