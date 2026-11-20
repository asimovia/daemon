"""teamsvc.py — the /team HTTP surface + team.* WS events + member dispatch.

Initiative `agent-team` (ATM9, ATM10, ATM5). TeamMixin is inherited by the
Daemon so every `self.*` (team_store, hub, chat_archive, conv_meta helpers)
resolves on the combined instance — mirrors crud.py / chatsvc.py.

The in-process data layer (schema, validation, CRUD, seed) lives in team.py
(`TeamStore`, ATM2); this module is the WIRE + orchestration layer:

- ATM9: GET/POST/PATCH/DELETE /team[/<id>] mapped to TeamStore, each
  mutation broadcasting `team.created|updated|deleted {id, ts}` on the
  chat.* WS bus; GET /team decorates each member with a live `instances`
  count (non-archived convs whose conv_meta.member == id).
- ATM10: `_member_dispatch_prep` resolves a `member` on /chat/dispatch into
  (agent_type, client, model, effort) + enforces freeze-after-first-message
  and the singleton one-live-instance rule. `client` added DM-CLI-02
  (multi-cli-clients) — same override rule as model/effort.
- ATM5: POST /team/draft — free text → structured member draft via the
  project's Anthropic key (read-only; 503 when no key).
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from team import (
    OPTIONAL_SEED_FILES,
    SINGLE_AGENT_ID,
    STRONGEST_MODEL_ALIAS,
    TeamError,
    _MEMBER_ID_RE,
)
from teamext import TeamTokenStore
from utils import _append_timeline, _iso_now, _log

# The concrete Anthropic model id used for the /team/draft normaliser call.
# The DRAFT the operator gets back always carries the strongest ALIAS
# ("opus") in its `model` field — this is only the wire model for the
# single normalisation request.
_DRAFT_API_MODEL = "claude-opus-4-8"
# ATM10 — the always-on coordinator conv, bound to the architect-master member
# by the daemon itself (never by the cockpit). It is the master chat the
# operator actually types in, so it is also the canonical singleton instance.
COORDINATOR_CONV = "_onboarding_v1"
_ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
_ANTHROPIC_VERSION = "2023-06-01"


class TeamMixin:
    # ── ATM9: /team HTTP CRUD ──────────────────────────────────────────
    def _team_broadcast(self, event: str, mid: str) -> None:
        """Emit team.created|updated|deleted {id, ts} on the chat.* bus."""
        try:
            if getattr(self, "hub", None) is not None:
                self.hub.broadcast({"type": event, "id": mid, "ts": _iso_now()})
        except Exception as e:  # noqa: BLE001 — a broadcast failure is non-fatal
            _log(f"team broadcast {event} failed: {e}")

    def _team_instance_counts(self) -> Dict[str, int]:
        """Per-member count of LIVE instances = non-archived convs whose
        conv_meta.member == <id>. Joins the conv_meta sidecar (ATM10) with
        the archive store, exactly like /team's `instances` field."""
        counts: Dict[str, int] = {}
        try:
            meta = self._conv_meta_load()
        except Exception:
            return counts
        for conv, entry in (meta or {}).items():
            if not isinstance(entry, dict):
                continue
            member = str(entry.get("member") or "").strip()
            if not member:
                continue
            try:
                if self.chat_archive.is_archived(conv):
                    continue
            except Exception:
                pass
            counts[member] = counts.get(member, 0) + 1
        return counts

    @staticmethod
    def _member_exposure(fm: Dict[str, Any]) -> str:
        """TEG-1 — exposure with the schema default (absent = internal)."""
        return str(fm.get("exposure") or "internal").strip().lower()

    def team_list_http(self) -> Tuple[int, Dict[str, Any]]:
        members = self.team_store.team_list()
        counts = self._team_instance_counts()
        for m in members:
            m["instances"] = counts.get(str(m.get("id") or ""), 0)
            # TEG-1 — normalise the default so pre-v1.30 member files read
            # back as internal. The public list NEVER includes tokens.
            m["exposure"] = self._member_exposure(m)
        return 200, {"members": members, "count": len(members)}

    def team_get_http(
        self, mid: str, *, include_token: bool = False
    ) -> Tuple[int, Dict[str, Any]]:
        try:
            member = self.team_store.team_get(mid)
        except TeamError as e:
            return self._team_err(e)
        counts = self._team_instance_counts()
        member["instances"] = counts.get(mid, 0)
        fm = member.get("frontmatter") or {}
        fm["exposure"] = self._member_exposure(fm)
        # TEG-1 — the cockpit (portal-token caller) additionally gets the
        # member's bearer token when it is external, so the Team UI can show
        # + copy it. Anonymous/loopback reads never see it.
        if include_token and fm["exposure"] == "external":
            tok = TeamTokenStore(self.paths).get(mid)
            if tok:
                member["token"] = tok
        return 200, member

    def team_create_http(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        try:
            member = self.team_store.team_create(body, today=_iso_now()[:10])
        except TeamError as e:
            return self._team_err(e)
        mid = str(member["frontmatter"].get("id"))
        # TEG-1 — a member BORN external gets its token minted right away
        # (same rule as the internal→external PATCH transition).
        if self._member_exposure(member.get("frontmatter") or {}) == "external":
            member["token"] = TeamTokenStore(self.paths).ensure(mid)
        self._team_broadcast("team.created", mid)
        return 201, member

    def team_seed_optional_http(
        self, body: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        """v40 §38 — `POST /team/optional {ids:[...]}` writes the requested
        opt-in cards; without `ids` it answers the catalog (200)."""
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        ids = body.get("ids")
        available = sorted(OPTIONAL_SEED_FILES)
        if ids in (None, [], ""):
            return 200, {"available": available}
        if not isinstance(ids, list):
            return 400, {"error": "ids must be a list", "available": available}
        try:
            out = self.team_store.team_seed_optional([str(i) for i in ids])
        except OSError as e:
            return 500, {"error": f"could not write card: {e}"}
        for mid in out["written"]:
            self._team_broadcast("team.created", mid)
        return (201 if out["written"] else 200), {**out, "available": available}

    def team_update_http(
        self, mid: str, patch: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(patch, dict):
            return 400, {"error": "JSON object body required"}
        # TEG-1 — capture the PRE-patch exposure so the token lifecycle can
        # key on the transition (mint on →external, revoke on →internal).
        try:
            before = self.team_store.team_get(mid)
        except TeamError as e:
            return self._team_err(e)
        old_exposure = self._member_exposure(before.get("frontmatter") or {})
        try:
            member = self.team_store.team_update(mid, patch, today=_iso_now()[:10])
        except TeamError as e:
            return self._team_err(e)
        if member.get("frontmatter") == before.get("frontmatter") and member.get(
            "body"
        ) == before.get("body"):
            # No-op save (the cockpit PATCHes per section even when nothing
            # changed, and TeamStore now skips the write): no token, no
            # broadcast — the roster already reflects this state.
            return 200, member
        new_exposure = self._member_exposure(member.get("frontmatter") or {})
        tokens = TeamTokenStore(self.paths)
        if new_exposure == "external":
            # Mint on internal→external (idempotent: an already-external
            # member keeps its token — rotation is an explicit endpoint).
            member["token"] = tokens.ensure(mid)
        elif old_exposure == "external":
            # Revoke: exposure flipped back to internal → the token entry is
            # deleted atomically; any in-flight external caller 403s from
            # its next request. (The Team UI's "Revoke access" is this PATCH.)
            tokens.delete(mid)
            _log(f"team: revoked external token for member {mid}")
        # ATM14g — the engine dials are the one part of a member file that
        # other state depends on, so a change to them is PUSHED to the convs
        # bound to this member instead of waiting for each of them to be
        # dispatched again. Gated on an actual engine change: saving a prompt
        # must not silently release a conv the operator retuned by hand.
        after_fm = member.get("frontmatter") or {}
        if self._member_engine(after_fm) != self._member_engine(
            before.get("frontmatter") or {}
        ):
            synced = self._team_sync_bound_convs(mid, after_fm)
            if synced:
                _log(
                    f"team: engine change on {mid} applied to "
                    f"{len(synced)} bound conv(s): {', '.join(synced)}"
                )
        # TMR3 — the operator's question after every save is "did this
        # reach the agents that are already open?". Answer it in the save
        # response: which live instances took the change now, and which
        # are mid-turn and will take it on their next message (the running
        # process keeps the argv it was launched with — we do not kill a
        # turn in flight to apply a dial).
        member["applied"] = self._team_applied_report(mid, before, member)
        self._team_broadcast("team.updated", mid)
        return 200, member

    def team_delete_http(self, mid: str) -> Tuple[int, Dict[str, Any]]:
        try:
            self.team_store.team_delete(mid)
        except TeamError as e:
            return self._team_err(e)
        # TMR2 — deleting a member is a change to the TEAM, not just one
        # file: the chats running under it must keep working (an unbound
        # conv keeps its engine dials and behaves like any agent the
        # operator opened by hand — a dispatch naming a member that no
        # longer exists is a 400 on every turn).
        #
        # GA-1 — the other half of TMR2 is gone because the problem is:
        # the delegation graph used to be AUTHORED (`delegates_to` on every
        # card), so deleting a member left stale references that had to be
        # rewritten across the roster. The catalog is now DERIVED from the
        # live roster on every spawn, so a deleted member simply stops
        # existing for everyone, with nothing to rewire. `rewired_members`
        # stays in the response as a permanently empty list: an older
        # cockpit reads it, and reporting the field as absent would show
        # its delete notice as a failure.
        unbound = []
        try:
            unbound = self._team_unbind_convs(mid)
        except Exception as e:  # noqa: BLE001 — the delete already happened
            _log(f"team: unbinding convs of deleted member {mid} failed: {e}")
        if unbound:
            _log(f"team: deleted {mid} — unbound {len(unbound)} conv(s)")
        self._team_broadcast("team.deleted", mid)
        return 200, {
            "ok": True,
            "deleted": mid,
            "rewired_members": [],
            "unbound_convs": unbound,
        }

    def team_duplicate_http(self, mid: str) -> Tuple[int, Dict[str, Any]]:
        """TMR3 — POST /team/<id>/duplicate. The whole card, new id."""
        try:
            member = self.team_store.team_duplicate(mid, today=_iso_now()[:10])
        except TeamError as e:
            return self._team_err(e)
        new_id = str((member.get("frontmatter") or {}).get("id") or "")
        self._team_broadcast("team.created", new_id)
        return 201, member

    def _team_unbind_convs(self, member: str) -> list:
        """Clear the member binding on every conv that was an instance of
        `member`, keeping its engine dials. Returns the convs touched."""
        touched = []
        try:
            meta = self._conv_meta_load()
        except Exception:  # noqa: BLE001
            return touched
        for conv, entry in list((meta or {}).items()):
            if not isinstance(entry, dict):
                continue
            if str(entry.get("member") or "").strip() != member:
                continue
            agent_type, agent_id = self._conv_meta_get(conv)
            try:
                # `member=""` deletes the key (see _conv_meta_set) and
                # broadcasts conv.meta_updated, so open cockpits drop the
                # member badge without a reload.
                self._conv_meta_set(conv, agent_type, agent_id, member="")
            except Exception as e:  # noqa: BLE001
                _log(f"team: unbind failed for conv {conv}: {e}")
                continue
            touched.append(conv)
        return touched

    def _apply_become(self, conv: str, member: str) -> bool:
        """GA-3 — the agent asked to BE somebody else from its next turn.

        Rebinds the conv to `member`, which is all it takes: the next
        briefing reads the bound member for its prompt (`_section_member`),
        its knowledge slice (`member_context`) and its system boundary, so
        one sidecar field changes who this session is.

        What it deliberately does NOT change is the CLIENT. Switching CLI
        mid-conversation throws away the session the turn has been building
        — that is why changing a member's client has always meant starting
        a fresh chat (TMR1) — and an agent saying "I'll handle the deploy
        now" is not asking to lose its context. The model dial is left
        alone for the same reason: the operator set it on this session.

        Returns True when the binding actually moved. Never raises: a
        `⟦become⟧` naming a member that does not exist is the agent's
        mistake, and it costs a log line, not the turn."""
        member = (member or "").strip()
        if not member:
            return False
        if not self.team_store.exists(member):
            _log(f"become: conv {conv} named unknown member {member!r} — ignored")
            self._become_notice(
                conv,
                f"Tried to become `{member}`, which is not on this team. "
                "Staying as is — check `## Your team` for the ids that exist.",
            )
            return False
        try:
            current = str(
                (self._conv_meta_load() or {}).get(conv, {}).get("member") or ""
            )
        except Exception:  # noqa: BLE001
            current = ""
        if current == member:
            return False
        agent_type, agent_id = self._conv_meta_get(conv)
        self._conv_meta_set(conv, agent_type, agent_id, member=member)
        try:
            title = str(
                (self.team_store.team_get(member).get("frontmatter") or {}).get("title")
                or member
            )
        except Exception:  # noqa: BLE001
            title = member
        _log(f"become: conv {conv} is now {member!r}")
        self._become_notice(
            conv,
            f"Now working as **{title}** (`{member}`) — its instructions and "
            "context apply from the next message. Same session, same history; "
            "the code client is unchanged.",
        )
        return True

    def _become_notice(self, conv: str, text: str) -> None:
        """Say it in the thread. A session that silently changes identity is
        the kind of thing the operator finds out about three turns later,
        from behaviour they cannot explain."""
        try:
            self.hub.broadcast(
                _append_timeline(
                    self.paths,
                    {
                        "type": "chat.error",
                        "conv": conv,
                        "author": getattr(self, "identity", "daemon"),
                        "reason": "become",
                        "text": text,
                    },
                )
            )
        except Exception as e:  # noqa: BLE001 — a notice must never break a turn
            _log(f"become: notice failed for {conv}: {e}")

    def _team_applied_report(
        self, mid: str, before: Dict[str, Any], after: Dict[str, Any]
    ) -> Dict[str, Any]:
        """TMR3 — where this save landed: the live instances of `mid`,
        split into the ones that will run the new config on their next
        message and the ones that are mid-turn right now.

        `profile_changed` says the init prompt itself moved, which is what
        makes the next turn re-inject the member profile (chatspawn reads
        the same revision marker)."""
        engine_changed = self._member_engine(
            after.get("frontmatter") or {}
        ) != self._member_engine(before.get("frontmatter") or {})
        profile_changed = (after.get("body") or "") != (before.get("body") or "")
        convs, busy = [], []
        try:
            meta = self._conv_meta_load()
        except Exception:  # noqa: BLE001
            meta = {}
        for conv, entry in (meta or {}).items():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("member") or "").strip() != mid:
                continue
            try:
                if self.chat_archive.is_archived(conv):
                    continue
            except Exception:  # noqa: BLE001
                pass
            convs.append(conv)
            try:
                if self.chat_sessions.has(conv):
                    busy.append(conv)
            except Exception:  # noqa: BLE001
                pass
        return {
            "convs": sorted(convs),
            "busy": sorted(busy),
            "engine_changed": engine_changed,
            "profile_changed": profile_changed,
        }

    @staticmethod
    def _team_err(e: TeamError) -> Tuple[int, Dict[str, Any]]:
        body: Dict[str, Any] = {"error": e.message}
        if getattr(e, "extra", None):
            body.update(e.extra)
        return int(getattr(e, "code", 400)), body

    # ── ATM10: member → dispatch resolution ────────────────────────────
    def _heal_dispatch_member(self, conv: str, member: str) -> str:
        """A tab that cached a member id the roster has since renamed or
        archived (GA-9: `architect-master` → `a01`) must not lose the
        operator's message with "unknown team member": when the requested id
        is gone and the conv is already bound to a member that exists, that
        binding is the truth. Anything else is returned unchanged, so a
        genuinely wrong id still 400s in `_member_dispatch_prep`."""
        if self.team_store.exists(member):
            return member
        bound = self._conv_meta_get_member(conv)
        if bound and bound != member and self.team_store.exists(bound):
            _log(f"dispatch: stale member {member!r} on {conv} → bound {bound!r}")
            return bound
        return member

    def _member_dispatch_prep(
        self,
        conv: str,
        member: str,
        *,
        body_agent_type: Optional[str],
        body_model: Optional[str],
        body_effort: Optional[str],
        body_client: Optional[str] = None,
        body_provider: Optional[str] = None,
    ) -> Tuple[
        Optional[Tuple[int, Dict[str, Any]]],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
    ]:
        """Resolve a `member` binding for a /chat/dispatch turn.

        Returns (err | None, agent_type, client, model, effort, provider).
        On any rule violation the first element is a ready (code, body)
        HTTP error and the rest are None:
          - unknown member                → 400
          - rebind after ≥1 message       → 409
          - 2nd live singleton instance   → 409 singleton_instance_exists

        Resolution (when OK): agent_type ← member.agent_type; client/
        model/effort/provider ← member values UNLESS the dispatch body
        explicitly overrides them (overrides win on ANY turn). The caller
        passes the resolved values through to _spawn_chat_turn / conv_meta
        so they persist.
        """
        try:
            m = self.team_store.team_get(member)
        except TeamError:
            m = None
        if m is None:
            return (
                (400, {"error": f"unknown team member {member!r}", "member": member}),
                None,
                None,
                None,
                None,
                None,
            )
        fm = m.get("frontmatter") or {}

        # Freeze: a conv already bound to a DIFFERENT member that has spoken
        # (≥1 message) cannot be rebound.
        existing = self._conv_meta_get_member(conv)
        if existing and existing != member and self._conv_has_message(conv):
            return (
                (
                    409,
                    {
                        "error": "member binding is frozen after the first message",
                        "conv": conv,
                        "bound_member": existing,
                        "requested_member": member,
                    },
                ),
                None,
                None,
                None,
                None,
                None,
            )

        # Singleton: only one live (non-archived) instance across convs.
        if str(fm.get("kind")) == "singleton":
            other = self._singleton_live_conv(member, exclude_conv=conv)
            if other is not None:
                return (
                    (
                        409,
                        {
                            "error": "singleton_instance_exists",
                            "member": member,
                            "conv": other,
                        },
                    ),
                    None,
                    None,
                    None,
                    None,
                    None,
                )

        resolved_type = str(fm.get("agent_type") or "custom").strip() or "custom"
        # ES-1 — a client the operator picked in the chat header for THIS
        # conv beats the card on every turn, including wakes and chained
        # turns that carry no engine of their own.
        if not body_client:
            pin = self._conv_meta_get_engine_pin(conv)
            if pin:
                body_client = pin[0]
                body_provider = body_provider or pin[1]
                # The pin is the whole engine, not just the CLI: a wake on a
                # conv pinned to Muse used to get Muse + the card's `opus`.
                body_model = body_model or self._conv_meta_get_model(conv)
                body_effort = body_effort or self._conv_meta_get_effort(conv)
        # A card model belongs to the card's client: under a pinned client
        # that differs, "no model" means that CLI's default, never `opus`
        # ("" — not None — so a stale sidecar model is cleared too).
        card_client = str(fm.get("client") or "claude-code").strip().lower()
        foreign_pin = bool(body_client) and body_client != card_client
        # body overrides win on any turn; member fills the gaps.
        resolved_client = (
            body_client
            if body_client
            else (str(fm.get("client") or "").strip().lower() or None)
        )
        resolved_model = (
            body_model
            if body_model
            else ("" if foreign_pin else (str(fm.get("model") or "").strip() or None))
        )
        resolved_effort = (
            body_effort
            if body_effort
            else (str(fm.get("effort") or "").strip().lower() or None)
        )
        # 'default' effort is a no-op sentinel — treat as no override.
        if resolved_effort in ("default", ""):
            resolved_effort = None
        # multi-provider-agents (MPV1) — provider resolves like client, but
        # DEFAULTS to 'anthropic' (a concrete value, not None) so a member
        # explicitly on Anthropic overwrites a stale 'zai' in the sidecar.
        # spawn treats 'anthropic'/None identically (native env).
        resolved_provider = (
            body_provider
            if body_provider
            else (str(fm.get("provider") or "").strip().lower() or "anthropic")
        )
        # body agent_type does NOT override the member's baseline (ATM10:
        # "agent_type ← member's agent_type"). Ignore body_agent_type here.
        _ = body_agent_type
        return (
            None,
            resolved_type,
            resolved_client,
            resolved_model,
            resolved_effort,
            resolved_provider,
        )

    def _conv_has_message(self, conv: str) -> bool:
        """True iff this conv already has ≥1 assistant/user turn on disk —
        used to freeze the member binding after the first message."""
        try:
            from prompts import _iter_timeline_files, _read_timeline_file

            for f in _iter_timeline_files(self.paths):
                for ev in _read_timeline_file(f):
                    if ev.get("conv") != conv:
                        continue
                    if ev.get("type") in (
                        "chat.user",
                        "chat.assistant.final",
                        "chat.assistant.delta",
                    ):
                        return True
        except Exception:
            return False
        return False

    def _singleton_live_conv(self, member: str, *, exclude_conv: str) -> Optional[str]:
        """Return the conv id of an existing LIVE (non-archived) instance of
        `member`, or None. Used to enforce kind:singleton."""
        # ATM14g — the coordinator conv IS architect-master's own instance
        # (the daemon binds it itself, see _team_backfill_onboarding), so it
        # can never be the loser of a singleton race: a dispatch on it always
        # passes, and any OTHER conv claiming the same singleton is the
        # duplicate that gets the 409. Before this, backfilling a project that
        # already had a hand-made `architect-master` conv would have locked
        # the operator's own master chat out of its member.
        if exclude_conv == COORDINATOR_CONV:
            return None
        try:
            meta = self._conv_meta_load()
        except Exception:
            return None
        for conv, entry in (meta or {}).items():
            if conv == exclude_conv or not isinstance(entry, dict):
                continue
            if str(entry.get("member") or "").strip() != member:
                continue
            try:
                if self.chat_archive.is_archived(conv):
                    continue
            except Exception:
                pass
            return conv
        return None

    def _singleton_for_agent_type(
        self, agent_type: str, *, exclude_conv: str
    ) -> Optional[str]:
        """DM-CLI-18 — the singleton member claiming an agent_type, if any.

        Returns the member id when EXACTLY one `kind: singleton` member
        claims `agent_type` and it holds no other live conv (so binding it
        cannot 409); otherwise None. Every refusal mode preserves today's
        memberless-dispatch behavior — the caller only auto-binds on a
        hit, never errors on a miss.
        """
        if not (agent_type or "").strip():
            return None
        try:
            members = self.team_store.team_list()
        except Exception:
            return None
        claimants = [
            str(m.get("id") or "")
            for m in members
            if str(m.get("kind") or "") == "singleton"
            and str(m.get("agent_type") or "").strip() == agent_type.strip()
            and str(m.get("id") or "")
        ]
        if len(claimants) != 1:
            return None
        try:
            if (
                self._singleton_live_conv(claimants[0], exclude_conv=exclude_conv)
                is not None
            ):
                return None
        except Exception:
            return None
        return claimants[0]

    # ── ATM14g: a member's engine change reaches its open convs ────────
    @staticmethod
    def _member_engine(fm: Dict[str, Any]) -> Dict[str, str]:
        """The four engine dials of a member file, normalised EXACTLY as
        `_member_dispatch_prep` resolves them for a turn. `''` means "no
        override" — `_conv_meta_set` deletes the key for it, which is how a
        member with no model pinned puts its convs back on the CLI default."""
        model = str(fm.get("model") or "").strip()
        effort = str(fm.get("effort") or "").strip().lower()
        return {
            "client": str(fm.get("client") or "").strip().lower(),
            # provider defaults to a CONCRETE 'anthropic' (not ''), mirroring
            # _member_dispatch_prep: moving a member back to Anthropic must
            # overwrite a stale 'zai' in the sidecar, not just leave it.
            "provider": str(fm.get("provider") or "").strip().lower() or "anthropic",
            "model": "" if model.lower() == "auto" else model,
            "effort": "" if effort in ("", "default") else effort,
        }

    def _team_sync_bound_convs(self, member: str, fm: Dict[str, Any]) -> list:
        """Stamp the member's engine onto every live conv bound to it.

        This is the whole point of ATM14: editing a member's Client/LLM/effort
        is a state change that must land on the agents already open under that
        profile, permanently. Writing it into each conv's sidecar gets all
        three properties at once — it survives a daemon restart (it is on
        disk), it reaches every open cockpit tab (each `_conv_meta_set`
        broadcasts `conv.meta_updated`), and it is already in force on the very
        next turn, including a turn chained from a queued message (which
        carries no member and reads exactly this sidecar).

        A per-conv retune made AFTER the save still wins — until the next save.
        Returns the convs actually touched."""
        engine = self._member_engine(fm)
        touched = []
        try:
            meta = self._conv_meta_load()
        except Exception:  # noqa: BLE001 — a sync failure must not fail the save
            return touched
        for conv, entry in list((meta or {}).items()):
            if not isinstance(entry, dict):
                continue
            if str(entry.get("member") or "").strip() != member:
                continue
            try:
                if self.chat_archive.is_archived(conv):
                    continue
            except Exception:  # noqa: BLE001
                pass
            # ES-1 — saving the card is the operator choosing the card's
            # engine again: a client picked in the chat header stops winning,
            # in the daemon and in every tab (a tab may hold a pin it has not
            # sent yet, so the event goes out whether or not one was stored).
            if entry.get("engine_pin"):
                self._conv_meta_bookkeeping(conv, engine_pin=None)
            try:
                self.hub.broadcast({"type": "conv.engine_unpinned", "conv": conv})
            except Exception:  # noqa: BLE001 — a notice never fails the save
                pass
            current = {k: str(entry.get(k) or "") for k in engine}
            if current == engine:
                continue
            agent_type, agent_id = self._conv_meta_get(conv)
            try:
                self._conv_meta_set(conv, agent_type, agent_id, **engine)
            except Exception as e:  # noqa: BLE001
                _log(f"team: engine sync failed for conv {conv}: {e}")
                continue
            touched.append(conv)
        return touched

    def _team_upgrade_for_project(self) -> None:
        """HD-10/GA-1 — bring THIS project's roster up to the current
        standard without touching the operator's prose: migrate the cards
        to the minimal schema, then offer any canonical member added since
        this cluster was seeded. Both are idempotent and both run on the
        current project's TeamStore.

        GA-1 — this hook is how every project on the machine gets migrated:
        it fires the first time the daemon resolves each one, so there is
        no migration script to run and no project that silently stays on
        the old eighteen-key shape."""
        try:
            touched = self.team_store.migrate_to_minimal_schema()
            if touched:
                _log(f"team: migrated {', '.join(touched)} to the minimal schema")
            self._team_collapse_to_single_agent()
            added = self.team_store.ensure_canonical_members()
            if added:
                _log(f"team: base team — wrote {', '.join(added)}")
                for mid in added:
                    self._team_broadcast(
                        "team.updated" if mid == SINGLE_AGENT_ID else "team.created",
                        mid,
                    )
                # BT-1 — a consultant added here is `exposure: external`,
                # and an external member without a token is a gateway that
                # answers nobody. Same idempotent mint the boot path runs.
                from teamext import TeamTokenStore

                TeamTokenStore(self.team_store.paths).ensure_for_external(
                    self.team_store
                )
        except Exception as e:  # noqa: BLE001 — never block a project resolve
            _log(f"team upgrade skipped: {e}")

    def _team_collapse_to_single_agent(self) -> None:
        """GA-6 — run the single-agent migration and repoint what it moved.

        Two halves that must not be separated. `TeamStore` renames the
        Architect card to `a01` and archives the seeded cast; this then
        rewrites the conv sidecars, because a conv whose `member` no longer
        resolves is not a cosmetic problem — it loses its model dial, its
        effort, and the slice of the knowledge tree its card declared, and
        it does so silently (`bound_member()` swallows every failure by
        design, so a briefing never dies over a roster edit).

        Convs bound to an ARCHIVED member keep their binding. The card is
        still on disk under `.archive/`, the operator may well put it back,
        and pointing a deployer's session at `a01` would rewrite history
        that the cockpit shows as that member's own thread."""
        try:
            moved = self.team_store.migrate_to_single_agent()
        except Exception as e:  # noqa: BLE001 — never block a project resolve
            _log(f"team: single-agent migration skipped: {e}")
            return
        renamed = moved.get("renamed") or []
        archived = moved.get("archived") or []
        for old_id in renamed:
            n = self._team_repoint_convs(old_id, SINGLE_AGENT_ID)
            _log(
                f"team: {old_id} → {SINGLE_AGENT_ID} "
                f"({n} conv{'' if n == 1 else 's'} repointed)"
            )
            self._team_broadcast("team.deleted", old_id)
            self._team_broadcast("team.created", SINGLE_AGENT_ID)
        if archived:
            _log(f"team: archived {', '.join(archived)} to team/.archive/")
            for mid in archived:
                self._team_broadcast("team.deleted", mid)

    def _team_repoint_convs(self, old_id: str, new_id: str) -> int:
        """Every conv bound to `old_id` becomes bound to `new_id`. Count."""
        n = 0
        try:
            meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            return 0
        for conv, entry in list(meta.items()):
            if str((entry or {}).get("member") or "").strip() != old_id:
                continue
            try:
                agent_type, agent_id = self._conv_meta_get(conv)
                self._conv_meta_set(conv, agent_type, agent_id, member=new_id)
                n += 1
            except Exception as e:  # noqa: BLE001
                _log(f"team: could not repoint conv {conv}: {e}")
        return n

    def _team_backfill_for(self, project_id: Optional[str]) -> None:
        """Run the coordinator backfill against ONE project, whatever project
        the calling thread is currently on.

        DC-4 resolves every `self.<store>` through a request threadlocal, so
        borrowing the project for the duration is the only way to act on a
        project other than the caller's. Called by ProjectRegistry the first
        time a project's context is built — that is what makes the binding
        happen for EVERY served project and not just the boot one (the bug
        that left hooli's master chat unbound, and therefore running on the
        default CLI instead of its member's)."""
        prev = getattr(self._req_local, "project_id", None)
        try:
            self._set_req_project(project_id)
            self._team_upgrade_for_project()
            self._team_backfill_onboarding()
        finally:
            self._set_req_project(prev)

    def _team_backfill_onboarding(self) -> None:
        """Bind the coordinator conv (_onboarding_v1) to architect-master on
        boot if it has no member yet (ATM10 'master conv & first boot')."""
        try:
            conv = COORDINATOR_CONV
            # Only backfill an EXISTING coordinator conv — never mint one. On a
            # fresh cluster the conv doesn't exist yet; creating a conv_meta
            # entry here would surface a phantom live conv in /chat/snapshot.
            meta = self._conv_meta_load()
            entry = meta.get(conv)
            if not isinstance(entry, dict):
                return
            if str(entry.get("member") or "").strip():
                return
            if not self.team_store.exists("architect-master"):
                return
            agent_type, agent_id = self._conv_meta_get(conv)
            # ATM14g — stamp the member's engine at the same time. Binding
            # alone would leave the sidecar empty: correct for a dispatch that
            # carries `member` (the file fills the gaps) but a lie in
            # /chat/snapshot, which is what the chat header reads — the master
            # chat would keep showing "Auto / claude-code" while actually
            # running the member's CLI.
            engine = self._member_engine(
                (self.team_store.team_get("architect-master") or {}).get("frontmatter")
                or {}
            )
            self._conv_meta_set(
                conv, agent_type, agent_id, member="architect-master", **engine
            )
            _log(
                "team: backfilled _onboarding_v1 → member=architect-master "
                f"(client={engine['client'] or '-'} model={engine['model'] or '-'})"
            )
        except Exception as e:  # noqa: BLE001 — backfill is best-effort
            _log(f"team onboarding backfill skipped: {e}")

    # ── ATM5: /team/draft — free text → structured member draft ────────
    def team_draft(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        raw_text = str(body.get("raw_text") or body.get("text") or "").strip()
        if not raw_text:
            return 400, {"error": "raw_text required"}
        name = str(body.get("name") or "").strip()
        emoji = str(body.get("emoji") or "").strip()

        key = self._anthropic_key()
        if not key:
            return 503, {
                "error": "llm_unavailable",
                "hint": (
                    "no Anthropic API key found in .meshkore/credentials/ "
                    "(anthropic.key / anthropic.env / ANTHROPIC_API_KEY / "
                    "claude-code.env) — set one, or fill the member fields by hand."
                ),
            }

        # Slug: snake-lowercase of name, dedup against existing ids. If the
        # base slug already exists, 409 with a free suggestion (ATM5).
        base = self._slugify(name or raw_text[:24])
        if not base:
            base = "member"
        if self.team_store.exists(base):
            return 409, {
                "error": "slug_exists",
                "id": base,
                "suggested": self._free_slug(base),
            }

        try:
            draft = self._llm_member_draft(raw_text, name=name, emoji=emoji, key=key)
        except _LlmError as e:
            return 503, {"error": "llm_unavailable", "hint": str(e)}

        draft["id"] = base
        if name:
            draft["name"] = name
        if emoji:
            draft["emoji"] = emoji
        draft.setdefault("name", name or base)
        draft.setdefault("emoji", "🤖")
        # Policy: strongest alias, tune with effort; drafts are always profiles.
        draft["model"] = STRONGEST_MODEL_ALIAS
        draft["effort"] = "default"
        draft["kind"] = "profile"
        draft["required"] = False
        return 200, draft

    def _anthropic_key(self) -> Optional[str]:
        """Resolve an Anthropic API key from env or .meshkore/credentials/.
        Never logs the value. Returns None when absent."""
        env = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
        if env:
            return env
        creds = self.paths.credentials
        candidates = (
            "anthropic.key",
            "anthropic-api.key",
            "anthropic.env",
            "claude-code.env",
        )
        for name in candidates:
            p = creds / name
            try:
                if not p.is_file():
                    continue
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            k = self._extract_key(text)
            if k:
                return k
        return None

    @staticmethod
    def _extract_key(text: str) -> Optional[str]:
        # `.key` files may be the bare token; `.env` files are KEY=VALUE lines.
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                _, _, val = line.partition("=")
                val = val.strip().strip('"').strip("'")
            else:
                val = line
            if val.startswith("sk-ant"):
                return val
        stripped = text.strip()
        if stripped.startswith("sk-ant"):
            return stripped
        return None

    def _slugify(self, s: str) -> str:
        s = (s or "").strip().lower()
        s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
        s = s[:32].strip("-")
        if s and not re.match(r"^[a-z]", s):
            s = "m-" + s
            s = s[:32].strip("-")
        return s if _MEMBER_ID_RE.match(s or "") else (s or "")

    def _free_slug(self, base: str) -> str:
        for n in range(2, 100):
            cand = f"{base[:30]}-{n}"
            if not self.team_store.exists(cand):
                return cand
        return f"{base[:28]}-{_iso_now()[-6:-1]}"

    def _llm_member_draft(
        self, raw_text: str, *, name: str, emoji: str, key: str
    ) -> Dict[str, Any]:
        """Single short Messages-API call → parsed member draft dict.
        Raises _LlmError on any transport/parse failure."""
        # GA-1/GA-4 — the draft returns THREE things now. It used to also
        # produce `emoji`, `credentials_hint` and a list of `refs` scraped
        # out of the operator's prose; the first two are no longer fields,
        # and file paths were never the right unit for "what should this
        # agent know" — `context` names branches of the project's own
        # knowledge tree instead, so a suggestion is checkable.
        branches = ", ".join(self._knowledge_branch_ids()) or "(none defined)"
        system = (
            "You normalise an operator's free-text description of an AI team "
            "member into a structured JSON draft. Reply with ONE json object and "
            "NOTHING else. Keys: name (string), context (array), prompt (string).\n\n"
            "`context` MUST be a subset of these knowledge-branch ids, chosen for "
            f"what this member needs to know: [{branches}]. Pick only what the "
            "role genuinely needs — an agent given everything is not specialised. "
            "Never invent an id that is not in that list; return [] if unsure.\n\n"
            "`prompt` is the member's system prompt in markdown: its mission, what "
            "it owns, and its limits. Open with ONE sentence saying what it is for "
            "— that sentence is quoted verbatim into every other agent's catalog. "
            "Match the language the operator wrote in.\n\n"
            "Do NOT include id, model, effort, emoji or kind — those are policy or "
            "derived."
        )
        user = raw_text
        if name:
            user = f"name: {name}\n{user}"
        if emoji:
            user = f"emoji: {emoji}\n{user}"
        payload = json.dumps(
            {
                "model": _DRAFT_API_MODEL,
                "max_tokens": 1500,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            _ANTHROPIC_URL,
            data=payload,
            method="POST",
            headers={
                "content-type": "application/json",
                "x-api-key": key,
                "anthropic-version": _ANTHROPIC_VERSION,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")[:300]
            except Exception:
                pass
            raise _LlmError(f"Anthropic API {e.code}: {detail}") from e
        except (urllib.error.URLError, OSError) as e:
            raise _LlmError(f"Anthropic API unreachable: {e}") from e
        try:
            data = json.loads(raw)
            parts = data.get("content") or []
            text = "".join(
                p.get("text", "") for p in parts if isinstance(p, dict)
            ).strip()
        except Exception as e:
            raise _LlmError(f"unexpected API response: {e}") from e
        draft = self._parse_json_object(text)
        if not isinstance(draft, dict):
            raise _LlmError("model did not return a JSON object")
        # Keep only known keys; coerce refs to a list of strings.
        out: Dict[str, Any] = {}
        if draft.get("name"):
            out["name"] = str(draft["name"]).strip()
        # GA-4 — keep only branches this project actually has. A model that
        # invents `blockchain` would otherwise produce a member whose card
        # names a slice that pins nothing, which looks like a working
        # specialisation and is not one.
        known = set(self._knowledge_branch_ids())
        ctx = draft.get("context")
        out["context"] = (
            [str(c).strip() for c in ctx if str(c).strip() in known]
            if isinstance(ctx, list)
            else []
        )
        out["prompt"] = str(draft.get("prompt") or "").strip()
        return out

    def _knowledge_branch_ids(self) -> list:
        """GA-4 — the top-level branch ids of this project's knowledge tree.

        Read straight from `context/_index.yaml` rather than through the
        /knowledge endpoint: this runs inside a request that already has
        the project bound, and the draft only needs the ids."""
        try:
            from yamlparse import parse_simple_yaml

            data = parse_simple_yaml(
                (self.paths.meshkore / "context" / "_index.yaml").read_text(
                    encoding="utf-8", errors="replace"
                )
            )
        except Exception:  # noqa: BLE001 — no tree, no suggestions
            return []
        out = []
        for n in data.get("nodes") or []:
            if isinstance(n, dict) and n.get("id") and not n.get("parent"):
                out.append(str(n["id"]).strip())
        return out

    @staticmethod
    def _parse_json_object(text: str) -> Any:
        text = text.strip()
        # Strip ```json fences if the model wrapped its reply.
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\n", "", text)
            text = re.sub(r"\n```$", "", text).strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # Salvage the first {...} block.
            start = text.find("{")
            end = text.rfind("}")
            if 0 <= start < end:
                try:
                    return json.loads(text[start : end + 1])
                except json.JSONDecodeError:
                    return None
        return None


class _LlmError(Exception):
    """Internal — any failure talking to the draft LLM. Surfaced as 503."""
