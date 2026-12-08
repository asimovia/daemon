"""coordination.py — extracted from daemon.py (daemon-architecture-v2 Phase 2).

CoordinationMixin: methods moved VERBATIM; Daemon inherits it so every self.*
still resolves on the combined instance -> byte-identical."""

from __future__ import annotations

import re

from typing import Any, Dict, List, Optional, Tuple

from fsatomic import atomic_write_json
from prompts import _agent_type_normalised, _fmt_request_amendments
from utils import _iso_now, _log


#: BT-19 — a task id as briefs write it: `#ONB1`, `DASH3`, `SEL-2`.
_TASK_REF_RE = re.compile(r"#?\b([A-Z]{2,}[A-Z0-9]*-?[0-9]+[a-z]?)\b")


def _brief_first_line(brief: str) -> str:
    """BT-16 — the first non-empty line of a brief, ≤200 chars."""
    for line in str(brief or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= 200 else line[:199] + "…"
    return ""


class CoordinationMixin:
    def _dispatch_mutex_check(
        self,
        *,
        conv: str,
        agent_type: Optional[str],
        parent_conv: Optional[str],
        task_id: Optional[str],
        initiative_id: Optional[str] = None,
        depth: Optional[int] = None,
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """py-1.10.25 — server-side enforcement of dispatch invariants
        the architect prompt claims but the LLM sometimes ignores.
        Returns `None` to allow the dispatch, or `(409, body)` to reject.

        Invariants enforced (both observed broken in initech 2026-05-30):

        1. **Single live roadmap-architect.** At most one
           `roadmap-architect-*` conv may have a live ChatRunner. A
           wake to the SAME conv is allowed (it's just the next turn
           on the existing architect); a dispatch to a DIFFERENT
           `roadmap-architect-*` while one is alive is refused.

        2. **No parallel dispatch on the same (parent_conv, task_id).**
           If the architect already dispatched task `T` and that conv
           is still streaming, a second dispatch on the same (parent,
           task) pair is refused. Prevents two subagents racing on
           the same file commits.

        The architect catches 409s on its bash tool and (per the
        prompt addendum below) should treat them as "wait for the
        wake, don't retry". Cockpit reads the `hint` and surfaces
        a soft notice.
        """
        # py-1.10.26 — Pause check FIRST. If the agent_type is in
        # cool-down because of a recent rate-limit hit, refuse 503
        # with a hint that names the ETA. Architect prompt update
        # below tells it to NOT retry — wait, or switch type.
        # `roadmap-architect` itself is exempted (we don't want to
        # lock the coordinator out of its own conv just because a
        # subagent hit a wall). The architect can still narrate +
        # dispatch other types or different convs.
        norm_target = _agent_type_normalised(agent_type)
        if norm_target != "roadmap-architect":
            pause = self._agent_type_is_paused(norm_target)
            if pause is not None:
                return 503, {
                    "error": "agent-type-paused",
                    "agent_type": norm_target,
                    "reason": pause.get("reason"),
                    "expires_at": pause.get("expires_at"),
                    "expires_epoch": pause.get("expires_epoch"),
                    "hint": (
                        f"Agent type `{norm_target}` is paused until "
                        f"{pause.get('expires_at')} (rate-limit cooldown). "
                        "Wait for the window to reset, switch to a "
                        "different agent_type, or `POST /agent-types/"
                        f"{norm_target}/unpause` to override."
                    ),
                }

        is_architect_target = (agent_type == "roadmap-architect") or conv.startswith(
            "roadmap-architect-"
        )
        live = self.chat_sessions.list_active()

        # Invariant 1: single live roadmap-architect.
        # Match BOTH by slug AND by stored agent_type in conv_meta —
        # the slug is the canonical signal for cockpit-spawned convs
        # but custom-named convs can also carry the agent_type via
        # /chat/dispatch body, and we must catch both.
        if is_architect_target:
            all_meta = self._conv_meta_load()
            others: List[str] = []
            for c in live:
                if c == conv:
                    continue
                slug_arch = c.startswith("roadmap-architect-")
                meta_arch = (
                    _agent_type_normalised((all_meta.get(c) or {}).get("agent_type"))
                    == "roadmap-architect"
                )
                if slug_arch or meta_arch:
                    others.append(c)
            if others:
                return 409, {
                    "error": "roadmap-architect-already-live",
                    "hint": (
                        "Another roadmap-architect conv is already running. "
                        "Stop it first (POST /chat/cancel) before spawning a new one."
                    ),
                    "existing_convs": others,
                    "requested_conv": conv,
                }

        # Invariants 2 + 3 both need the conv_meta sidecar.
        if parent_conv:
            all_meta = self._conv_meta_load()

            # HD-1 (hierarchical-delegation) — tree guards. These are what
            # make "any agent may delegate" safe to switch on: the wake hook
            # used to be roadmap-architect-only precisely because nothing
            # here stopped a custom conv from delegating to itself, or a
            # chain from growing without bound. All three are cheap sidecar
            # reads; all three refuse with a hint the agent can act on.
            tree_err = self._delegation_tree_check(
                conv=conv,
                parent_conv=parent_conv,
                depth=depth,
                live=live,
                all_meta=all_meta,
            )
            if tree_err is not None:
                return tree_err

            # Invariant 2: no parallel dispatch on same (parent_conv, task_id).
            # Only meaningful when both parent_conv and task_id are set —
            # i.e., the architect dispatching a subagent.
            if task_id:
                for live_conv in live:
                    if live_conv == conv:
                        continue
                    m = all_meta.get(live_conv) or {}
                    if (
                        m.get("parent_conv") == parent_conv
                        and m.get("task_id") == task_id
                    ):
                        return 409, {
                            "error": "task-already-dispatched",
                            "hint": (
                                f"Task `{task_id}` (parent `{parent_conv}`) "
                                f"already has a live dispatch: `{live_conv}`. "
                                "Wait for the [architect-wake] on its final; "
                                "do not retry while it's still running."
                            ),
                            "existing_conv": live_conv,
                            "parent_conv": parent_conv,
                            "task_id": task_id,
                        }

            # Invariant 3 (py-1.10.28): single initiative in-flight per
            # architect. Operator's product decision (2026-05-31): "una
            # iniciativa a la vez, tareas en paralelo DENTRO pero no
            # mezclando entre iniciativas". The architect is allowed
            # to dispatch parallel tasks within initiative I, but
            # cannot start I+1 while ANY task on I still has a live
            # subagent. The 409 hint names the live initiative(s) so
            # the architect knows what it's waiting on. Linear-roadmap
            # mode prevents half-finished initiatives + reduces quota
            # burn on speculative parallel work.
            if initiative_id:
                live_initiatives: set = set()
                for live_conv in live:
                    if live_conv == conv:
                        continue
                    m = all_meta.get(live_conv) or {}
                    if m.get("parent_conv") != parent_conv:
                        continue
                    other = m.get("initiative_id")
                    if other:
                        live_initiatives.add(other)
                if live_initiatives and initiative_id not in live_initiatives:
                    return 409, {
                        "error": "initiative-already-in-flight",
                        "hint": (
                            "Linear-roadmap mode: another initiative still "
                            f"has live subagents (`{', '.join(sorted(live_initiatives))}`). "
                            f"Wait for ALL its tasks to finish (or mark them "
                            f"blocked) before dispatching into "
                            f"`{initiative_id}`. Parallel work is allowed "
                            "INSIDE a single initiative, never across."
                        ),
                        "live_initiatives": sorted(live_initiatives),
                        "requested_initiative": initiative_id,
                        "parent_conv": parent_conv,
                    }

        # py-1.12.0 — Worker-dispatch invariants. Only fire when this
        # dispatch is creating/touching a `work-*` subagent slot. The
        # architect's own dispatches (roadmap-architect-*) and the
        # operator's free-form custom convs sidestep these checks —
        # they're not "worker dispatches", they're conversation starts.
        is_worker_dispatch = conv.startswith("work-")
        if is_worker_dispatch:
            # Invariant 5: required join keys. work-* dispatches MUST
            # carry both `initiative_id` AND `task_id` so that
            # Invariants 2+3 actually fire. Pre-py-1.12.0 a dispatch
            # missing either field would silently slip past the
            # mutex (line 6325 was guarded by `if task_id:`, line 6354
            # by `if initiative_id:`). The architect prompt already
            # requires both fields; this turns "should send" into
            # "must send" with a clear 400 if it forgets.
            if not initiative_id or not task_id:
                missing = []
                if not initiative_id:
                    missing.append("initiative_id")
                if not task_id:
                    missing.append("task_id")
                return 400, {
                    "error": "worker-dispatch-missing-join-keys",
                    "missing": missing,
                    "hint": (
                        f"`{conv}` is a work-* subagent dispatch — it MUST "
                        f"include both `initiative_id` AND `task_id` in the "
                        f"POST body so the daemon can enforce linear-init + "
                        f"depends_on. Missing: {', '.join(missing)}. Re-read "
                        f"the SOP `EXECUTION LOOP — LINEAR INITIATIVES` block."
                    ),
                }

            # Invariant 4: wave cap. The architect prompt promises
            # "max 3 parallel"; enforce it here so a runaway loop or a
            # confused turn can't spawn 7 workers and 5x the quota burn.
            # Cap is configurable via `architect.wave_cap` (cluster config);
            # default 3 (matches the prompt). Per-parent_conv so two
            # operators on the same cluster (different architect convs)
            # each get their own wave budget.
            cap = self._wave_cap()
            if parent_conv:
                same_wave = 0
                all_meta_w = self._conv_meta_load()
                for live_conv in live:
                    if live_conv == conv:
                        continue
                    if not live_conv.startswith("work-"):
                        continue
                    m = all_meta_w.get(live_conv) or {}
                    if m.get("parent_conv") == parent_conv:
                        same_wave += 1
                if same_wave >= cap:
                    return 429, {
                        "error": "wave-cap-reached",
                        "wave_cap": cap,
                        "current_wave_size": same_wave,
                        "parent_conv": parent_conv,
                        "hint": (
                            f"This architect already has {same_wave} work-* "
                            f"subagent(s) in flight (cap={cap}). Wait for a "
                            f"slot to free up via [architect-wake] before "
                            f"dispatching the next task. Operator can raise "
                            f"the cap via `architect.wave_cap` (cluster config) "
                            f"(higher = faster, more quota burn + more "
                            f"chance of git-race)."
                        ),
                    }

            # Invariant 6: depends-on gate. Refuse the dispatch if the
            # target task's `depends_on:` frontmatter lists upstream
            # tasks that are NOT marked `done`. The architect should
            # already serialise via depends_on at the prompt level —
            # this is the server-side belt to the prompt's braces.
            # Cheap: reads one task .md file + checks the upstream
            # statuses we already cache in `_state['roadmap']['tasks']`.
            missing_deps = self._unfinished_dependencies(task_id, initiative_id)
            if missing_deps:
                return 409, {
                    "error": "task-dependencies-not-done",
                    "task_id": task_id,
                    "initiative_id": initiative_id,
                    "missing": missing_deps,
                    "hint": (
                        f"Task `{task_id}` declares `depends_on: "
                        f"{missing_deps}` in its frontmatter but those "
                        f"upstream task(s) are not `done` yet. Finish "
                        f"them first (or remove the dependency if it's "
                        f"stale). Do NOT retry this dispatch until then."
                    ),
                }

        return None

    def _member_session_conv(self, member: str) -> Optional[str]:
        """HD-12 — the ONE live conv this member is running in, or None.

        A member is a person, not a ticket. `deployer` is a chair somebody
        is sitting in: you hand it work, you do not clone it. Archived convs
        do not count (they are history, we never delete them), and among
        several live ones — a roster that predates HD-12 can have leftover
        `dg-deployer-*` convs — the most recently touched wins, so work
        converges on one session instead of splitting again."""
        try:
            all_meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            return None
        candidates: List[Tuple[str, str]] = []
        for conv, meta in all_meta.items():
            if not isinstance(meta, dict):
                continue
            if str(meta.get("member") or "").strip() != member:
                continue
            try:
                if self.chat_archive.is_archived(conv):
                    continue
            except Exception:  # noqa: BLE001 — archive lookup is best-effort
                pass
            candidates.append((conv, str(meta.get("updated_at") or "")))
        if not candidates:
            return None
        preferred = f"mb-{member}"
        for conv, _ in candidates:
            if conv == preferred:
                return conv
        candidates.sort(key=lambda c: (c[1], c[0]), reverse=True)
        return candidates[0][0]

    def _member_sessions_mode(self, member: str) -> str:
        """`single` or `per-brief`, from the member card (BT-19)."""
        try:
            from team import member_sessions_mode

            fm = (self.team_store.team_get(member) or {}).get("frontmatter") or {}
            return member_sessions_mode(member, fm)
        except Exception:  # noqa: BLE001 — no card readable: the default
            from team import member_sessions_mode

            return member_sessions_mode(member, {})

    def _new_member_session_name(
        self, member: str, all_meta: Dict[str, Any], suffixed: bool = False
    ) -> str:
        """`mb-<member>`, unless that name is already taken by an ARCHIVED
        session — reusing it would dispatch into the operator's history and
        silently resurrect a closed thread. We never delete convs, so the
        suffix is how a member gets a second life."""
        base = f"mb-{member}"
        if base not in all_meta and not suffixed:
            return base
        import secrets

        for _ in range(4):
            candidate = f"{base}-{secrets.token_hex(2)}"
            if candidate not in all_meta:
                return candidate
        return f"{base}-{secrets.token_hex(4)}"

    def _delegation_chain(self, conv: str) -> List[str]:
        """The convs from the root down to `conv`, inclusive.

        For a member session the chain is not `parent_conv` — it has many —
        so it is carried ON each request and the deepest open one wins. That
        is what keeps the cycle and depth guards meaningful once the tree
        stops being a tree and becomes a graph of sessions."""
        reqs = self._delegation_requests(conv)
        if reqs:
            deepest = max(reqs, key=lambda r: len(r.get("chain") or []))
            chain = [str(c) for c in (deepest.get("chain") or [])]
            if conv not in chain:
                chain.append(conv)
            return chain
        return [str(c) for c in reversed(self._conv_meta_ancestors(conv))] + [conv]

    def _open_request_targets(self, parent_conv: str) -> List[str]:
        """Member sessions currently holding a brief from `parent_conv`."""
        out: List[str] = []
        try:
            all_meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            return out
        for conv, meta in all_meta.items():
            if not isinstance(meta, dict):
                continue
            reqs = meta.get("open_requests")
            if not isinstance(reqs, list):
                continue
            if any(str((r or {}).get("parent_conv")) == parent_conv for r in reqs):
                out.append(conv)
        return out

    def chat_delegate(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """HD-3/HD-12 — `POST /chat/delegate`: hand a step to a catalog member.

        Body: `parent_conv` (the caller), `member` (catalog id), `brief`
        (what to do), optional `initiative_id` / `task_id` / `module_id`.

        The brief goes to the member's ONE session (HD-12), created on first
        use and reused ever after — so five agents that all need a deploy
        queue five briefs with the SAME deployer, which then decides that
        three of them are one deploy. Before this each delegation minted its
        own `dg-<member>-<hex>` conv, which meant five deployers deploying
        the same tree at the same time, and a rail nobody could read.

        The brief is delivered live: if that session is mid-turn the
        existing chat queue merges it into its next turn, so the member
        always sees the whole batch it is holding. Returns
        `202 {conv, request_id, open_requests, reused}`."""
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        parent_conv = str(body.get("parent_conv") or "").strip()
        member = str(body.get("member") or "").strip()
        brief = str(body.get("brief") or body.get("text") or "").strip()
        missing = [
            k
            for k, v in (
                ("parent_conv", parent_conv),
                ("member", member),
                ("brief", brief),
            )
            if not v
        ]
        if missing:
            return 400, {"error": "delegate-missing-fields", "missing": missing}
        if not self.team_store.exists(member):
            return 400, {"error": f"unknown team member {member!r}", "member": member}
        all_meta = self._conv_meta_load() or {}
        if parent_conv not in all_meta:
            return 404, {
                "error": "unknown-parent-conv",
                "parent_conv": parent_conv,
                "hint": "parent_conv must be YOUR conv id (the one you were dispatched on).",
            }
        import secrets

        # HD-11 — the brief INHERITS the caller's anchor unless overridden.
        # Without this every delegated step anchors itself somewhere else and
        # one unit of work ends up split across several roadmap entries.
        parent_meta = all_meta.get(parent_conv) or {}
        initiative_id = (
            str(body.get("initiative_id") or "").strip()
            or str(parent_meta.get("initiative_id") or "").strip()
        )
        task_id = (
            str(body.get("task_id") or "").strip()
            or str(parent_meta.get("task_id") or "").strip()
        )
        parent_member = str(parent_meta.get("member") or "").strip()
        parent_label = (
            f"{parent_member}@{parent_conv}" if parent_member else parent_conv
        )

        # BT-19 — a member works on each brief in its OWN session (parallel,
        # bounded by the fan-out cap below) unless its card says
        # `sessions: single` — git-manager and deployer, where one session
        # batching every brief is the point (HD-12: three frontend changes,
        # one deploy).
        single = self._member_sessions_mode(member) == "single"
        existing = self._member_session_conv(member) if single else None
        conv = existing or self._new_member_session_name(
            member, all_meta, suffixed=not single
        )

        # ── guards, computed on the REQUEST's lineage ──────────────────
        chain = self._delegation_chain(parent_conv)
        if conv == parent_conv or conv in chain:
            return 409, {
                "error": "delegation-cycle",
                "member": member,
                "conv": conv,
                "chain": chain,
                "hint": (
                    f"`{conv}` is already upstream of you in this unit of work — "
                    "asking it to do your step would deadlock you both. Do this part "
                    "yourself, or report `blocked` naming what you need."
                ),
            }
        max_depth = self._delegation_max_depth()
        if len(chain) >= max_depth:
            return 409, {
                "error": "delegation-max-depth",
                "depth": len(chain),
                "max_depth": max_depth,
                "hint": (
                    f"this brief would sit at depth {len(chain)} and the cluster's "
                    f"limit is {max_depth} (cluster config `delegation.max_depth`). "
                    "Do it yourself or report `partial`."
                ),
            }
        cap = self._wave_cap()
        held = [t for t in self._open_request_targets(parent_conv) if t != conv]
        if len(held) >= cap:
            return 429, {
                "error": "delegation-fan-out",
                "open_with": held,
                "wave_cap": cap,
                "hint": (
                    f"you already have briefs open with {len(held)} member(s) and the "
                    f"cap is {cap} (cluster config `architect.wave_cap`). End your turn, "
                    "read the reports, then hand over the next one."
                ),
            }

        request_id = f"rq-{secrets.token_hex(3)}"
        request = {
            "id": request_id,
            "parent_conv": parent_conv,
            "parent_label": parent_label,
            "brief": brief[:400],
            "initiative_id": initiative_id or None,
            "task_id": task_id or None,
            "chain": chain,
            "at": _iso_now(),
            # v40 §29.4 — the per-member session that will author this work.
            # Commits its ⟦report⟧ names are bound to it (principals.py).
            "author_principal": f"{member}@{conv}",
        }
        ledger = self._delegation_request_add(conv, request, spawned=not existing)
        if existing:
            # BT-11 — the session we picked may have closed itself (its last
            # request answered) between the lookup above and the ledger
            # write. Dispatching into it would resurrect an archived thread,
            # so the brief moves to a fresh, empty session instead.
            try:
                raced = self.chat_archive.is_archived(conv)
            except Exception:  # noqa: BLE001
                raced = False
            if raced:
                self._delegation_requests_close(conv, [request_id])
                existing = None
                conv = self._new_member_session_name(
                    member, self._conv_meta_load() or {}
                )
                request["author_principal"] = f"{member}@{conv}"
                ledger = self._delegation_request_add(conv, request, spawned=True)
        author_principal = f"{member}@{conv}"
        record_principal = getattr(self, "_record_author_principal", None)
        if record_principal is not None:
            record_principal(conv, author_principal)
        others = [r for r in ledger if str(r.get("id")) != request_id]

        anchor_line = (
            f"Anchor for THIS request: initiative `{initiative_id}` / task `{task_id}` — "
            f'inherited from `{parent_label}`. Emit `⟦anchor⟧ {{"i":"{initiative_id}","t":"{task_id}"}}` '
            "for the work you do on it; do NOT create a new initiative or task.\n\n"
            if initiative_id and task_id
            else ""
        )
        batch_line = ""
        if others:
            lines = "\n".join(
                f"- `{r.get('id')}` from `{r.get('parent_label') or r.get('parent_conv')}`"
                f" — {str(r.get('brief') or '')[:120]}" + _fmt_request_amendments(r)
                for r in others
            )
            batch_line = (
                f"**You are already holding {len(others)} other open "
                f"{'request' if len(others) == 1 else 'requests'}:**\n\n{lines}\n\n"
                "Look at the whole batch before you act. If several of them collapse "
                "into ONE piece of work — three frontend changes that need one deploy — "
                "do it once and report once, listing every request id it covers in "
                "`for`. That judgement is the reason you are a session and not a "
                "queue.\n\n"
            )
        # BT-19 — a brief that names several tasks reports each one as it
        # closes. A ⟦report⟧ is read only at the END of a turn, so mid-turn
        # progress goes over HTTP; the parent is woken without the request
        # closing. acme: a four-task brief said nothing for 45 minutes.
        tasks_named = sorted(set(_TASK_REF_RE.findall(brief)))
        progress_line = (
            f"This brief names {len(tasks_named)} tasks. Each time ONE of them is done "
            "(committed or handed to git-manager), tell the requester right away — "
            "don't wait for the end: `POST /chat/progress` (same host and headers "
            f'as `/chat/delegate` in `## Your team`) with `{{"conv":"<your conv id>",'
            f'"for":["{request_id}"],"summary":"<one sentence: which task, what now '
            'works>"}`. Then keep going; the final ⟦report⟧ still closes the request.\n\n'
            if len(tasks_named) >= 2
            else ""
        )
        text = (
            f"[delegated by `{parent_label}` · request `{request_id}`]\n\n{brief}\n\n"
            f"{batch_line}{anchor_line}{progress_line}"
            f"Commit trailers for this work: `Agent: {member}`, `Model:`, `MeshKore:`, "
            f"`Parent: {parent_label}`.\n\n"
            "When you have answered a request, end your final reply with the ⟦report⟧ "
            "line described in `## Your team`, naming the request ids it closes in "
            f'`"for"` (e.g. `"for":["{request_id}"]`). That is what wakes whoever asked. '
            "Do not write a diary entry for a delegated step; the agent that owns the "
            "unit of work writes one for the whole thing."
        )
        req: Dict[str, Any] = {
            "conv": conv,
            "text": text,
            "member": member,
            "author": f"delegate:{parent_conv}",
        }
        if initiative_id:
            req["initiative_id"] = initiative_id
        if task_id:
            req["task_id"] = task_id
        if body.get("module_id"):
            req["module_id"] = str(body["module_id"]).strip()
        code, resp = self.chat_dispatch(req)
        if code >= 400:
            # Never leave a brief in the ledger that nobody was told about:
            # the member would be woken for work it never received.
            self._delegation_requests_close(conv, [request_id])
            return code, resp
        # BT-16 — the box in the PARENT's thread: who got what.
        emit = getattr(self, "_emit_delegate_event", None)
        if emit is not None:
            emit(
                parent_conv,
                "delegate.sent",
                child_conv=conv,
                member=member,
                request_id=request_id,
                initiative_id=initiative_id or None,
                task_id=task_id or None,
                brief=_brief_first_line(brief),
            )
        _log(
            f"delegate: {parent_conv} → {conv} ({member}, request {request_id}, "
            f"{len(ledger)} open, {'reused' if existing else 'new session'})"
        )
        return 202, {
            "ok": True,
            "conv": conv,
            "member": member,
            "request_id": request_id,
            "reused": bool(existing),
            "open_requests": len(ledger),
            "depth": len(chain),
            "parent_conv": parent_conv,
            "author_principal": author_principal,
            "initiative_id": initiative_id or None,
            "task_id": task_id or None,
            **({"queued": True} if resp.get("queued") else {}),
        }

    def chat_progress(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """BT-19 — `POST /chat/progress {conv, summary, for?}`: a member
        tells whoever asked that one part of its brief is done, mid-turn.
        Same effect as a `status:"progress"` ⟦report⟧ (the parent is woken,
        the request stays open), but it does not have to end a turn."""
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        conv = str(body.get("conv") or body.get("child_conv") or "").strip()
        summary = " ".join(str(body.get("summary") or body.get("text") or "").split())
        missing = [k for k, v in (("conv", conv), ("summary", summary)) if not v]
        if missing:
            return 400, {"error": "progress-missing-fields", "missing": missing}
        pending = self._delegation_requests(conv)
        if not pending:
            return 409, {
                "error": "no-open-requests",
                "conv": conv,
                "hint": "nobody is waiting on this conv — there is no one to tell.",
            }
        named = body.get("for") or (
            [body["request_id"]] if body.get("request_id") else []
        )
        named = [str(x) for x in named] if isinstance(named, list) else []
        report = {"status": "progress", "summary": summary[:300], "for": named}
        self._wake_on_progress(
            child_conv=conv,
            child_agent_id=None,
            child_final_text="",
            child_report=report,
            pending=pending,
        )
        ids = [r.get("id") for r in pending if not named or str(r.get("id")) in named]
        return 200, {
            "ok": True,
            "conv": conv,
            "request_ids": ids or [r.get("id") for r in pending],
        }

    def chat_amend(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """BT-13 — `POST /chat/amend`: change a brief that is already in flight.

        acme, 2026-09-28: the Orchestrator handed #SEL1 to the developer as
        "20 clubs"; a minute later the operator told the Architect "LaLiga
        only, 42 clubs". There was no way to reach the developer, so the
        change was lost. Now the parent posts the amendment here: it is
        recorded on every open request it holds (or only `request_id`) and
        delivered to each child session — merged into its next step when
        it is mid-turn. A child that already passed the work on amends its
        own children the same way, one level at a time.

        Body: `parent_conv` (the caller), `text`, optional `request_id`.
        Returns `200 {amended:[{conv, request_id}]}`."""
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        parent_conv = str(body.get("parent_conv") or "").strip()
        text = str(body.get("text") or body.get("amendment") or "").strip()
        only = str(body.get("request_id") or "").strip()
        missing = [
            k for k, v in (("parent_conv", parent_conv), ("text", text)) if not v
        ]
        if missing:
            return 400, {"error": "amend-missing-fields", "missing": missing}
        all_meta = self._conv_meta_load() or {}
        if parent_conv not in all_meta:
            return 404, {
                "error": "unknown-parent-conv",
                "parent_conv": parent_conv,
                "hint": "parent_conv must be YOUR conv id (the one you were dispatched on).",
            }
        at = _iso_now()
        targets: List[Tuple[str, Dict[str, Any]]] = []
        with self._delegation_lock():
            self._conv_meta_cache = None
            all_meta = self._conv_meta_load() or {}
            touched: List[str] = []
            for conv, meta in all_meta.items():
                if not isinstance(meta, dict):
                    continue
                reqs = meta.get("open_requests")
                if not isinstance(reqs, list):
                    continue
                changed = False
                for r in reqs:
                    if not isinstance(r, dict):
                        continue
                    if str(r.get("parent_conv") or "") != parent_conv:
                        continue
                    if only and str(r.get("id") or "") != only:
                        continue
                    amends = r.get("amendments")
                    amends = list(amends) if isinstance(amends, list) else []
                    amends.append({"at": at, "text": text[:2000]})
                    r["amendments"] = amends
                    targets.append((conv, dict(r)))
                    changed = True
                if changed:
                    touched.append(conv)
            if touched:
                p = self._conv_meta_path()
                p.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(p, all_meta, sort_keys=True)
                self._conv_meta_cache = None
        if not targets:
            return 409, {
                "error": "no-open-requests",
                "parent_conv": parent_conv,
                **({"request_id": only} if only else {}),
                "hint": (
                    "nothing you handed out is still open — no child is working on "
                    "it. Apply the change yourself (and to the task spec)."
                ),
            }
        for conv in touched:
            self._broadcast_ledger(conv)
        amended: List[Dict[str, Any]] = []
        for conv, req in targets:
            label = str(req.get("parent_label") or parent_conv)
            rid = str(req.get("id") or "")
            msg = (
                f"[amendment from `{label}` · request `{rid}`]\n\n{text}\n\n"
                "This AMENDS the brief of that request: where the two conflict, the "
                "amendment wins; everything it does not touch still stands.\n\n"
                "1. If you already handed this work (or part of it) to someone else, "
                "amend THEM first: `POST /chat/amend` with "
                f'`{{"parent_conv":"{conv}","text":"<the change, translated to their '
                'slice>"}` (add `request_id` to target one). Say only what changes '
                "for their part.\n"
                "2. Then adapt your own work in progress — including anything already "
                "done that the change invalidates.\n"
                "3. Your report for this request must reflect the amended scope."
            )
            dispatch: Dict[str, Any] = {
                "conv": conv,
                "text": msg,
                "author": f"amend:{parent_conv}",
            }
            meta = all_meta.get(conv) or {}
            if meta.get("member"):
                dispatch["member"] = meta["member"]
            if meta.get("agent_type"):
                dispatch["agent_type"] = meta["agent_type"]
            try:
                code, resp = self.chat_dispatch(dispatch)
            except Exception as e:  # noqa: BLE001
                code, resp = 500, {"error": str(e)}
            entry: Dict[str, Any] = {"conv": conv, "request_id": rid}
            if code >= 400:
                entry["error"] = (
                    resp.get("error") if isinstance(resp, dict) else str(resp)
                )
                _log(f"amend: delivery to {conv} failed ({code}): {resp}")
            elif isinstance(resp, dict) and resp.get("queued"):
                entry["queued"] = True
            if code < 400:
                emit = getattr(self, "_emit_delegate_event", None)
                if emit is not None:
                    emit(
                        parent_conv,
                        "delegate.amended",
                        child_conv=conv,
                        request_id=rid,
                        text=" ".join(text.split())[:200],
                    )
            amended.append(entry)
        _log(f"amend: {parent_conv} amended {len(amended)} request(s)")
        return 200, {"ok": True, "amended": amended, "at": at}

    def _broadcast_ledger(self, conv: str) -> None:
        hub = getattr(self, "hub", None)
        if hub is None:
            return
        try:
            entry = (self._conv_meta_load() or {}).get(conv) or {}
            hub.broadcast(
                {
                    "type": "conv.meta_updated",
                    "conv": conv,
                    "agent_type": entry.get("agent_type"),
                    "member": entry.get("member"),
                    "open_requests": entry.get("open_requests") or [],
                    "ts": _iso_now(),
                }
            )
        except Exception as e:  # noqa: BLE001
            _log(f"amend ledger broadcast failed for {conv}: {e}")

    def _delegation_tree_check(
        self,
        *,
        conv: str,
        parent_conv: str,
        depth: Optional[int],
        live: Any,
        all_meta: Dict[str, Any],
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """HD-1 — the three guards that bound a delegation tree.

        Cycle: `conv` may not be its own parent, nor any ancestor of the
        parent (a→b→a). Depth: the child's depth (parent + 1) may not exceed
        cluster config `delegation.max_depth` (default 3). Fan-out: a parent
        may not have more live children than `architect.wave_cap` — the same
        cap the roadmap-architect's waves already obey, now for every conv.

        Re-entering an EXISTING child (a follow-up turn on the same conv from
        the same parent) passes all three: it is not a new edge."""
        if conv == parent_conv:
            return 409, {
                "error": "delegation-cycle",
                "conv": conv,
                "parent_conv": parent_conv,
                "hint": "A conv cannot delegate to itself.",
            }
        ancestors = self._conv_meta_ancestors(parent_conv)
        if conv in ancestors:
            return 409, {
                "error": "delegation-cycle",
                "conv": conv,
                "parent_conv": parent_conv,
                "ancestors": [parent_conv, *ancestors],
                "hint": (
                    f"`{conv}` is an ancestor of `{parent_conv}` — a child may "
                    "never delegate back up its own tree. Report to your parent "
                    "with a ⟦report⟧ block instead."
                ),
            }
        existing = all_meta.get(conv) or {}
        re_entry = existing.get("parent_conv") == parent_conv
        max_depth = self._delegation_max_depth()
        if depth is not None and depth > max_depth and not re_entry:
            return 409, {
                "error": "delegation-depth-exceeded",
                "conv": conv,
                "parent_conv": parent_conv,
                "depth": depth,
                "max_depth": max_depth,
                "hint": (
                    f"`{parent_conv}` sits at depth {depth - 1}; the tree is "
                    f"capped at {max_depth} (cluster config `delegation.max_depth`). "
                    "Do the work yourself and ⟦report⟧ to your parent."
                ),
            }
        if not re_entry:
            cap = self._wave_cap()
            children = [
                c
                for c in live
                if c != conv
                and (all_meta.get(c) or {}).get("parent_conv") == parent_conv
            ]
            if len(children) >= cap:
                return 429, {
                    "error": "wave-cap-reached",
                    "wave_cap": cap,
                    "current_wave_size": len(children),
                    "parent_conv": parent_conv,
                    "children": sorted(children),
                    "hint": (
                        f"`{parent_conv}` already has {len(children)} live "
                        f"child(ren) (cap={cap}). End your turn; each child "
                        "wakes you with its ⟦report⟧ when it finishes, then "
                        "delegate the next one. Operator can raise "
                        "`architect.wave_cap` (cluster config)."
                    ),
                }
        return None

    def _delegation_max_depth(self) -> int:
        """HD-1 — `delegation.max_depth` (cluster config), default 3, clamped
        1..8. Depth 0 is the operator's root; 3 allows
        root → developer → deployer → tester without leaving room for
        a runaway chain."""
        try:
            raw = (self.cluster.data.get("delegation") or {}).get("max_depth")
            if raw is None:
                return 3
            return max(1, min(8, int(raw)))
        except Exception:
            return 3

    def _wave_cap(self) -> int:
        """Return the per-architect parallel-worker cap. Read from
        `architect.wave_cap` (cluster config); default 3 (matches the
        roadmap-architect prompt's stated bound). Operator can widen
        for throughput or narrow for cost."""
        try:
            raw = (self.cluster.data.get("architect") or {}).get("wave_cap")
            if raw is None:
                return 3
            n = int(raw)
            return max(1, min(10, n))  # clamp to a sane range
        except Exception:
            return 3
