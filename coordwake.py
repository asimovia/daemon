"""coordwake.py — extracted from coordination.py (daemon-architecture-v2 Phase 3d).

WakeMixin: methods moved VERBATIM out of CoordinationMixin; Daemon inherits both so
every self.* resolves on the combined instance -> byte-identical."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from fsatomic import atomic_write_json
from prompts import _agent_type_from_conv_slug, _agent_type_normalised
from utils import _append_timeline, _debug_emit, _iso_now, _log, parse_frontmatter


class WakeMixin:
    def _unfinished_dependencies(
        self,
        task_id: Optional[str],
        initiative_id: Optional[str],
    ) -> List[str]:
        """Read the target task's frontmatter and return the subset of
        `depends_on:` references whose current status is NOT `done`.
        Empty list = green light. Returns [] silently on any IO error
        (we don't want a missing file or a bad parse to deadlock the
        architect — the dispatch proceeds and the subagent will hit
        the real problem with a clearer error)."""
        if not task_id or not initiative_id:
            return []
        try:
            # Locate the task .md file under .meshkore/roadmap/initiatives/<init>/<task>.md
            # OR the legacy flat layout. Honour either.
            candidates = [
                self.paths.roadmap_dir
                / "initiatives"
                / initiative_id
                / f"{task_id}.md",
                self.paths.roadmap_dir / "tasks" / f"{task_id}.md",
            ]
            task_path: Optional[Path] = None
            for c in candidates:
                if c.exists():
                    task_path = c
                    break
            if task_path is None:
                return []
            raw = task_path.read_text(errors="replace", encoding="utf-8")
            front = parse_frontmatter(raw)
            deps_raw = front.get("depends_on") if isinstance(front, dict) else None
            if not deps_raw:
                return []
            # Accept either a YAML list or a comma-separated string.
            if isinstance(deps_raw, str):
                deps = [s.strip() for s in deps_raw.split(",") if s.strip()]
            elif isinstance(deps_raw, list):
                deps = [str(s).strip() for s in deps_raw if str(s).strip()]
            else:
                return []
            if not deps:
                return []
            # Read current statuses from the state cache. Build a quick
            # task_id → status map; default to "unknown" (treated as
            # not-done, conservative).
            state = self.state_manager.state()
            status_by_id: Dict[str, str] = {}
            for t in (state.get("roadmap") or {}).get("tasks") or []:
                tid = t.get("id")
                if tid:
                    status_by_id[str(tid)] = str(t.get("status") or "unknown")
            missing: List[str] = []
            for dep in deps:
                if status_by_id.get(dep, "unknown") != "done":
                    missing.append(dep)
            return missing
        except Exception as e:
            _log(f"_unfinished_dependencies({task_id}) raised: {e}")
            return []

    def _maybe_wake_parent_architect(
        self,
        *,
        child_conv: str,
        child_agent_id: Optional[str],
        child_final_text: str,
        child_exit: Optional[int],
        child_report: Optional[Dict[str, Any]] = None,
        parent_conv: Optional[str] = None,
        request_ids: Optional[List[str]] = None,
    ) -> None:
        """Architect-wake hook (initiative `architect-wake-on-subagent`).

        When a child conv emits `chat.assistant.final`, look up its
        recorded `parent_conv`. If the parent is a roadmap-architect
        conv, post a `[architect-wake]` user turn back to it so the
        pass resumes automatically. If the architect is mid-turn the
        wake is merged into its pending queue (chat_sessions.queue);
        if it has already exited the wake spawns a fresh turn. Both
        paths are correct and converge on the same outcome.

        py-1.10.24 — Wake message now annotates the outcome explicitly
        ('success' / 'no-commit' / 'error') + the cumulative unproductive
        count per task_id so the architect cannot ignore the
        DECISION MATRIX rule "Sub-agent failed twice → mark blocked".

        No-op when: no parent recorded; parent isn't a roadmap-architect
        conv; parent conv has been archived/cancelled. Quiet failures —
        a missing wake never blocks the child's final from being
        broadcast.
        """
        # HD-12 — a member session answers to whoever handed it a brief, and
        # that is a LIST. Close the requests this turn covered and wake each
        # requester once; `parent_conv` being passed in means we are already
        # inside that loop and must not re-enter it.
        if parent_conv is None:
            # v40 §29.4 — bind the commits this turn's ⟦report⟧ names to the
            # session that authored them, once per turn (the per-parent
            # re-entry below passes parent_conv and skips this).
            bind = getattr(self, "_principal_bind_report", None)
            if bind is not None and child_report:
                try:
                    bind(child_conv, child_report)
                except Exception as e:  # noqa: BLE001 — never block a wake
                    _log(f"principals: bind failed for {child_conv}: {e}")
            pending = self._delegation_requests(child_conv)
            # BT-10 — a `progress` report is a status line, not an answer:
            # wake whoever asked WITHOUT closing anything.
            if child_report and self._report_outcome(child_report) == "progress":
                self._wake_on_progress(
                    child_conv=child_conv,
                    child_agent_id=child_agent_id,
                    child_final_text=child_final_text,
                    child_report=child_report,
                    pending=pending,
                )
                return
            if pending and not child_report and self._still_working(child_conv):
                # A turn that ended to WAIT — on its own children, or (for
                # the Orchestrator) on the next wake of a multi-turn pass —
                # has answered nothing yet. Closing here told the parent
                # "no-report" the moment its child delegated a sub-step.
                _log(
                    f"delegate-wake: {child_conv} ended a turn with no report while "
                    f"still working — holding {len(pending)} open request(s)"
                )
                return
            if pending:
                named = (child_report or {}).get("for")
                named = [str(x) for x in named] if isinstance(named, list) else []
                closed = self._delegation_requests_close(child_conv, named)
                if not closed and named:
                    # It named ids nobody is holding — a typo must not strand
                    # every parent waiting on this session.
                    _log(
                        f"delegate-wake: {child_conv} reported for {named} but none "
                        "are open — closing the whole batch instead"
                    )
                    closed = self._delegation_requests_close(child_conv, None)
                self._drop_amendments_for(child_conv, closed)
                self._emit_delegate_reports(
                    child_conv=child_conv,
                    closed=closed,
                    child_report=child_report,
                    child_final_text=child_final_text,
                    child_exit=child_exit,
                )
                by_parent: Dict[str, List[str]] = {}
                for r in closed:
                    by_parent.setdefault(str(r.get("parent_conv") or ""), []).append(
                        str(r.get("id") or "")
                    )
                by_parent.pop("", None)
                for pconv, ids in by_parent.items():
                    self._maybe_wake_parent_architect(
                        child_conv=child_conv,
                        child_agent_id=child_agent_id,
                        child_final_text=child_final_text,
                        child_exit=child_exit,
                        child_report=child_report,
                        parent_conv=pconv,
                        request_ids=ids,
                    )
                still = self._delegation_requests(child_conv)
                if still:
                    _log(
                        f"delegate-wake: {child_conv} still holds {len(still)} open "
                        "request(s) — it reported on part of its batch"
                    )
                return
        parent_conv = parent_conv or self._conv_meta_parent(child_conv)
        if not parent_conv:
            _debug_emit(
                "architect-wake.skipped",
                msg=f"no parent_conv recorded for {child_conv}",
                lvl="debug",
                conv=child_conv,
                agent_id=child_agent_id,
            )
            return
        # HD-1 (hierarchical-delegation) — a wake to a parent that no longer
        # exists as a live thread is dropped HERE, loudly. Dispatching into an
        # archived conv would silently resurrect it.
        try:
            if self.chat_archive.is_archived(parent_conv):
                _log(
                    f"delegate-wake: parent {parent_conv} of {child_conv} is "
                    "archived — wake dropped"
                )
                _debug_emit(
                    "delegate-wake.dropped",
                    msg=f"parent {parent_conv} is archived",
                    lvl="warn",
                    conv=child_conv,
                    data={"parent_conv": parent_conv},
                )
                return
        except Exception:  # noqa: BLE001 — archive lookup is best-effort
            pass
        parent_type = _agent_type_from_conv_slug(parent_conv)
        if parent_type != "roadmap-architect":
            # HD-1 — every OTHER parent type gets the general delegate-wake.
            # The cycle / depth / fan-out guards that this branch used to
            # wait for live in coordination._delegation_tree_check, so a
            # custom conv delegating to a catalog member is now resumed
            # exactly like the roadmap-architect always was.
            self._wake_delegating_parent(
                parent_conv=parent_conv,
                child_conv=child_conv,
                child_agent_id=child_agent_id,
                child_final_text=child_final_text,
                child_exit=child_exit,
                child_report=child_report,
                request_ids=request_ids,
            )
            return
        # Build a compact wake message. Architect needs the child id +
        # a preview of the answer to know whether the task succeeded.
        preview = (child_final_text or "").strip()
        if len(preview) > 800:
            preview = preview[:800].rstrip() + " …(truncated)"
        agent_tag = f" ({child_agent_id})" if child_agent_id else ""
        exit_tag = f" exit={child_exit}" if child_exit not in (None, 0) else ""
        # py-1.10.24 — Classify the outcome + count failures per task.
        outcome = self._classify_subagent_final(preview, child_exit)
        # HD-2 — a structured ⟦report⟧ outranks the preview heuristics: the
        # child SAID what happened. `failed`/`blocked` map onto the matrix
        # as an error; `success` still needs a real commit to count.
        if child_report and self._report_outcome(child_report) in (
            "failed",
            "blocked",
        ):
            outcome = "error"
        elif (
            child_report
            and self._report_outcome(child_report) == "success"
            and child_exit in (None, 0)
            and outcome == "no-commit"
        ):
            # BT-19 — a child that SAYS success with `commit: null` is
            # following BT-3 (commits are git-manager's job). No sha in the
            # preview is not a failure; counting it as one burned the retry
            # budget on work that was done (acme 20:45, #MRK2).
            outcome = "success"
        # Pull the task_id the child was working on so we can name it
        # in the wake AND bump the counter.
        child_meta = self._conv_meta_load().get(child_conv) or {}
        task_id = child_meta.get("task_id") or None
        initiative_id = child_meta.get("initiative_id") or None
        child_agent_type = _agent_type_normalised(child_meta.get("agent_type"))
        fail_count = 0
        verdict_line = ""
        if outcome == "success":
            verdict_line = "VERDICT: ✓ success"
        elif outcome == "rate-limited":
            # py-1.10.26 — Quota exhausted on the upstream CLI. Pause
            # the whole agent_type so the architect doesn't keep
            # throwing dispatches at a wall. Verdict tells it WHY
            # AND how long the cooldown lasts; matrix rule forces
            # mark-blocked-and-move-on (different from a normal fail
            # because no retry helps here).
            pause = self._pause_agent_type(
                child_agent_type,
                reason=f"rate-limited final from {child_conv}",
            )
            verdict_line = (
                f"VERDICT: ⏸ rate-limited — task `{task_id or '?'}` hit the "
                f"`{child_agent_type}` CLI quota. Agent type **paused until "
                f"{pause.get('expires_at')}**; further dispatches of this "
                f"type will return 503. **MATRIX RULE: mark this task "
                f"`blocked: rate-limited` and DO NOT retry — retrying does "
                f"not help until the quota window resets. You CAN dispatch "
                f"a DIFFERENT agent_type (deploy / db / testing / docs / "
                f"review) on other tasks while we wait.**"
            )
        else:
            fail_count = self._bump_task_failure(task_id)
            kind = (
                "no-commit (subagent didn't ship)"
                if outcome == "no-commit"
                else f"error (exit={child_exit})"
            )
            if fail_count >= 2:
                verdict_line = (
                    f"VERDICT: ✗ {kind} — task `{task_id or '?'}` has now "
                    f"failed {fail_count}× this session. **MATRIX RULE: "
                    f"sub-agent failed twice → mark this task `blocked` "
                    f"with the reason and MOVE ON. Do NOT retry a third "
                    f"time.**"
                )
            else:
                verdict_line = (
                    f"VERDICT: ✗ {kind} — task `{task_id or '?'}` fail #{fail_count}. "
                    f"One retry allowed by matrix; after that mark blocked."
                )
        task_tag = f" (init={initiative_id}, task={task_id})" if task_id else ""
        # py-1.10.25 — Pass-complete detection. When no active/next
        # initiative has any task left in {next, active, in_progress},
        # the architect is done and the wake forces the 4-bucket
        # end-of-pass summary instead of allowing more dispatches.
        pass_complete = self._roadmap_pass_complete()
        if pass_complete:
            continuation = (
                "**END-OF-PASS DETECTED.** The roadmap has NO remaining "
                "actionable tasks (every active/next initiative is either "
                "fully shipped or fully blocked). DO NOT dispatch more "
                "subagents. Emit the 4-bucket summary NOW (shipped / "
                "stubs-in-place / deferred-ops / decisions, + "
                "spec-needs-clarification if any), then end your turn. "
                "The pass is closed."
            )
        else:
            continuation = (
                "Continue the roadmap pass: apply the verdict and mark the "
                "originating task done/blocked. **Then re-read the "
                "`## Execution queue` section of your briefing before "
                "choosing what to dispatch** — it is rebuilt from live state "
                "for this turn, and the task you just finished may have made "
                "an EARLIER queue position ready. Dispatch the first "
                "`READY NOW` entry from the top of that list, whichever "
                "initiative it belongs to (or emit the end-of-pass summary "
                "if nothing anywhere is ready)."
            )
        report_block = self._format_findings_line(
            child_report
        ) + self._format_report_block(child_report)
        wake_text = (
            f"[architect-wake] Subagent `{child_conv}`{agent_tag}{task_tag} finished{exit_tag}.\n\n"
            f"{verdict_line}\n\n"
            f"{report_block}"
            f"Result preview:\n{preview}\n\n"
            f"{continuation}"
        )
        _debug_emit(
            "architect-wake",
            msg=f"waking {parent_conv} on {outcome} of {child_conv}"
            + (f" (task {task_id} fail#{fail_count})" if fail_count else ""),
            conv=parent_conv,
            agent_id=child_agent_id,
            lvl=("warn" if outcome != "success" and fail_count >= 2 else "info"),
            data={
                "child_conv": child_conv,
                "child_exit": child_exit,
                "outcome": outcome,
                "task_id": task_id,
                "initiative_id": initiative_id,
                "task_fail_count": fail_count,
                "preview_len": len(preview),
                "preview_head": preview[:200],
            },
        )
        try:
            code, resp = self.chat_dispatch(
                {
                    "conv": parent_conv,
                    "text": wake_text,
                    "author": "architect-wake",
                    "agent_type": "roadmap-architect",
                }
            )
            if code >= 400:
                _log(
                    f"architect-wake dispatch to {parent_conv} returned {code}: {resp}"
                )
                _debug_emit(
                    "architect-wake.failed",
                    msg=f"chat_dispatch returned {code}",
                    lvl="warn",
                    conv=parent_conv,
                    data={"code": code, "resp": resp},
                )
        except Exception as e:
            _log(f"architect-wake dispatch raised for {parent_conv}: {e}")
            _debug_emit(
                "architect-wake.failed",
                msg=f"chat_dispatch raised: {e}",
                lvl="error",
                conv=parent_conv,
            )
        # py-1.11.0 — Re-broadcast the PARENT's activity. The wake just
        # re-dispatched the architect (live=true again) or queued it
        # (still live with pending merged). Child broadcast + child
        # auto-archive happen directly from the runner's emit-final
        # path so they fire even when there's no parent to wake.
        self._broadcast_conv_activity(parent_conv)

    # ── BT-16: the parent's thread records the delegation ────────────
    #: statuses a `delegate.report` may carry (the cockpit's contract).
    _DELEGATE_REPORT_STATUSES = ("success", "partial", "failed", "blocked", "done")

    def _emit_delegate_event(
        self, parent_conv: str, ev_type: str, **fields: Any
    ) -> None:
        """One `delegate.*` event in the PARENT conv: persisted to the
        timeline (so `/chat/conv/<parent>/messages` returns it after a
        refresh) and broadcast on the WS with the same shape. Never raises
        — a missing box must not cost a delegation."""
        if not parent_conv:
            return
        ev: Dict[str, Any] = {"type": ev_type, "conv": parent_conv, **fields}
        try:
            ev = _append_timeline(self.paths, ev)
        except Exception as e:  # noqa: BLE001
            _log(f"{ev_type}: timeline append failed for {parent_conv}: {e}")
            ev = {**ev, "ts": ev.get("ts") or _iso_now()}
        hub = getattr(self, "hub", None)
        if hub is not None:
            try:
                hub.broadcast(ev)
            except Exception as e:  # noqa: BLE001
                _log(f"{ev_type}: broadcast failed for {parent_conv}: {e}")

    @staticmethod
    def _one_sentence(text: str, cap: int) -> str:
        one = " ".join(str(text or "").split())
        for stop in (". ", "! ", "? ", "\n"):
            i = one.find(stop)
            if 0 < i < cap:
                one = one[: i + 1]
                break
        return one if len(one) <= cap else one[: cap - 1] + "…"

    def _report_status(
        self, report: Optional[Dict[str, Any]], exit_code: Optional[int]
    ) -> str:
        r = report or {}
        raw = str(r.get("status") or r.get("outcome") or "").strip().lower()
        if raw in self._DELEGATE_REPORT_STATUSES:
            status = raw
        else:
            mapped = self._OUTCOME_ALIASES.get(raw, raw)
            status = (
                mapped
                if mapped in self._DELEGATE_REPORT_STATUSES
                else ("partial" if report else "failed")
            )
        if exit_code not in (None, 0) and status in ("success", "done", "partial"):
            status = "failed"
        return status

    def _emit_delegate_reports(
        self,
        *,
        child_conv: str,
        closed: List[Dict[str, Any]],
        child_report: Optional[Dict[str, Any]],
        child_final_text: str,
        child_exit: Optional[int],
    ) -> None:
        """BT-16 — `delegate.report` in each parent whose requests closed."""
        if not closed:
            return
        try:
            member = str(
                ((self._conv_meta_load() or {}).get(child_conv) or {}).get("member")
                or ""
            )
        except Exception:  # noqa: BLE001
            member = ""
        if not member and _agent_type_from_conv_slug(child_conv) == "roadmap-architect":
            member = "orchestrator"
        r = child_report or {}
        summary = self._one_sentence(
            str(r.get("summary") or "") or child_final_text or "", 300
        )
        status = self._report_status(child_report, child_exit)
        by_parent: Dict[str, List[str]] = {}
        for req in closed:
            p = str(req.get("parent_conv") or "")
            if p:
                by_parent.setdefault(p, []).append(str(req.get("id") or ""))
        for pconv, ids in by_parent.items():
            fields: Dict[str, Any] = {
                "child_conv": child_conv,
                "member": member or None,
                "request_id": ids[0] if len(ids) == 1 else None,
                "request_ids": ids,
                "status": status,
                "summary": summary,
            }
            if not child_report:
                fields["no_report"] = True
            commit = r.get("commit")
            if commit:
                fields["commit"] = str(commit)[:64]
            commits = r.get("commits")
            if isinstance(commits, list) and commits:
                fields["commits"] = [str(c)[:64] for c in commits[:50]]
            findings = self._report_findings(child_report)
            if findings is not None:
                fields["findings"] = findings
            self._emit_delegate_event(pconv, "delegate.report", **fields)

    # ── BT-10 / BT-11: progress reports and sessions that close ──────
    def _still_working(self, conv: str) -> bool:
        """Did this conv end its turn to WAIT rather than to answer?

        True for any conv with a child still in flight: a member session it
        handed a brief to, or a live conv dispatched with `parent_conv` =
        this one."""
        try:
            if self._open_request_targets(conv):
                return True
        except Exception:  # noqa: BLE001
            pass
        sessions = getattr(self, "chat_sessions", None)
        if sessions is None:
            return False
        try:
            live = [c for c in sessions.list_active() if c != conv]
            all_meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            return False
        return any(
            str((all_meta.get(c) or {}).get("parent_conv") or "") == conv for c in live
        )

    def _wake_on_progress(
        self,
        *,
        child_conv: str,
        child_agent_id: Optional[str],
        child_final_text: str,
        child_report: Dict[str, Any],
        pending: List[Dict[str, Any]],
    ) -> None:
        """BT-10 — fan a `progress` report out to the parents of the named
        requests (or of every open one) and leave the ledger untouched."""
        named = child_report.get("for")
        named = {str(x) for x in named} if isinstance(named, list) else set()
        picked = [r for r in pending if str(r.get("id")) in named] or list(pending)
        by_parent: Dict[str, List[str]] = {}
        for r in picked:
            by_parent.setdefault(str(r.get("parent_conv") or ""), []).append(
                str(r.get("id") or "")
            )
        by_parent.pop("", None)
        if not by_parent and not pending:
            legacy = self._conv_meta_parent(child_conv)
            if legacy:
                by_parent[legacy] = []
        summary = self._one_sentence(
            str(child_report.get("summary") or "") or child_final_text or "", 300
        )
        for pconv, ids in by_parent.items():
            for rid in ids or [""]:
                self._emit_delegate_event(
                    pconv,
                    "delegate.progress",
                    child_conv=child_conv,
                    request_id=rid or None,
                    summary=summary,
                )
            try:
                if self.chat_archive.is_archived(pconv):
                    continue
            except Exception:  # noqa: BLE001
                pass
            self._wake_delegating_parent(
                parent_conv=pconv,
                child_conv=child_conv,
                child_agent_id=child_agent_id,
                child_final_text=child_final_text,
                child_exit=None,
                child_report=child_report,
                request_ids=ids,
                progress=True,
            )

    def _archive_conv_auto(self, conv: str, by: str) -> bool:
        """Archive `conv` and tell every cockpit, the way the runner's
        subagent auto-archive does. Never raises."""
        try:
            entry = self.chat_archive.archive(conv, by=by)
        except Exception as e:  # noqa: BLE001
            _log(f"auto-archive of {conv} failed: {e}")
            return False
        hub = getattr(self, "hub", None)
        if hub is not None:
            try:
                hub.broadcast(
                    {
                        "type": "conv.archived",
                        "conv": conv,
                        "archived_at": entry.get("archived_at"),
                        "by": entry.get("by"),
                        "ts": entry.get("archived_at"),
                    }
                )
            except Exception as e:  # noqa: BLE001
                _log(f"conv.archived broadcast failed for {conv}: {e}")
        return True

    @staticmethod
    def _is_delegated_session(conv: str, meta: Dict[str, Any]) -> bool:
        """A conv the delegation rail created: a member session (`mb-*`, or
        stamped `spawned_by_delegation`) or an Orchestrator an agent started.
        The operator's own convs — the coordinator, a tab they opened, an
        Orchestrator they launched from the cockpit — never qualify."""
        if conv == "_onboarding_v1":
            return False
        if meta.get("spawned_by_delegation"):
            return True
        return conv.startswith("mb-") and bool(str(meta.get("member") or "").strip())

    def _close_session_if_done(self, conv: str, *, require_idle: bool = False) -> bool:
        """BT-11 — archive a delegated session that holds no open request.

        Called right AFTER the turn's wake to its parents has been
        dispatched (runner final), and from the reaper's sweep with
        `require_idle` (no turn in flight). The check and the archive run
        under the ledger lock, so a brief being added concurrently either
        lands first (→ kept open) or finds the conv archived and moves to a
        fresh session (coordination.chat_delegate)."""
        with self._delegation_lock():
            self._conv_meta_cache = None
            try:
                meta = (self._conv_meta_load() or {}).get(conv) or {}
            except Exception:  # noqa: BLE001
                return False
            if not self._is_delegated_session(conv, meta):
                return False
            if meta.get("open_requests"):
                return False
            try:
                if self.chat_archive.is_archived(conv):
                    return False
            except Exception:  # noqa: BLE001
                return False
            sessions = getattr(self, "chat_sessions", None)
            if sessions is not None:
                try:
                    if require_idle and sessions.has(conv):
                        return False
                    has_pending = getattr(sessions, "has_pending", None)
                    if has_pending is not None and has_pending(conv):
                        return False
                except Exception:  # noqa: BLE001
                    return False
            queue = getattr(self, "chat_queue_manager", None)
            if queue is not None:
                try:
                    if queue.list(conv):
                        return False
                except Exception:  # noqa: BLE001
                    pass
            ok = self._archive_conv_auto(conv, "auto-member-idle")
        if ok:
            _log(f"session-close: {conv} answered its last request — archived")
        return ok

    def _sweep_idle_delegated_sessions(self) -> int:
        """BT-11 — boot/tick sweep: idle delegated sessions with nothing
        open are archived. BT-19 — so are idle Orchestrator convs (one
        coordinator per project now), and any open request whose parent is
        archived passes to the Architect. Returns how many were closed."""
        try:
            n = self._retire_orchestrators()
            self._reparent_orphan_requests()
        except Exception as e:  # noqa: BLE001
            _log(f"coordinator sweep failed: {e}")
            n = 0
        try:
            all_meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            return n
        for conv, meta in list(all_meta.items()):
            if not isinstance(meta, dict) or meta.get("open_requests"):
                continue
            if not self._is_delegated_session(conv, meta):
                continue
            if self._close_session_if_done(conv, require_idle=True):
                n += 1
        return n

    def _drop_amendments_for(self, conv: str, closed: List[Dict[str, Any]]) -> None:
        """BT-19 — an amendment still queued for a request that just closed
        is never delivered: the work it amends is over."""
        sessions = getattr(self, "chat_sessions", None)
        drop = getattr(sessions, "drop_pending", None)
        ids = {str(r.get("id") or "") for r in closed} - {""}
        if drop is None or not ids:
            return

        def stale(author: str, text: str) -> bool:
            if not str(author or "").startswith("amend:"):
                return False
            return any(f"· request `{i}`]" in str(text or "") for i in ids)

        try:
            n = drop(conv, stale)
        except Exception as e:  # noqa: BLE001
            _log(f"drop stale amendments for {conv} failed: {e}")
            return
        if n:
            _log(
                f"delegate-wake: dropped {n} queued amendment(s) for closed request(s) on {conv}"
            )

    # ── BT-19 · one coordinator ──────────────────────────────────────
    def _retire_orchestrators(self) -> int:
        """Archive every idle `roadmap-architect-*` conv. The requests it
        still held (an agent-started pass, BT-10) are closed — it will never
        answer them; the requests it had handed OUT are re-parented next."""
        try:
            all_meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            return 0
        sessions = getattr(self, "chat_sessions", None)
        n = 0
        for conv, meta in list(all_meta.items()):
            if not isinstance(meta, dict):
                continue
            if not (
                conv.startswith("roadmap-architect-")
                or _agent_type_normalised(meta.get("agent_type")) == "roadmap-architect"
            ):
                continue
            try:
                if self.chat_archive.is_archived(conv):
                    continue
                if sessions is not None and sessions.has(conv):
                    continue  # a turn in flight finishes; next sweep retires it
            except Exception:  # noqa: BLE001
                continue
            if meta.get("open_requests"):
                self._delegation_requests_close(conv, None)
            if self._archive_conv_auto(conv, "auto-one-coordinator"):
                n += 1
                _log(f"one-coordinator: retired {conv}")
        return n

    def _reparent_orphan_requests(self) -> List[Dict[str, Any]]:
        """An open request whose parent conv is archived would report into
        nothing. Hand it to the Architect, and tell it once what it now
        owns. Returns the moved requests."""
        find = getattr(self, "_architect_conv", None)
        if find is None:
            return []
        architect = find()
        moved: List[Dict[str, Any]] = []
        with self._delegation_lock():
            self._conv_meta_cache = None
            all_meta = self._conv_meta_load() or {}
            touched = []
            member = str((all_meta.get(architect) or {}).get("member") or "")
            label = f"{member}@{architect}" if member else architect
            for conv, meta in all_meta.items():
                if not isinstance(meta, dict) or conv == architect:
                    continue
                reqs = meta.get("open_requests")
                if not isinstance(reqs, list):
                    continue
                for r in reqs:
                    if not isinstance(r, dict):
                        continue
                    parent = str(r.get("parent_conv") or "")
                    if not parent or parent == architect:
                        continue
                    try:
                        gone = self.chat_archive.is_archived(parent)
                    except Exception:  # noqa: BLE001
                        gone = False
                    if not gone:
                        continue
                    r["inherited_from"] = parent
                    r["parent_conv"] = architect
                    r["parent_label"] = label
                    r["chain"] = []
                    moved.append({"conv": conv, **r})
                    if conv not in touched:
                        touched.append(conv)
            if touched:
                p = self._conv_meta_path()
                p.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(p, all_meta, sort_keys=True)
                self._conv_meta_cache = None
        if not moved:
            return moved
        lines = "\n".join(
            f"- `{m.get('id')}` → `{m['conv']}` (was for `{m.get('inherited_from')}`)"
            + (f" · task `{m.get('task_id')}`" if m.get("task_id") else "")
            + f" — {' '.join(str(m.get('brief') or '').split())[:140]}"
            for m in moved
        )
        text = (
            "[inherited work] These briefs were handed out by a conv that is "
            "now archived (one coordinator per project: the Orchestrator is "
            "retired). Their reports come to YOU from now on:\n\n"
            f"{lines}\n\n"
            "Nothing to do now unless one of them is no longer wanted (then "
            "`amend` it to stop). Handle each report as your own delegation."
        )
        try:
            self.chat_dispatch(
                {"conv": architect, "text": text, "author": "architect-wake"}
            )
        except Exception as e:  # noqa: BLE001
            _log(f"inherited-work wake to {architect} failed: {e}")
        _log(f"one-coordinator: {len(moved)} orphan request(s) passed to {architect}")
        return moved

    # ── HD-1/HD-2: the general delegate-wake ─────────────────────────
    _REPORT_OUTCOMES = ("success", "partial", "failed", "blocked", "no-recipe")

    #: BT-4 — what CLIs actually write instead of `outcome` (acme: Muse sent
    #: `{"status":"done","commit":…}`, which read as a partial).
    _OUTCOME_ALIASES = {
        "done": "success",
        "ok": "success",
        "completed": "success",
        "complete": "success",
        "succeeded": "success",
        "error": "failed",
        "failure": "failed",
    }

    @classmethod
    def _report_outcome(cls, report: Optional[Dict[str, Any]]) -> str:
        r = report or {}
        raw = str(r.get("outcome") or r.get("status") or "").strip().lower()
        return cls._OUTCOME_ALIASES.get(raw, raw)

    @staticmethod
    def _report_findings(report: Optional[Dict[str, Any]]) -> Optional[Dict[str, int]]:
        """v40 §38 — a reviewer's `findings: {blocker, major, minor}` as
        non-negative counts, or None when the report carries none. Keys are
        case-insensitive; a missing severity counts 0; garbage counts 0."""
        raw = (report or {}).get("findings")
        if not isinstance(raw, dict):
            return None
        low = {str(k).strip().lower(): v for k, v in raw.items()}
        out: Dict[str, int] = {}
        for sev in ("blocker", "major", "minor"):
            v = low.get(sev, 0)
            if isinstance(v, list):
                v = len(v)
            try:
                n = int(v)
            except (TypeError, ValueError):
                n = 0
            out[sev] = max(0, n)
        return out

    @classmethod
    def _format_findings_line(cls, report: Optional[Dict[str, Any]]) -> str:
        f = cls._report_findings(report)
        if f is None:
            return ""
        line = (
            f"Review findings: {f['blocker']} BLOCKER · {f['major']} MAJOR · "
            f"{f['minor']} MINOR."
        )
        if f["blocker"]:
            line += (
                " A BLOCKER blocks the step it names: do not close or merge until "
                "each one is fixed with a test and a negative control, then re-reviewed."
            )
        return line + "\n\n"

    @staticmethod
    def _format_report_block(report: Optional[Dict[str, Any]]) -> str:
        """Render the child's ⟦report⟧ as a fenced JSON block for the wake
        text, or "" when the child gave none."""
        if not report:
            return ""
        import json

        try:
            body = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
        except Exception:  # noqa: BLE001
            body = str(report)
        return f"Child report:\n```json\n{body}\n```\n\n"

    def _wake_delegating_parent(
        self,
        *,
        parent_conv: str,
        child_conv: str,
        child_agent_id: Optional[str],
        child_final_text: str,
        child_exit: Optional[int],
        child_report: Optional[Dict[str, Any]],
        request_ids: Optional[List[str]] = None,
        progress: bool = False,
    ) -> None:
        """HD-1 — resume ANY parent conv when one of its children finishes.

        The wake is a `[delegate-wake]` user turn on the parent carrying the
        child's ⟦report⟧ verbatim (HD-2) — or an explicit `no-report`
        outcome when the child ended without one, which is a failure the
        parent must handle, not a detail to guess at. Runs through
        `chat_dispatch` so a parent mid-turn gets the wake queued, an idle
        parent gets a fresh turn, and every dispatch invariant still holds.
        The parent's own agent_type / member come from its sidecar so the
        wake turn spawns the same engine the operator configured."""
        outcome = self._report_outcome(child_report)
        if progress:
            outcome = "progress"
        elif outcome not in self._REPORT_OUTCOMES:
            outcome = "no-report" if not child_report else "partial"
        if child_exit not in (None, 0) and outcome in ("success", "partial"):
            # A non-zero exit contradicts a happy report; the exit wins.
            outcome = "failed"
        child_meta = self._conv_meta_load().get(child_conv) or {}
        member = str(child_meta.get("member") or "").strip()
        task_id = child_meta.get("task_id") or None
        preview = (child_final_text or "").strip()
        if len(preview) > 800:
            preview = preview[:800].rstrip() + " …(truncated)"
        who = f"`{child_conv}`" + (f" ({member})" if member else "")
        exit_tag = f" exit={child_exit}" if child_exit not in (None, 0) else ""
        task_tag = f" on task `{task_id}`" if task_id else ""
        if outcome == "progress":
            verdict = (
                "PROGRESS UPDATE — this is a status line, not an answer: the "
                "request stays open and the child keeps working. Relay it to the "
                "operator in ONE sentence from its `summary`. Do not act on it, "
                "do not re-delegate, do not poll — its final report will wake you."
            )
        elif outcome == "no-report":
            verdict = (
                "VERDICT: ✗ no-report — the child ended its turn WITHOUT a "
                "⟦report⟧ block, so its outcome is unknown. Treat it as not "
                "done: read its thread if the preview is not enough, and either "
                "re-delegate with a clearer brief or finish the step yourself."
            )
        elif outcome == "success":
            verdict = "VERDICT: ✓ success — apply the report and continue your task."
        elif outcome == "partial":
            verdict = (
                "VERDICT: ◐ partial — the child did part of the work; its `next` "
                "field says what remains. Decide: finish it yourself or delegate "
                "the remainder."
            )
        elif outcome == "no-recipe":
            verdict = (
                "VERDICT: ✗ no-recipe — the child had no workflow to follow "
                "(e.g. no W10 verify recipe for this project). Nothing was run. "
                "Write the missing recipe or verify by hand; do not re-delegate."
            )
        elif outcome == "blocked":
            verdict = (
                "VERDICT: ⏸ blocked — the child hit something it cannot resolve "
                "(see `next`). Unblock it, route around it, or report blocked to "
                "YOUR parent."
            )
        else:
            verdict = (
                f"VERDICT: ✗ failed{exit_tag} — the child did not complete the "
                "step. One retry with a corrected brief is reasonable; a second "
                "failure means do it yourself or report blocked upward."
            )
        # HD-12 — name the request, because the same session may be holding
        # briefs from other agents and one report can cover several of them.
        req_tag = ""
        if request_ids:
            ids = ", ".join(f"`{i}`" for i in request_ids if i)
            if ids:
                req_tag = (
                    f" answering your request {ids}"
                    if len(request_ids) == 1
                    else f" answering your requests {ids}"
                )
        if outcome == "progress":
            summary = str((child_report or {}).get("summary") or "").strip()
            wake_text = (
                f"[delegate-wake] progress update from {who}{req_tag}{task_tag}.\n\n"
                f"{verdict}\n\n"
                + (f"Summary: {summary}\n\n" if summary else "")
                + f"{self._format_report_block(child_report)}"
                "End your turn after relaying it."
            )
        else:
            wake_text = (
                f"[delegate-wake] {who}{req_tag}{task_tag} finished{exit_tag}.\n\n"
                f"{verdict}\n\n"
                f"{self._format_findings_line(child_report)}"
                f"{self._format_report_block(child_report)}"
                f"Result preview:\n{preview}\n\n"
                "Continue your own task from here. If you still have other children "
                "in flight, each will wake you the same way — do not poll and do not "
                "re-delegate a step that is already running. When YOUR work is "
                "complete, end with your own ⟦report⟧ if you have a parent."
            )
        parent_type, _parent_agent_id = self._conv_meta_get(parent_conv)
        parent_member = self._conv_meta_get_member(parent_conv)
        _debug_emit(
            "delegate-wake",
            msg=f"waking {parent_conv} on {outcome} of {child_conv}",
            conv=parent_conv,
            agent_id=child_agent_id,
            lvl=("info" if outcome in ("success", "partial", "progress") else "warn"),
            data={
                "child_conv": child_conv,
                "child_exit": child_exit,
                "outcome": outcome,
                "report": child_report,
                "task_id": task_id,
            },
        )
        body: Dict[str, Any] = {
            "conv": parent_conv,
            "text": wake_text,
            "author": "delegate-wake",
            "agent_type": parent_type,
        }
        if parent_member:
            body["member"] = parent_member
        try:
            code, resp = self.chat_dispatch(body)
            if code >= 400:
                _log(f"delegate-wake dispatch to {parent_conv} returned {code}: {resp}")
                _debug_emit(
                    "delegate-wake.failed",
                    msg=f"chat_dispatch returned {code}",
                    lvl="warn",
                    conv=parent_conv,
                    data={"code": code, "resp": resp},
                )
        except Exception as e:  # noqa: BLE001
            _log(f"delegate-wake dispatch raised for {parent_conv}: {e}")
            _debug_emit(
                "delegate-wake.failed",
                msg=str(e),
                lvl="warn",
                conv=parent_conv,
            )
        # Same as the architect branch: the parent is live (or queued) again —
        # flip its `coordinating` / `waiting_on` for the cockpit right away.
        try:
            self._broadcast_conv_activity(parent_conv)
        except Exception:  # noqa: BLE001
            pass
