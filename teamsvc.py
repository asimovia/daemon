"""teamsvc.py — the /team HTTP surface + team.* WS events + member dispatch.

Initiative `agent-team` (ATM9, ATM10, ATM5). TeamMixin is inherited by the
Daemon so every `self.*` (team_store, hub, chat_archive, conv_meta helpers)
resolves on the combined instance — mirrors crud.py / chatsvc.py.

The roster is the project store's `members` table (read by team.TeamStore;
created and changed through the project tool). This module is the WIRE +
orchestration layer:

- GET /team/<id> — one member with its live `instances` count (non-archived
  convs whose conv_meta.member == id) and, for the portal-token caller, an
  external member's bearer token. POST /team/optional seeds opt-in cards.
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

from storesvc import StoreError, store_rows
from team import (
    OPTIONAL_SEEDS,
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
    # ── ATM9: /team HTTP reads ─────────────────────────────────────────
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

    def team_seed_optional_http(
        self, body: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        """v40 §38 — `POST /team/optional {ids:[...]}` writes the requested
        opt-in cards; without `ids` it answers the catalog (200)."""
        if not isinstance(body, dict):
            return 400, {"error": "JSON object body required"}
        ids = body.get("ids")
        available = sorted(OPTIONAL_SEEDS)
        if ids in (None, [], ""):
            return 200, {"available": available}
        if not isinstance(ids, list):
            return 400, {"error": "ids must be a list", "available": available}
        try:
            out = self.team_store.team_seed_optional([str(i) for i in ids])
        except StoreError as e:
            return 500, {"error": f"could not write card: {e}"}
        for mid in out["written"]:
            self._team_broadcast("team.created", mid)
        return (201 if out["written"] else 200), {**out, "available": available}

    def _apply_become(self, conv: str, member: str) -> bool:
        """GA-3 — the agent asked to BE somebody else from its next turn.

        Rebinds the conv to `member`, which is all it takes: the next
        briefing reads the bound member's role prompt and knowledge slice
        (`base --for <member>`) and its system boundary, so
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

    def _team_watch_engines(self, project_id: Optional[str]) -> None:
        """Keep open convs on their member's engine. The roster is edited
        through the tool (`set <member> provider=… model=… effort=…`) by the
        cockpit, an agent CLI or a checkout, so the daemon learns of it from
        the store watcher: on every change it compares each member's engine
        with the last one seen and re-stamps the convs bound to the members
        that moved. Registered once per project context."""
        seen: Dict[str, Dict[str, str]] = {}

        def engines() -> Dict[str, Tuple[Dict[str, str], Dict[str, Any]]]:
            rows = store_rows(self.team_store.paths.root, "members")
            return {
                str(r["id"]): (self._member_engine(r), r) for r in rows if r.get("id")
            }

        def sync() -> None:
            prev = getattr(self._req_local, "project_id", None)
            try:
                self._set_req_project(project_id)
                for mid, (engine, fm) in engines().items():
                    if mid in seen and seen[mid] != engine:
                        touched = self._team_sync_bound_convs(mid, fm)
                        if touched:
                            _log(
                                f"team: {mid} engine changed; re-stamped {len(touched)} conv(s)"
                            )
                    seen[mid] = engine
            finally:
                self._set_req_project(prev)

        prev = getattr(self._req_local, "project_id", None)
        try:
            self._set_req_project(project_id)
            seen.update({mid: e for mid, (e, _) in engines().items()})
            self.store_watcher.listeners.append(sync)
        finally:
            self._set_req_project(prev)

    def _team_sync_bound_convs(self, member: str, fm: Dict[str, Any]) -> list:
        """Stamp the member's engine onto every live conv bound to it, so the
        next turn (a queued one included, which carries no member and reads
        the sidecar) runs it, every tab sees it (`conv.meta_updated`) and it
        survives a restart. A pin chosen in a chat header stops winning: the
        operator just chose the card's engine again. Returns the convs
        touched."""
        engine = self._member_engine(fm)
        touched = []
        try:
            meta = self._conv_meta_load()
        except Exception:  # noqa: BLE001 — a sync failure must not stop the watch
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
            if entry.get("engine_pin"):
                self._conv_meta_bookkeeping(conv, engine_pin=None)
            try:
                self.hub.broadcast({"type": "conv.engine_unpinned", "conv": conv})
            except Exception:  # noqa: BLE001 — a notice never fails the sync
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
        """GA-4 — the top-level nodes of this project's context map: docs
        rows that carry a `node` and no `parent` (§3.5)."""
        try:
            rows = store_rows(self.paths.root, "docs")
        except Exception:  # noqa: BLE001 — no map, no suggestions
            return []
        return sorted(
            str(r["node"]).strip()
            for r in rows
            if r.get("node") and not r.get("parent")
        )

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
