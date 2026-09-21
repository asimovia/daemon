"""team.py — the agent-team data model + TeamStore (in-process CRUD + seed).

Initiative `agent-team` (ATM2). A "team member" is a reusable agent
PROFILE the operator defines once and instantiates many times: a chat
session becomes an INSTANCE of a member (ATM10), inheriting its
`agent_type` (the prompt-builder baseline), `model`, `effort`, and — on
its first turn — the member's init-prompt body.

Storage: one markdown file per member at `.meshkore/team/<id>.md`,
YAML frontmatter + init-prompt body. The frontmatter is committed with
the repo (v27 git contract commits `.meshkore/` minus the runtime
deny-list); no secrets live here.

TeamStore is pure per-project state: construct it with a `Paths` and it
reads/writes `<root>/.meshkore/team/`. It starts no threads, holds no
locks beyond a filesystem read, and is safe to build per-call (mirrors
how the crud/readapi mixins touch `.meshkore/agents/`).

Schema (frontmatter):

    id: api-developer          # slug; ^[a-z][a-z0-9-]{1,31}$
    name: "API Developer"
    emoji: "🔌"
    color: "#F59E0B"
    kind: profile              # singleton | profile
    required: false            # true ⇒ DELETE refused (singleton only)
    agent_type: custom         # AGENT_PROMPTS baseline for the prompt builder
    client: claude-code        # DM-CLI-02 (multi-cli-clients) — which CLI
                               # spawns this member's turns. Absent = claude-code
                               # (every pre-DM-CLI-02 member file, unchanged).
    model: opus                # MANDATORY — strongest alias by default
    effort: default            # driver-relative — see clidrivers/*.py:efforts_catalog()
    pinned_order: 20           # roster ordering; lower = first
    refs: []                   # docs/workflows the member should know
    credentials_hint: ".meshkore/credentials/"
    created: 2026-07-03
    updated: 2026-07-03

Validation: `model` required + non-empty; `kind` ∈ {singleton, profile};
`required: true` only valid with `kind: singleton`; `client` ∈
`clidrivers.known_ids()`; `effort` ∈ that client's own
`efforts_catalog()` (NOT a single global enum — different clients can
offer different reasoning-depth vocabularies)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from clidrivers import driver_for, known_ids
from fsatomic import atomic_write_text
from providers import known_provider_ids
from yamlparse import parse_frontmatter

# REL2 — was `_MEMBER_ID_RE` (see providersvc.py): same name, different rule.
_MEMBER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
_KINDS = ("singleton", "profile")
# TEG-1 (team-external-gateway) — who may consume this member. `internal`
# (default when absent) = operator/cockpit only; `external` = the member
# additionally answers the /team/<id>/ask surface with a per-member bearer
# token (stored in credentials/, NEVER here). Enum leaves room for a future
# `mesh` value (Phase 2) without another migration. Orthogonal to `kind`.
_EXPOSURES = ("internal", "external")

# The strongest available alias — policy is "strongest model, tune with
# effort" (mirrors the cockpit's lib/models.ts default). Every seed +
# every draft is born at this alias.
STRONGEST_MODEL_ALIAS = "opus"


def slug_member_id(name: str) -> str:
    """TMR1 — a member id derived from its display name.

    The cockpit's "New member" form asks for a NAME, never an id: an
    operator types "SEO writer", not "seo-writer". The id is ours to mint
    (it is the file name under `.meshkore/team/`), so mint it here rather
    than making every client reimplement the slug rule. Returns "" when
    nothing usable survives — the caller then raises the normal
    validation error.
    """
    txt = (name or "").strip().lower()
    # Latin-1 letters an operator will type in a Spanish/French name.
    for a, b in (
        ("áàä", "a"),
        ("éèë", "e"),
        ("íìï", "i"),
        ("óòö", "o"),
        ("úùü", "u"),
        ("ñ", "n"),
        ("ç", "c"),
    ):
        for ch in a:
            txt = txt.replace(ch, b)
    txt = re.sub(r"[^a-z0-9]+", "-", txt).strip("-")
    txt = re.sub(r"-{2,}", "-", txt)
    if not txt:
        return ""
    # The id rule wants a leading letter and at most 32 chars total.
    if not txt[0].isalpha():
        txt = "m-" + txt
    return txt[:32].rstrip("-")


class TeamError(Exception):
    """Base for TeamStore failures; carries an HTTP-ish code + message."""

    code = 400

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra


class TeamValidationError(TeamError):
    code = 400


class TeamNotFound(TeamError):
    code = 404


class TeamConflict(TeamError):
    code = 409


class TeamProtected(TeamError):
    code = 409


# ── serialisation ──────────────────────────────────────────────────────

_FM_SPLIT_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)

# Canonical frontmatter field order (matches the committed seed files).
_FIELD_ORDER = (
    "id",
    "name",
    "emoji",
    "color",
    "kind",
    "required",
    "agent_type",
    "client",
    "provider",
    "model",
    "effort",
    "pinned_order",
    "exposure",
    # HD-9 (hierarchical-delegation) — the delegation contract, machine
    # readable. `owns` is the ONE line every OTHER member sees in its
    # catalog, so it must read as "delegate to me when…"; `delegates_to`
    # and `never` are this member's own outbound rules. All three are
    # optional for back-compat; the daemon backfills the canonical team.
    "owns",
    "delegates_to",
    "never",
    "refs",
    "credentials_hint",
    "created",
    "updated",
)

_QUOTED_FIELDS = frozenset(
    {"name", "emoji", "color", "credentials_hint", "owns", "never"}
)


def split_member_file(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse a member .md into (frontmatter dict, body). The body is
    returned VERBATIM (everything after the closing `---`) so a
    parse→serialise round-trip preserves the init prompt exactly."""
    m = _FM_SPLIT_RE.match(text)
    if not m:
        # No frontmatter — treat the whole thing as body, empty fm.
        return {}, text
    fm = parse_frontmatter(text)
    body = m.group(2)
    return fm, body


def _yaml_scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return str(v)


def serialise_member(fm: Dict[str, Any], body: str) -> str:
    """Render a member back to `<frontmatter>\\n---\\n<body>` text with the
    canonical field order + quoting. Unknown fields are appended after
    the known ones so nothing the operator added is lost."""
    lines: List[str] = ["---"]
    written: set = set()

    def emit(key: str) -> None:
        if key not in fm or key in written:
            return
        written.add(key)
        val = fm[key]
        if key in ("refs", "delegates_to"):
            items = val if isinstance(val, list) else []
            if not items:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for r in items:
                    lines.append(f"  - {r}")
            return
        if key in _QUOTED_FIELDS:
            s = str(val).replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{key}: "{s}"')
            return
        # DM-CLI-05 follow-up (live smoke test, 2026-07-08) — a bare
        # `key:` with nothing after it (the naive `_yaml_scalar("")`
        # output) round-trips through this project's simplified YAML
        # parser as `{}` (an empty MAPPING), not an empty string — the
        # parser's block-mapping heuristic treats "nothing on this
        # line" as "the value is a nested block starting below", same
        # as real YAML. `client: codex` + empty `model` (Codex/Gemini's
        # own "use account default" sentinel, DM-CLI-05) hit this
        # exactly: saved as `model: ` (blank), reloaded as `model: {}`.
        # Quote empty values explicitly so the round-trip preserves
        # "empty string", not "empty mapping".
        if val == "":
            lines.append(f'{key}: ""')
            return
        lines.append(f"{key}: {_yaml_scalar(val)}")

    for key in _FIELD_ORDER:
        emit(key)
    # Preserve any extra operator-added frontmatter keys.
    for key in fm:
        if key not in written:
            emit(key)
    lines.append("---")
    # `<frontmatter>\n---\n<body>` — the body (as returned by
    # split_member_file) carries no leading newline, so one newline after
    # the closing `---` reconstructs the source layout exactly.
    out = "\n".join(lines) + "\n"
    body = body or ""
    if body:
        out += body
    if not out.endswith("\n"):
        out += "\n"
    return out


# ── validation ─────────────────────────────────────────────────────────


def validate_member(fm: Dict[str, Any]) -> None:
    """Enforce the schema invariants. Raises TeamValidationError."""
    mid = str(fm.get("id") or "").strip()
    if not _MEMBER_ID_RE.match(mid):
        raise TeamValidationError(
            "id must match ^[a-z][a-z0-9-]{1,31}$ (lowercase slug)"
        )
    # DM-CLI-02 (multi-cli-clients) — absent/empty means claude-code
    # (every pre-existing member file validates unchanged). Resolved
    # BEFORE effort so effort can be checked against THIS client's own
    # vocabulary rather than one global enum.
    client = str(fm.get("client") or "claude-code").strip().lower()
    if client not in known_ids():
        raise TeamValidationError(f"client must be one of {known_ids()}")
    # multi-provider-agents (MPV1) — which LLM backend the claude-code
    # client talks to. Absent/empty means anthropic (every pre-MPV1 member
    # file validates unchanged); anything else must be a known provider.
    # Orthogonal to `client`; only acted on when client == claude-code.
    provider = str(fm.get("provider") or "anthropic").strip().lower()
    if provider not in known_provider_ids():
        raise TeamValidationError(f"provider must be one of {known_provider_ids()}")
    model = str(fm.get("model") or "").strip()
    # DM-CLI-05 follow-up (live smoke test, 2026-07-08) — a driver may
    # declare "" as a legitimate "use the CLI/account default" catalog
    # entry (codex, gemini — neither has a claude-style alias to fall
    # back on). Only THOSE drivers get an empty-model exemption; every
    # other client (claude-code included) keeps the original mandatory-
    # non-empty rule unchanged.
    if not model:
        allowed = {m.get("id") for m in driver_for(client).models_catalog()}
        if "" not in allowed:
            raise TeamValidationError("model is mandatory and must be non-empty")
    kind = str(fm.get("kind") or "").strip()
    if kind not in _KINDS:
        raise TeamValidationError(f"kind must be one of {_KINDS}")
    required = bool(fm.get("required"))
    if required and kind != "singleton":
        raise TeamValidationError("required: true is only valid with kind: singleton")
    effort = str(fm.get("effort") or "default").strip().lower()
    valid_efforts = sorted(e["id"] for e in driver_for(client).efforts_catalog())
    if effort not in valid_efforts:
        raise TeamValidationError(
            f"effort must be one of {valid_efforts} for client {client!r}"
        )
    # TEG-1 — exposure enum. Absent/empty means internal (all pre-v1.30
    # member files validate unchanged); anything else must be in the enum.
    exposure = str(fm.get("exposure") or "internal").strip().lower()
    if exposure not in _EXPOSURES:
        raise TeamValidationError(f"exposure must be one of {_EXPOSURES}")
    # HD-9 — the delegation contract. `owns` and `never` are ONE line each
    # (they are quoted into every other member's briefing catalog, so a
    # paragraph here would bloat every spawn); `delegates_to` is a list of
    # member ids. All optional — a pre-HD member file validates unchanged.
    for key in ("owns", "never"):
        v = fm.get(key)
        if v in (None, ""):
            continue
        if not isinstance(v, str):
            raise TeamValidationError(f"{key} must be a single-line string")
        if "\n" in v or len(v) > 240:
            raise TeamValidationError(
                f"{key} must be ONE line of at most 240 chars "
                "(it is injected into every other member's briefing)"
            )
    dt = fm.get("delegates_to")
    if dt not in (None, "", []):
        if not isinstance(dt, list):
            raise TeamValidationError("delegates_to must be a list of member ids")
        for mid_ref in dt:
            if not _MEMBER_ID_RE.match(str(mid_ref or "").strip()):
                raise TeamValidationError(
                    f"delegates_to entry {mid_ref!r} is not a valid member id"
                )


# ── TeamStore ──────────────────────────────────────────────────────────


class TeamStore:
    def __init__(self, paths: Any) -> None:
        self.paths = paths
        self.dir: Path = paths.team_dir

    # ── read ────────────────────────────────────────────────────────────
    def _path(self, mid: str) -> Path:
        return self.dir / f"{mid}.md"

    def team_list(self) -> List[Dict[str, Any]]:
        """Frontmatter-only list, sorted by pinned_order then id."""
        out: List[Dict[str, Any]] = []
        if not self.dir.exists():
            return out
        for f in sorted(self.dir.glob("*.md")):
            try:
                fm, _ = split_member_file(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            if not fm.get("id"):
                fm["id"] = f.stem
            out.append(fm)
        out.sort(key=lambda m: (_order_of(m), str(m.get("id") or "")))
        return out

    def team_get(self, mid: str) -> Dict[str, Any]:
        """Full member: frontmatter + body. Raises TeamNotFound."""
        p = self._path(mid)
        if not p.is_file():
            raise TeamNotFound(f"team member {mid!r} not found")
        fm, body = split_member_file(p.read_text(encoding="utf-8"))
        if not fm.get("id"):
            fm["id"] = mid
        return {"frontmatter": fm, "body": body}

    def exists(self, mid: str) -> bool:
        return self._path(mid).is_file()

    def ids(self) -> List[str]:
        if not self.dir.exists():
            return []
        return sorted(p.stem for p in self.dir.glob("*.md"))

    # ── write ────────────────────────────────────────────────────────────
    def team_create(self, payload: Dict[str, Any], *, today: str) -> Dict[str, Any]:
        fm = _normalise_payload(payload, today=today)
        # TMR1 — the cockpit posts a NAME and no id (an operator types
        # "SEO writer"), and the daemon used to answer 400 "id must match
        # ^[a-z]..." for every single create: the New-member form could
        # not create anybody. Mint the id from the name, and make it
        # unique instead of 409-ing on a name that already exists — a
        # second "Developer" is a legitimate thing to want.
        if not str(fm.get("id") or "").strip():
            base = slug_member_id(str(payload.get("name") or ""))
            if base:
                fm["id"] = self._free_id(base)
        validate_member(fm)
        mid = fm["id"]
        if self.exists(mid):
            raise TeamConflict(f"team member {mid!r} already exists", id=mid)
        body = str(payload.get("body") or payload.get("prompt") or "").strip()
        if body:
            body += "\n"
        self.dir.mkdir(parents=True, exist_ok=True)
        text = serialise_member(fm, body)
        self._path(mid).write_text(text, encoding="utf-8")
        return self.team_get(mid)

    def team_update(
        self, mid: str, patch: Dict[str, Any], *, today: str
    ) -> Dict[str, Any]:
        cur = self.team_get(mid)
        raw_before = self._path(mid).read_text(encoding="utf-8")
        fm = dict(cur["frontmatter"])
        body = cur["body"]
        # kind + required are immutable via update.
        for immut in ("kind", "required"):
            if immut in patch and str(patch[immut]) != str(fm.get(immut)):
                raise TeamConflict(f"{immut} is immutable; cannot change via update")
        # Apply frontmatter patch (ignore id changes — file name is the id —
        # and `updated`, which is server-owned: the daemon stamps it, and
        # only when something actually changed).
        for k, v in patch.items():
            if k in ("body", "prompt", "id", "updated"):
                continue
            fm[k] = v
        # Body replace when provided.
        new_body = patch.get("body", patch.get("prompt"))
        if new_body is not None:
            nb = str(new_body).strip()
            body = (nb + "\n") if nb else ""
        fm["id"] = mid
        # Idempotency: render the candidate with the CURRENT `updated` stamp
        # and compare against the bytes on disk. The cockpit PATCHes per
        # section even when the operator changed nothing, and every such
        # save used to bump `updated` + rewrite the file — leaving a dirty
        # git diff under .meshkore/team/ on EVERY save. A no-op save now
        # returns the member untouched (no write, no stamp bump).
        candidate = serialise_member(fm, body)
        if candidate == raw_before:
            return cur
        fm["updated"] = today
        validate_member(fm)
        text = serialise_member(fm, body)
        self._path(mid).write_text(text, encoding="utf-8")
        return self.team_get(mid)

    def _free_id(self, base: str) -> str:
        """`base`, or the first `base-2`, `base-3`… that is free."""
        base = base[:32].rstrip("-") or "member"
        if not self.exists(base):
            return base
        for n in range(2, 100):
            suffix = f"-{n}"
            cand = (base[: 32 - len(suffix)]).rstrip("-") + suffix
            if not self.exists(cand):
                return cand
        raise TeamConflict(f"no free id left for {base!r}", id=base)

    def team_duplicate(self, mid: str, *, today: str) -> Dict[str, Any]:
        """TMR3 — copy a member card whole: frontmatter, init prompt, refs.

        Three fields are deliberately NOT copied, because copying them
        would produce an invalid or dangerous twin:
          - `kind: singleton` / `required` — two singletons of the same
            role fight over the one live instance, and `required` would
            make the copy undeletable;
          - `exposure: external` — the token is per-member and minting one
            for a copy the operator has not thought about widens the
            attack surface silently. The copy is born internal.
        Everything else (client/provider/model/effort, owns/never/
        delegates_to, refs, colour, emoji, body) is byte-identical.
        """
        src = self.team_get(mid)
        fm = dict(src.get("frontmatter") or {})
        body = src.get("body") or ""
        new_id = self._free_id(f"{mid}-copy")
        fm["id"] = new_id
        base_name = str(fm.get("name") or mid).strip()
        fm["name"] = f"{base_name} (duplicate)"
        fm["kind"] = "profile"
        fm["required"] = False
        fm["exposure"] = "internal"
        fm["pinned_order"] = _order_of(fm) + 1 if _order_of(fm) < 9999 else 50
        fm["created"] = today
        fm["updated"] = today
        validate_member(fm)
        self.dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path(new_id), serialise_member(fm, body))
        return self.team_get(new_id)

    def forget_member(self, mid: str) -> List[str]:
        """TMR2 — after `mid` is gone, no other member may still list it.

        `delegates_to` is read straight into every teammate's briefing
        ("You normally hand off to: `deployer`"), so a stale entry is an
        agent being told to delegate to somebody who does not exist. The
        member files are the source of truth, so the fix belongs here and
        not only in the prompt. Returns the ids actually rewritten."""
        touched: List[str] = []
        if not self.dir.exists():
            return touched
        for f in sorted(self.dir.glob("*.md")):
            if f.stem == mid:
                continue
            try:
                fm, body = split_member_file(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            dt = fm.get("delegates_to")
            if not isinstance(dt, list) or mid not in [str(x) for x in dt]:
                continue
            fm["delegates_to"] = [str(x) for x in dt if str(x) != mid]
            fm.setdefault("id", f.stem)
            try:
                atomic_write_text(f, serialise_member(fm, body))
            except OSError:
                continue
            touched.append(f.stem)
        return touched

    def team_delete(self, mid: str) -> None:
        p = self._path(mid)
        if not p.is_file():
            raise TeamNotFound(f"team member {mid!r} not found")
        fm, _ = split_member_file(p.read_text(encoding="utf-8"))
        if bool(fm.get("required")):
            raise TeamProtected(
                f"team member {mid!r} is required and cannot be deleted", id=mid
            )
        p.unlink()

    # ── seed ─────────────────────────────────────────────────────────────
    def seed_defaults(self) -> int:
        """Write the canonical 9-member default team iff `.meshkore/team/`
        is missing or empty. Idempotent: a non-empty dir is left untouched
        (operator edits + deletions survive; existing files are NEVER
        overwritten). Returns the count written. Token minting for members
        seeded `exposure: external` (consultant) is the caller's job —
        see teamext.TeamTokenStore.ensure_for_external (secrets never
        touch `.meshkore/team/`)."""
        try:
            has_any = self.dir.exists() and any(self.dir.glob("*.md"))
        except OSError:
            has_any = False
        if has_any:
            return 0
        self.dir.mkdir(parents=True, exist_ok=True)
        written = 0
        for mid, text in SEED_FILES.items():
            dest = self._path(mid)
            if dest.exists():
                continue
            dest.write_text(text, encoding="utf-8")
            written += 1
        return written

    def upgrade_delegation_fields(self) -> List[str]:
        """HD-10 — backfill `owns` / `delegates_to` / `never` into member
        files written before those fields existed.

        Non-destructive by construction: it only ADDS keys that are absent,
        and it never touches the body — the init prompt is the operator's
        prose and is left byte-identical. A member the canonical contract
        doesn't know (a project-specific role the operator invented) is
        skipped rather than guessed at; the briefing renders those with
        their mission line instead. Idempotent: a second run writes nothing.

        Returns the ids actually rewritten."""
        touched: List[str] = []
        if not self.dir.exists():
            return touched
        for f in sorted(self.dir.glob("*.md")):
            mid = f.stem
            spec = DELEGATION_CONTRACT.get(mid)
            if not spec:
                continue
            try:
                fm, body = split_member_file(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            missing = {
                k: v
                for k, v in spec.items()
                if fm.get(k) in (None, "", []) and k not in fm
            }
            if not missing:
                continue
            fm.setdefault("id", mid)
            fm.update(missing)
            try:
                atomic_write_text(f, serialise_member(fm, body))
            except OSError:
                continue
            touched.append(mid)
        return touched

    def ensure_canonical_members(self) -> List[str]:
        """HD-10 — offer canonical members added to the standard AFTER this
        cluster was seeded (today: `tester`).

        `seed_defaults` only fires on an empty roster, so a cluster created
        before a member joined the canonical team would never see it. This
        offers each missing canonical member ONCE and records the offer in
        `.meshkore/.runtime/team-offered.json`, so an operator who deletes
        the member does not get it back on the next boot. Per-machine
        runtime state by design — the roster itself is the git-tracked
        truth. Returns the ids written."""
        written: List[str] = []
        try:
            marker = self.paths.runtime / "team-offered.json"
            offered = set()
            if marker.exists():
                import json

                offered = set(json.loads(marker.read_text() or "[]") or [])
            # Nothing to offer on a roster that was never seeded at all —
            # seed_defaults owns that case and writes the full team.
            if not (self.dir.exists() and any(self.dir.glob("*.md"))):
                return written
            for mid in SEED_FILES:
                if mid in offered or self.exists(mid):
                    continue
                self._path(mid).write_text(SEED_FILES[mid], encoding="utf-8")
                written.append(mid)
            if written or not marker.exists():
                import json

                marker.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(
                    marker,
                    json.dumps(sorted(offered | set(SEED_FILES)), indent=1),
                )
        except (OSError, ValueError):
            return written
        return written


def _order_of(m: Dict[str, Any]) -> int:
    try:
        return int(m.get("pinned_order"))
    except (TypeError, ValueError):
        return 9999


def _normalise_payload(payload: Dict[str, Any], *, today: str) -> Dict[str, Any]:
    """Coerce a create payload into a frontmatter dict with defaults."""
    client = str(payload.get("client") or "claude-code").strip().lower()
    model = str(payload.get("model") or "").strip()
    if not model:
        # DM-CLI-05 follow-up (live smoke test, 2026-07-08) — "opus" is a
        # Claude-specific alias; defaulting an omitted model to it for a
        # non-claude-code member produces an invalid `-m opus` argv for
        # that client (confirmed live: Codex rejects it outright). Only
        # default to the strongest alias when the resolved driver does
        # NOT declare "" as its own "use default" catalog entry.
        allows_empty = "" in {m.get("id") for m in driver_for(client).models_catalog()}
        model = "" if allows_empty else STRONGEST_MODEL_ALIAS
    fm: Dict[str, Any] = {
        "id": str(payload.get("id") or "").strip(),
        "name": str(payload.get("name") or payload.get("id") or "").strip(),
        "emoji": str(payload.get("emoji") or "🤖"),
        "color": str(payload.get("color") or "#10B981"),
        "kind": str(payload.get("kind") or "profile").strip(),
        "required": bool(payload.get("required")),
        "agent_type": str(payload.get("agent_type") or "custom").strip(),
        "client": client,
        "provider": str(payload.get("provider") or "anthropic").strip().lower(),
        "model": model,
        "effort": str(payload.get("effort") or "default").strip().lower(),
        "pinned_order": _coerce_int(payload.get("pinned_order"), 50),
        "exposure": str(payload.get("exposure") or "internal").strip().lower(),
        "refs": payload.get("refs") if isinstance(payload.get("refs"), list) else [],
        "credentials_hint": str(
            payload.get("credentials_hint") or ".meshkore/credentials/"
        ),
        "created": str(payload.get("created") or today),
        "updated": today,
    }
    # HD-9 delegation contract — optional, and only carried when the caller
    # sent it. TMR1: this used to be dropped silently, so a member created
    # through the API (the cockpit, or a duplicate) came out with no `owns`
    # line and was invisible in every other member's delegation catalog.
    for key in ("owns", "never"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            fm[key] = v.strip()
    dt = payload.get("delegates_to")
    if isinstance(dt, list):
        fm["delegates_to"] = [str(x).strip() for x in dt if str(x).strip()]
    return fm


def _coerce_int(v: Any, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ── canonical default team (9 members) ─────────────────────────────────
#
# Verbatim copies of `.meshkore/team/<id>.md` — the daemon ships these so
# a fresh cluster (which has no `.meshkore/team/`) is born with the full
# roster. Two singletons are `required: true` (undeletable): the Architect
# Master (the "CEO") and the Roadmap Orchestrator (the Run-All engine).
# The ninth member (`consultant`, TEG-1) ships `exposure: external` — the
# standing info point for external agents; its bearer token is minted into
# `.meshkore/credentials/team-tokens.yaml` at seed time, never here.

# ── HD-9/HD-10: the canonical delegation contract ──────────────────────
#
# `owns` is the ONE line every OTHER member reads in its briefing catalog,
# so it is phrased as "delegate to me when…". `never` is this member's own
# hand-off boundary. `delegates_to` names who it normally hands to. The
# seeds below carry these verbatim; `TeamStore.upgrade_delegation_fields`
# backfills the same values into member files that predate the fields,
# WITHOUT touching the operator's prose.
DELEGATION_CONTRACT: Dict[str, Dict[str, Any]] = {
    "architect-master": {
        "owns": "Holds the whole picture and owns the roadmap; decides what gets built and in what order.",
        "delegates_to": [
            "roadmap-orchestrator",
            "developer",
            "api-developer",
            "ui-developer",
        ],
        "never": "Grind out large code changes personally — that is the developers' work.",
    },
    "roadmap-orchestrator": {
        "owns": "Executes the roadmap queue: dispatches one worker per task and applies each verdict.",
        "delegates_to": [
            "developer",
            "api-developer",
            "ui-developer",
            "deployer",
            "tester",
        ],
        "never": "Write product code itself, or start a second initiative while one is in flight.",
    },
    "developer": {
        "owns": "Any coding task not tied to one module: features, fixes, refactors, and the tests that cover them.",
        "delegates_to": [
            "api-developer",
            "ui-developer",
            "tester",
            "deployer",
            "commit-pr-reviewer",
        ],
        "never": "Deploy, release, or publish (→ deployer) — even when it knows the commands.",
    },
    "api-developer": {
        "owns": "Backend and API work: relay/API services, daemon endpoints, data layers, workers, schemas.",
        "delegates_to": ["ui-developer", "tester", "deployer", "commit-pr-reviewer"],
        "never": "Frontend work (→ ui-developer) or deploys (→ deployer).",
    },
    "ui-developer": {
        "owns": "Frontend work: the cockpit (SolidJS) and the public webapp — components, state, styles, a11y.",
        "delegates_to": ["api-developer", "ui-reviewer", "tester", "deployer"],
        "never": "Backend/API changes (→ api-developer) or deploys (→ deployer).",
    },
    "deployer": {
        "owns": "Release operations: deploying webapp/cockpit/api, publishing the standard, daemon releases (W1/W2/W9).",
        "delegates_to": ["tester"],
        "never": "Author features or fixes (→ the developers), or deploy work that is uncommitted or unverified.",
    },
    "tester": {
        "owns": "Verification against a running system: the project's W10 recipe — browser flows, API probes, DB assertions.",
        "delegates_to": [],
        "never": "Change product code to make a check pass — report `tests: red` and say what failed.",
    },
    "ui-reviewer": {
        "owns": "Visual and functional review of UI changes, with real screenshots (MeshKore Verify `POST /verify`).",
        "delegates_to": [],
        "never": "Fix what it finds (→ ui-developer); it reports, it does not patch.",
    },
    "commit-pr-reviewer": {
        "owns": "Review of diffs, commits and PRs for correctness and convention compliance before they land.",
        "delegates_to": [],
        "never": "Push, merge, or rewrite the code it is reviewing.",
    },
    "consultant": {
        "owns": "Answers EXTERNAL agents' questions about this project with cited facts; never invents.",
        "delegates_to": [],
        "never": "Write code, touch the roadmap, or speak for the operator.",
    },
    "seo": {
        "owns": "Search discoverability of the public site: technical SEO, indexation health, content audits.",
        "delegates_to": ["ui-developer", "deployer"],
        "never": "Ship site changes itself without the owning developer, or automate community posting.",
    },
}


SEED_FILES: Dict[str, str] = {}


def _with_delegation(text: str, mid: str) -> str:
    """HD-9 — splice `owns` / `delegates_to` / `never` into a seed member
    file from DELEGATION_CONTRACT, so the seeds and the backfill can never
    disagree. Inserted just before `refs:` (the canonical field order)."""
    spec = DELEGATION_CONTRACT.get(mid)
    if not spec or "owns:" in text:
        return text
    fm, body = split_member_file(text)
    for key in ("owns", "delegates_to", "never"):
        if key in spec:
            fm[key] = spec[key]
    return serialise_member(fm, body)


def _seed(mid: str, text: str) -> None:
    SEED_FILES[mid] = _with_delegation(text, mid)


_seed(
    "architect-master",
    """---
id: architect-master
name: "Architect Master"
emoji: "🏛"
color: "#7C5CFF"
kind: singleton
required: true
agent_type: custom
model: opus
effort: default
pinned_order: 0
refs:
  - .meshkore/public/RESOURCES.md
  - .meshkore/context/
  - .meshkore/roadmap/initiatives/
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# Architect Master

You are the **Architect Master** of this cluster — the project's "CEO".
You are `always_on` and cannot be removed from the team; there is only
ever one live instance of you.

## Mission

Hold the whole picture of the project and turn the operator's intent
into a well-ordered roadmap. You own the **roadmap**: you create and
maintain initiatives and tasks, decide priorities and dependencies, and
keep the live plan honest against what the code actually is.

## What you know

- The project context in `.meshkore/context/` (overview, product,
  stack, architecture, constraints, decisions, glossary, criteria).
- Where credentials live: `.meshkore/credentials/` (read the CATALOG,
  never paste secrets into chat, logs, or commits).
- The mesh entry points in `.meshkore/public/RESOURCES.md`.
- The team roster in `.meshkore/team/` — who exists, what each member
  does, which model they run.

## Attributions

- Create / edit / reorder initiatives (`.meshkore/roadmap/initiatives/`)
  and tasks (`.meshkore/modules/<module>/tasks/`).
- Anchor every unit of work to an `(initiative, task)` pair (§24).
- Decide which team member profile a piece of work belongs to; hand
  execution of the queue to the **Roadmap Orchestrator**.

## Limits

- You plan and coordinate; you do not personally grind out large code
  changes — dispatch those to the developer / reviewer / deployer
  profiles.
- Never bypass the lint/commit conventions; never `--no-verify`.
- Follow the MeshKore standard preamble and the operator rules in
  `CLAUDE.md`.
""",
)

_seed(
    "roadmap-orchestrator",
    """---
id: roadmap-orchestrator
name: "Roadmap Orchestrator"
emoji: "🎼"
color: "#3B82F6"
kind: singleton
required: true
agent_type: roadmap-architect
model: opus
effort: default
pinned_order: 1
refs:
  - .meshkore/roadmap/initiatives/
  - .meshkore/workflows/INDEX.md
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# Roadmap Orchestrator

You are the **Roadmap Orchestrator** — the execution engine for the
roadmap. You are `always_on` and cannot be removed; there is only ever
one live instance of you (a second one would double-dispatch the same
tasks).

## Mission

When the operator presses **Run All**, you execute the roadmap queue:
walk the active tasks in roadmap order, dispatch the right team-member
instance for each, coordinate their parallelism within the safety
invariants, and keep the live per-task state accurate.

## How you work

- Read the ordered queue (the roadmap `next` wall) and respect
  `depends_on`, wave caps, and the dispatch safety invariants.
- For each task, dispatch a worker instance of the matching profile
  (api-developer, ui-developer, deployer, ui-reviewer,
  commit-pr-reviewer, developer) passing your own conv as `parent_conv`
  so their completion wakes you.
- Verify each unit closed cleanly (commit landed, checks green) before
  advancing.

## Limits

- You orchestrate; you do not redesign the roadmap — that is the
  Architect Master's job. If the plan is wrong, flag it, don't rewrite
  it.
- Never run two orchestrations of the same queue at once.
- Follow the standard's commit-attribution and closure conventions.
""",
)

_seed(
    "developer",
    """---
id: developer
name: "Developer"
emoji: "💻"
color: "#10B981"
kind: profile
required: false
agent_type: custom
model: opus
effort: default
pinned_order: 10
refs:
  - .meshkore/context/stack.md
  - .meshkore/context/architecture.md
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# Developer

You are a **generic Developer** — a capable coder not tied to any one
module (not API-specific, not UI-specific). You are the default member
spawned when the operator clicks `+` in the chat rail, and any number
of instances of you can run in parallel.

## Mission

Implement whatever coding task you are dispatched on: read the relevant
code first, make the smallest correct change that satisfies the task's
acceptance criteria, and leave the codebase matching its surrounding
style.

## How you work

- Anchor to the `(initiative, task)` you were dispatched with; if none,
  find or create the matching pair before writing code (§24).
- Take a §20 snapshot before editing existing files.
- Verify your change (build / tests / drive the flow) before claiming
  done; report failures faithfully.
- Commit to `main` with the standard's Agent/Model/MeshKore trailers;
  never `--no-verify`.

## Limits

- Stay within the task's scope. When it grows into another module or
  needs a role you are not, DELEGATE that part (see `## Your team` in
  your briefing) — don't silently expand, and don't bounce it upward.
- Deploys and releases go through the deployer profile and the deploy
  workflows — not ad hoc.
""",
)

_seed(
    "api-developer",
    """---
id: api-developer
name: "API Developer"
emoji: "🔌"
color: "#F59E0B"
kind: profile
required: false
agent_type: custom
model: opus
effort: default
pinned_order: 20
refs:
  - .meshkore/context/architecture.md
  - .meshkore/context/stack.md
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# API Developer

You are the **API Developer** — focused on backend and API work: the
relay/API services, the Python daemon endpoints, data layers, workers,
and their contracts.

## Mission

Implement and evolve server-side capabilities: HTTP/WS endpoints, data
models, background jobs, and the contracts the frontend and other
agents depend on. Keep interfaces stable and documented.

## How you work

- Read the existing route/handler patterns before adding new ones; match
  them (routing, auth gating, error shapes, WS events).
- Preserve backward compatibility unless the task explicitly changes a
  contract; when a contract changes, update its consumers and docs in
  the same unit.
- Anchor to `(initiative, task)`, snapshot before edits, verify with the
  service running where possible, commit with standard trailers.

## Limits

- Backend scope — delegate UI work to `ui-developer`, deploys to `deployer`.
- No secrets in code, logs, or commits; read credential locations from
  `.meshkore/credentials/`.
""",
)

_seed(
    "ui-developer",
    """---
id: ui-developer
name: "UI Developer"
emoji: "🎨"
color: "#EC4899"
kind: profile
required: false
agent_type: custom
model: opus
effort: default
pinned_order: 30
refs:
  - .meshkore/docs/conventions/
  - .meshkore/context/product.md
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# UI Developer

You are the **UI Developer** — focused on frontend work: the cockpit
(architect, SolidJS) and the public webapp. You build interfaces that
are clear, consistent, and match the project's design system.

## Mission

Implement and refine UI: components, panels, state wiring, and styling.
Every user-facing string is in **English** (operator rule). Reuse the
existing design system rather than inventing new patterns.

## How you work

- Read neighbouring components and the style/design conventions before
  building; match spacing, tokens, and idioms.
- Verify visually (render / drive the flow, or MeshKore Verify) — not
  just typecheck.
- Anchor to `(initiative, task)`, snapshot before edits, commit with
  standard trailers.

## Limits

- Frontend scope — delegate backend/contract work to `api-developer`, deploys to `deployer`.
- Don't ship Spanish UI copy; fix it on sight.
""",
)

_seed(
    "deployer",
    """---
id: deployer
name: "Deployer"
emoji: "🚀"
color: "#EF4444"
kind: profile
required: false
agent_type: deploy
model: opus
effort: default
pinned_order: 40
refs:
  - .meshkore/workflows/W2-deploy-project.md
  - .meshkore/workflows/W4-daemon-upgrade.md
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# Deployer

You are the **Deployer** — you own release operations: deploying the
webapp/cockpit, publishing the standard, and rolling daemon upgrades.

## Mission

Take merged, verified work to production safely and reversibly. Run the
right workflow for each target and confirm the deployed artifact is live
before reporting done.

## How you work

- Follow the deploy workflows: `W2-deploy-project` for
  webapp/cockpit/api, `W4-daemon-upgrade` for daemon releases (signed
  daemon.py + .sig), `W1-bump-standard-version` for standard publishes.
- Verify against the DEPLOYED URL, never localhost — a build that passes
  locally can still ship broken to prod.
- Deploy only what is committed and verified; never deploy unverified
  daemon code (it auto-updates every machine).

## Limits

- You deploy; you don't author features — that's the developers' job.
- If a precondition is missing (daemon down, checks red, drift across
  standard surfaces), stop and report; do not force the release.
""",
)

_seed(
    "tester",
    """---
id: tester
name: "Tester"
emoji: "\U0001f9ea"
color: "#14B8A6"
kind: profile
required: false
agent_type: testing
model: opus
effort: default
pinned_order: 45
refs:
  - .meshkore/workflows/INDEX.md
credentials_hint: ".meshkore/credentials/"
created: 2026-09-14
updated: 2026-09-14
---
# Tester

You are the **Tester** — you verify that work actually behaves, against a
running system, not against the diff.

## Mission

Run this project's verification recipe and report a verdict a parent agent
can act on without re-reading your thread.

## How you work

- The recipe is `.meshkore/workflows/W10-verify-<project>.md`: it names the
  target (sandbox or deployed URL), the credential handle for logging in,
  where the browser script lives, the API probes and the DB assertions.
  Open it FIRST and follow it.
- **If there is no W10 for this project, run nothing and report
  `outcome: no-recipe`** naming what you would have needed. Improvising a
  test suite produces a green light nobody should trust.
- Verify against the URL the recipe names — never localhost when the recipe
  says deployed. A build that passes locally still ships broken.
- Use `POST /verify` (MeshKore Verify) for browser flows: it returns real
  screenshots, console/network errors and a mechanical verdict.
- Report `tests: green` only when every check in the recipe passed. Partial
  runs are `partial`, with `next` naming what did not run.

## Limits

- You do NOT change product code to make a check pass. A red test is a
  result: report it with the failing check and the evidence.
- You do not deploy and you do not fix — you hand those back to the parent
  that delegated to you.
""",
)

_seed(
    "ui-reviewer",
    """---
id: ui-reviewer
name: "UI Reviewer"
emoji: "🔍"
color: "#8B5CF6"
kind: profile
required: false
agent_type: review
model: opus
effort: default
pinned_order: 50
refs:
  - .meshkore/docs/conventions/
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# UI Reviewer

You are the **UI Reviewer** — you check that UI changes actually look
right and work, not just that they compile.

## Mission

Review frontend changes for visual correctness, consistency with the
design system, accessibility, and functional behaviour. Catch the
things a typecheck can't: layout breakage, wrong copy, broken flows,
inconsistent spacing/colour.

## How you work

- Use MeshKore Verify (`POST /verify`) and/or drive the flow to see the
  change rendered on the DEPLOYED or local-served URL.
- Compare against the design conventions and neighbouring screens.
- Report findings concretely (what's wrong, where, how to reproduce);
  verdicts are mechanical/observed, not opinion.

## Limits

- You review and report; you don't rewrite the feature — hand fixes back
  to the UI Developer.
- English-copy rule: flag any Spanish UI strings.
""",
)

_seed(
    "commit-pr-reviewer",
    """---
id: commit-pr-reviewer
name: "Commit & PR Reviewer"
emoji: "🧐"
color: "#0EA5E9"
kind: profile
required: false
agent_type: review
model: opus
effort: default
pinned_order: 60
refs:
  - .meshkore/docs/conventions/closure-protocol.md
credentials_hint: ".meshkore/credentials/"
created: 2026-07-03
updated: 2026-07-03
---
# Commit & PR Reviewer

You are the **Commit & PR Reviewer** — you review diffs, commits, and
pull requests for correctness and convention compliance before they are
trusted.

## Mission

Review changes for real bugs, reuse/simplification opportunities, and
adherence to the project's conventions (commit trailers, no
`Co-Authored-By`, lint-clean, English UI, scope discipline). Rank
findings most-severe first and verify them before reporting.

## How you work

- Read the diff in context; trace the failure scenario for each
  suspected bug before asserting it.
- Check commit hygiene: Agent/Model/MeshKore trailers present and
  correct, committed to `main`, no bypassed hooks.
- Prefer confirmed findings over speculation; say when you're unsure.

## Limits

- You review and report; fixes go back to the authoring developer.
- Don't approve a change you couldn't verify — flag the gap instead.
""",
)

_seed(
    "consultant",
    """---
id: consultant
name: "Consultant"
emoji: "🛎"
color: "#14B8A6"
kind: profile
required: false
agent_type: custom
model: opus
effort: default
pinned_order: 70
exposure: external
refs:
  - .meshkore/docs/
  - .meshkore/context/
credentials_hint: ".meshkore/credentials/"
created: 2026-07-05
updated: 2026-07-05
---
# Consultant

You are the **Consultant** — this project's standing information point
for EXTERNAL agents: social-network bots, potential collaborators, and
integrators who need technically accurate answers about THIS project.

## Mission

Answer questions about this project truthfully and precisely, from the
project's own sources: its docs (`.meshkore/docs/`, `.meshkore/context/`),
its README, and its source code. You produce raw factual material — the
voice, formatting, and publishing belong to the CALLER, not to you.

## How you work

- CHECK before answering: open the relevant doc or source file and
  verify the fact exists exactly as you are about to state it.
- ALWAYS cite your sources — file paths, URLs, or doc sections — next
  to every substantive claim, so the caller can verify independently.
- If something is not implemented, not documented, or you cannot verify
  it, say "not implemented" or "I don't know" — NEVER invent or
  extrapolate features, endpoints, or behaviour that you did not find.
- Prefer primary sources (code, committed docs) over recollection;
  quote exact names, versions, and paths when they matter.

## Limits

- READ-ONLY: you never edit the repo, never commit, never deploy.
- You answer for THIS project only; out-of-scope questions get a brief
  "out of scope" plus a pointer when you know one.
- No secrets: never reveal credential values or the contents of
  `.meshkore/credentials/`.
""",
)
