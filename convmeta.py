"""convmeta.py — extracted from chatsvc.py (daemon-architecture-v2 Phase 3d).

ConvMetaMixin: methods moved VERBATIM out of ChatMixin; Daemon inherits both so
every self.* resolves on the combined instance -> byte-identical."""

from __future__ import annotations

from fsatomic import atomic_write_json
from clidrivers import driver_for

import json
from typing import Any, Dict, List, Optional, Tuple

from prompts import _agent_type_from_conv_slug, _agent_type_normalised
from utils import _iso_now, _log


class ConvMetaMixin:
    def _conv_meta_path(self) -> Any:
        return self.paths.runtime / "conv_meta.json"

    def _conv_meta_load(self) -> Dict[str, Dict[str, str]]:
        # py-1.16.0 (D-STORE-RETENTION-01) — mtime-keyed cache. This is
        # called on hot paths (_get_model/_get_effort/_parent, often 4+×
        # per spawn) and previously re-read + JSON-parsed the whole
        # sidecar from disk every time. Reparse only when the file mtime
        # changes (every write here uses tmp+rename → mtime bumps).
        p = self._conv_meta_path()
        try:
            if not p.exists():
                self._conv_meta_cache = (None, {})
                return {}
            mtime = p.stat().st_mtime_ns
        except OSError:
            mtime = None
        cache = getattr(self, "_conv_meta_cache", None)
        if mtime is not None and cache is not None and cache[0] == mtime:
            return cache[1]
        try:
            data = json.loads(p.read_text(encoding="utf-8") or "{}") or {}
        except Exception:
            return {}
        if mtime is not None:
            self._conv_meta_cache = (mtime, data)
        return data

    def _conv_meta_get(self, conv: str) -> Tuple[str, Optional[str]]:
        meta = self._conv_meta_load().get(conv) or {}
        # py-1.10.12 — Slug-implied type wins on read too. Heals any
        # historic sidecar entry written before py-1.10.12 that has
        # the wrong agent_type (e.g. globex had several
        # roadmap-architect-* convs persisted as 'custom').
        slug_implied = _agent_type_from_conv_slug(conv)
        recorded = _agent_type_normalised(meta.get("agent_type"))
        return (
            slug_implied if slug_implied else recorded,
            (meta.get("agent_id") or None),
        )

    def _conv_meta_get_model(self, conv: str) -> Optional[str]:
        """MP1 (py-1.13.3) — Read the per-conv model preference stored
        by the cockpit's NewAgentWizard. Returns None / 'auto' when no
        override is set; otherwise one of 'opus' / 'sonnet' / 'haiku'
        (or any string claude-code accepts, incl. pinned ids like
        'claude-opus-4-8'). Used by ChatRunner.spawn to inject
        `--model <id>` into the CLI argv."""
        meta = self._conv_meta_load().get(conv) or {}
        m = str(meta.get("model") or "").strip()
        if not m or m.lower() == "auto":
            return None
        return m

    def _conv_meta_get_effort(self, conv: str) -> Optional[str]:
        """MP3 (py-1.13.4) — Read the per-conv effort (reasoning-depth)
        preference. Returns None / 'default' when unset; otherwise one
        of low/medium/high/xhigh/max. Used by ChatRunner.spawn to inject
        `--effort <level>` into the CLI argv. This is claude-code's
        thinking dial — there is no separate thinking flag."""
        meta = self._conv_meta_load().get(conv) or {}
        e = str(meta.get("effort") or "").strip().lower()
        if not e or e == "default":
            return None
        valid = {
            item["id"] for item in driver_for(meta.get("client")).efforts_catalog()
        }
        if e not in valid:
            return None
        return e

    def _conv_meta_get_client(self, conv: str) -> Optional[str]:
        """DM-CLI-02 (multi-cli-clients) — read the per-conv CLI-client
        preference. Returns None when unset (mirrors
        `_conv_meta_get_model`/`_conv_meta_get_effort`); the caller
        falls back to `clidrivers.driver_for(None)` -> claude-code."""
        meta = self._conv_meta_load().get(conv) or {}
        c = str(meta.get("client") or "").strip().lower()
        return c or None

    def _conv_meta_get_provider(self, conv: str) -> Optional[str]:
        """multi-provider-agents (MPV1) — read the per-conv PROVIDER (LLM
        backend for the claude-code client). Returns None when unset;
        otherwise the provider id (e.g. 'zai'). 'anthropic' is stored
        explicitly (not collapsed to None) so switching a member BACK to
        Anthropic clears a stale 'zai' from the sidecar on the next turn;
        ChatRunner.spawn treats None/'anthropic' identically (native env)."""
        meta = self._conv_meta_load().get(conv) or {}
        p = str(meta.get("provider") or "").strip().lower()
        return p or None

    def _conv_meta_get_member_rev(self, conv: str) -> Optional[str]:
        """TMR3 — the member-profile revision this conv was last briefed
        with (see `_conv_meta_set`). None when never recorded."""
        meta = self._conv_meta_load().get(conv) or {}
        r = str(meta.get("member_rev") or "").strip()
        return r or None

    def _conv_meta_bookkeeping(self, conv: str, **fields: Any) -> None:
        """ES-1 — write daemon-private keys of a conv's sidecar (`engine_pin`,
        `engine_seen`): set a value, or delete the key for None. No
        broadcast — nothing here is shown to the cockpit as such."""
        try:
            self._conv_meta_cache = None
            all_meta = self._conv_meta_load()
            entry = dict(all_meta.get(conv) or {})
            for k, v in fields.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            if entry == (all_meta.get(conv) or {}):
                return
            all_meta[conv] = entry
            p = self._conv_meta_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(p, all_meta, sort_keys=True)
        except Exception as e:  # noqa: BLE001 — bookkeeping never fails a turn
            _log(f"conv_meta bookkeeping failed for {conv}: {e}")

    def _conv_meta_get_engine_pin(self, conv: str) -> Optional[Tuple[str, str]]:
        """ES-1 — `(client, provider)` the operator chose for THIS conv from
        the chat header, or None. It beats the member card until the card's
        engine is saved again (`_team_sync_bound_convs` drops it)."""
        pin = (self._conv_meta_load().get(conv) or {}).get("engine_pin")
        if not isinstance(pin, dict) or not str(pin.get("client") or "").strip():
            return None
        return (
            str(pin["client"]).strip().lower(),
            str(pin.get("provider") or "anthropic").strip().lower(),
        )

    def chat_engine_pin_http(
        self, conv: str, body: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        """ENG1 — POST /chat/conv/<id>/engine: apply the chat header's engine
        NOW. `{client, provider?, model?}` pins it; `{clear: true}` drops the
        pin so the member card decides again.

        The header used to reach the daemon only with the operator's next
        message, so every turn the daemon started on its own (wakes, the
        queue, delegated children) kept the old pin: acme ran on Muse for a
        day after the header was switched to Claude Code."""
        conv = str(conv or "").strip()
        if not conv or len(conv) > 200:
            return 400, {"error": "conv required"}
        if body.get("clear"):
            self._conv_meta_bookkeeping(conv, engine_pin=None)
            self.hub.broadcast({"type": "conv.engine_unpinned", "conv": conv})
            return 200, {"conv": conv, "engine_pin": None}
        client = str(body.get("client") or "").strip().lower()
        if (
            not client
            or len(client) > 32
            or not all(c.isalnum() or c == "-" for c in client)
        ):
            return 400, {"error": "client required"}
        provider = str(body.get("provider") or "anthropic").strip().lower()[:32]
        model = body.get("model")
        model = str(model).strip()[:120] if isinstance(model, str) else None
        pin = {"client": client, "provider": provider}
        fields: Dict[str, Any] = {
            "engine_pin": pin,
            "client": client,
            "provider": provider,
        }
        if model is not None:
            # "" = that CLI's own default (a model from another client's
            # catalog must not ride along onto this one).
            fields["model"] = model or None
        self._conv_meta_bookkeeping(conv, **fields)
        self.hub.broadcast(
            {
                "type": "conv.meta_updated",
                "conv": conv,
                "client": client,
                "provider": provider,
                "engine_pin": pin,
                **({"model": model or None} if model is not None else {}),
            }
        )
        return 200, {"conv": conv, "engine_pin": pin}

    def _conv_meta_get_member(self, conv: str) -> Optional[str]:
        """ATM10 (agent-team) — Read the team member this conv is an INSTANCE
        of. Returns the member id (e.g. 'api-developer') or None when the
        conv is not bound to any member. The binding is frozen after the
        first message; see teamsvc._member_dispatch_prep."""
        meta = self._conv_meta_load().get(conv) or {}
        m = str(meta.get("member") or "").strip()
        return m or None

    def _conv_meta_set(
        self,
        conv: str,
        agent_type: str,
        agent_id: Optional[str],
        parent_conv: Optional[str] = None,
        initiative_id: Optional[str] = None,
        task_id: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        client: Optional[str] = None,
        provider: Optional[str] = None,
        member: Optional[str] = None,
        depth: Optional[int] = None,
        report: Optional[Dict[str, Any]] = None,
        member_rev: Optional[str] = None,
    ) -> None:
        try:
            # py-1.16.0 (D-STORE-RETENTION-01) — drop the read cache so the
            # load below returns a FRESH dict to mutate (not the shared
            # cached object). The tmp+rename write bumps mtime, so the
            # next reader reloads anyway.
            self._conv_meta_cache = None
            all_meta = self._conv_meta_load()
            existed_before = conv in all_meta
            before = dict(all_meta.get(conv) or {})
            entry = all_meta.get(conv) or {}
            entry["agent_type"] = _agent_type_normalised(agent_type)
            if agent_id:
                entry["agent_id"] = agent_id
            # py-1.10.16 — Parent-child conv linkage for the architect
            # wake protocol (initiative `architect-wake-on-subagent`).
            # The architect dispatches a subagent with `parent_conv: <me>`
            # so that when the subagent's final fires, the daemon can
            # post a `[architect-wake]` turn back to the architect's
            # conv. Persisted so a daemon restart preserves the linkage.
            if parent_conv:
                entry["parent_conv"] = parent_conv
            # py-1.10.19 — Initiative + task linkage. Drives the
            # cockpit's per-initiative working spinner + per-task
            # blink in the roadmap (initiative `agent-activity-surface`).
            # Stored alongside parent_conv so a daemon restart preserves
            # the full join, and the architect wake hook can quote them
            # back to the parent ("subagent A101 on I1/D-DBG-01 finished").
            if initiative_id:
                entry["initiative_id"] = initiative_id
            if task_id:
                entry["task_id"] = task_id
            # MP1 (py-1.13.3) — Per-conv model preference. Normalised to
            # lowercase; 'auto' is stored explicitly so chained turns
            # don't pick up a stale value. Empty / None means "no
            # override".
            if model is not None:
                # Preserve case for pinned ids (claude-opus-4-8); only
                # the aliases are conventionally lowercase anyway.
                m_norm = str(model).strip()
                if m_norm:
                    entry["model"] = m_norm
                elif "model" in entry:
                    del entry["model"]
            # MP3 (py-1.13.4) — per-conv effort (reasoning depth).
            if effort is not None:
                e_norm = str(effort).strip().lower()
                if e_norm:
                    entry["effort"] = e_norm
                elif "effort" in entry:
                    del entry["effort"]
            # DM-CLI-02 (multi-cli-clients) — per-conv CLI-client
            # preference, same "unset means no override" shape as
            # model/effort above.
            if client is not None:
                c_norm = str(client).strip().lower()
                if c_norm:
                    entry["client"] = c_norm
                elif "client" in entry:
                    del entry["client"]
            # multi-provider-agents (MPV1) — per-conv PROVIDER (LLM backend
            # for the claude-code client). Same "unset means no override"
            # shape as client/model/effort above.
            if provider is not None:
                p_norm = str(provider).strip().lower()
                if p_norm:
                    entry["provider"] = p_norm
                elif "provider" in entry:
                    del entry["provider"]
            # ATM10 (agent-team) — the team member this conv is an INSTANCE of.
            # Persisted beside type/model/effort so the binding survives daemon
            # restarts, drives the /team `instances` join, and is frozen after
            # the first message. Written once (on the first dispatch that
            # carries `member`); chained/silent re-spawns pass member=None and
            # inherit the stored value.
            if member is not None:
                m_norm = str(member).strip()
                if m_norm:
                    entry["member"] = m_norm
                elif "member" in entry:
                    del entry["member"]
            # HD-1 (hierarchical-delegation) — position in the delegation
            # tree: 0 for a root the operator opened, parent's depth + 1 for
            # a delegated child. Written once, with the parent_conv, on the
            # dispatch that creates the child; the guards in
            # coordination._dispatch_mutex_check read it back.
            if depth is not None:
                entry["depth"] = int(depth)
            # TMR3 — the revision of the member profile this conv was last
            # briefed with. The init prompt is injected once, on turn 1, so
            # an operator editing a member's standing instructions used to
            # have no way to reach the sessions already running under it.
            # chatspawn compares the member file's current revision with
            # this and re-injects when they differ.
            if member_rev is not None:
                r_norm = str(member_rev).strip()
                if r_norm:
                    entry["member_rev"] = r_norm
                elif "member_rev" in entry:
                    del entry["member_rev"]
            # HD-2 — the child's last `⟦report⟧` block, verbatim. Overwritten
            # per turn; the parent wake quotes it and the cockpit can show it.
            if report is not None:
                entry["report"] = dict(report)
            all_meta[conv] = entry
            p = self._conv_meta_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(p, all_meta, sort_keys=True)
            # py-1.11.0 — Broadcast conv.created (first-time) or
            # conv.meta_updated (subsequent) so cockpits update the rail
            # WITHOUT waiting for a state.rebuilt + refetch. The hub may
            # not be wired yet during boot — guard with hasattr.
            if getattr(self, "hub", None) is not None:
                try:
                    payload = {
                        "conv": conv,
                        "agent_type": entry.get("agent_type"),
                        "agent_id": entry.get("agent_id"),
                        "parent_conv": entry.get("parent_conv"),
                        "initiative_id": entry.get("initiative_id"),
                        "task_id": entry.get("task_id"),
                        "model": entry.get("model"),
                        "effort": entry.get("effort"),
                        "client": entry.get("client"),
                        "provider": entry.get("provider"),
                        "member": entry.get("member"),
                        "depth": entry.get("depth"),
                        "report": entry.get("report"),
                        "ts": _iso_now(),
                    }
                    if not existed_before:
                        self.hub.broadcast({"type": "conv.created", **payload})
                    elif before != entry:
                        self.hub.broadcast({"type": "conv.meta_updated", **payload})
                except Exception as bx:
                    _log(f"conv meta broadcast failed: {bx}")
        except Exception as e:
            _log(f"conv_meta write failed: {e}")

    # ── HD-12 · the open-request ledger ────────────────────────────────
    #
    # A team member is ONE session, not one session per errand. When four
    # agents each need a deploy, they all hand their brief to the same
    # `deployer` conv, and that agent decides whether four briefs are four
    # deploys or one — which is what a human team does and what four
    # parallel `dg-deployer-*` convs could never do: they would have raced
    # each other into the same working tree.
    #
    # The consequence is that a member conv has MANY parents at once, so
    # `parent_conv` (one slot) stops being the truth. This ledger is: every
    # brief that has been handed over and not yet reported on, each with the
    # conv that asked and the chain it came down, so the wake can go back to
    # all of them and the guards can still see the shape of the tree.

    MAX_OPEN_REQUESTS = 12

    def _delegation_lock(self) -> Any:
        """Read-modify-write on one member's ledger, serialised. Several
        parents delegating to the same member in the same second is the
        NORMAL case here, not a race worth losing a brief to."""
        lk = getattr(self, "_delegation_lock_obj", None)
        if lk is None:
            import threading

            lk = threading.Lock()
            self._delegation_lock_obj = lk
        return lk

    def _delegation_requests(self, conv: str) -> List[Dict[str, Any]]:
        """Briefs handed to `conv` that nobody has reported on yet."""
        meta = self._conv_meta_load().get(conv) or {}
        reqs = meta.get("open_requests")
        return [dict(r) for r in reqs] if isinstance(reqs, list) else []

    def _delegation_request_add(
        self, conv: str, req: Dict[str, Any], *, spawned: bool = False
    ) -> List[Dict[str, Any]]:
        """Append one request; returns the ledger as it now stands.

        BT-11 — `spawned=True` stamps the conv as a session the DELEGATION
        created (a fresh member session, an Orchestrator started by an
        agent). Only those close themselves once their last request is
        answered; a conv the operator opened never does, even when a brief
        was routed into it."""
        with self._delegation_lock():
            self._conv_meta_cache = None
            all_meta = self._conv_meta_load()
            entry = all_meta.get(conv) or {}
            if spawned:
                entry["spawned_by_delegation"] = True
            reqs = entry.get("open_requests")
            reqs = [dict(r) for r in reqs] if isinstance(reqs, list) else []
            reqs.append(dict(req))
            # A ledger that grows without bound means nobody is reporting;
            # dropping the OLDEST keeps the newest briefs answerable instead
            # of refusing every new one.
            if len(reqs) > self.MAX_OPEN_REQUESTS:
                dropped = reqs[: len(reqs) - self.MAX_OPEN_REQUESTS]
                reqs = reqs[-self.MAX_OPEN_REQUESTS :]
                _log(
                    f"delegation ledger {conv}: dropped {len(dropped)} stale "
                    f"request(s) over the cap of {self.MAX_OPEN_REQUESTS}"
                )
            entry["open_requests"] = reqs
            all_meta[conv] = entry
            self._conv_meta_write_all(all_meta, conv)
            return [dict(r) for r in reqs]

    def _delegation_requests_close(
        self, conv: str, ids: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """Close and RETURN the requests this turn answered.

        `ids` empty/None closes every open request — the default, because a
        member that reports without naming requests has finished the batch
        it was holding. Naming a subset is how a deployer says "these three
        frontend deploys went out together, the API one is still queued"."""
        wanted = {str(i) for i in (ids or []) if str(i).strip()}
        with self._delegation_lock():
            self._conv_meta_cache = None
            all_meta = self._conv_meta_load()
            entry = all_meta.get(conv) or {}
            reqs = entry.get("open_requests")
            reqs = [dict(r) for r in reqs] if isinstance(reqs, list) else []
            if not reqs:
                return []
            if wanted:
                closed = [r for r in reqs if str(r.get("id")) in wanted]
                kept = [r for r in reqs if str(r.get("id")) not in wanted]
            else:
                closed, kept = reqs, []
            entry["open_requests"] = kept
            all_meta[conv] = entry
            self._conv_meta_write_all(all_meta, conv)
            return closed

    def _conv_meta_write_all(self, all_meta: Dict[str, Any], conv: str) -> None:
        """Persist the whole sidecar + tell the cockpit this conv moved."""
        try:
            p = self._conv_meta_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(p, all_meta, sort_keys=True)
            self._conv_meta_cache = None
        except Exception as e:  # noqa: BLE001 — never lose a turn over the sidecar
            _log(f"conv_meta ledger write failed: {e}")
            return
        if getattr(self, "hub", None) is not None:
            try:
                entry = all_meta.get(conv) or {}
                self.hub.broadcast(
                    {
                        "type": "conv.meta_updated",
                        "conv": conv,
                        "agent_type": entry.get("agent_type"),
                        "member": entry.get("member"),
                        "open_requests": entry.get("open_requests") or [],
                        "ts": _iso_now(),
                    }
                )
            except Exception as bx:  # noqa: BLE001
                _log(f"conv meta ledger broadcast failed: {bx}")

    def _conv_meta_parent(self, conv: str) -> Optional[str]:
        """Return the parent conv id recorded for `conv`, if any."""
        meta = self._conv_meta_load().get(conv) or {}
        p = meta.get("parent_conv")
        return str(p) if p else None

    def _conv_meta_depth(self, conv: str) -> int:
        """HD-1 — depth of `conv` in the delegation tree. A conv with no
        recorded depth but a parent is treated as depth 1 (a pre-HD child);
        a root is 0."""
        if conv == "_onboarding_v1":
            # The coordinator is the operator's root, whatever parent_conv
            # the architect-consult protocol recorded on it.
            return 0
        meta = self._conv_meta_load().get(conv) or {}
        d = meta.get("depth")
        try:
            if d is not None:
                return max(0, int(d))
        except (TypeError, ValueError):
            pass
        return 1 if meta.get("parent_conv") else 0

    def _conv_meta_ancestors(self, conv: str, limit: int = 16) -> List[str]:
        """HD-1 — `conv`'s ancestry, nearest first, following parent_conv.
        Bounded so a corrupted sidecar (a→b→a) can never spin."""
        out: List[str] = []
        seen = {conv}
        cur = conv
        while len(out) < limit:
            parent = self._conv_meta_parent(cur)
            if not parent or parent in seen:
                break
            out.append(parent)
            seen.add(parent)
            cur = parent
        return out
