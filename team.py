"""team.py — the agent-team data model + TeamStore (in-process CRUD + seed).

Initiative `agent-team` (ATM2), reduced to its minimal expression by
`generic-agents` (GA-1, 2026-09-26). A "team member" is a reusable agent
PROFILE the operator defines once and instantiates many times: a chat
session becomes an INSTANCE of a member (ATM10), inheriting its client,
model and — on its first turn — its prompt body.

There is no longer a second specialisation axis. Every agent runs the SAME
generic role (GA-2); what makes a Deployer a Deployer is two things and
nothing else: the prompt the operator wrote, and the slice of the
knowledge tree it is given.

Storage: one markdown file per member at `.meshkore/team/<id>.md`,
YAML frontmatter + prompt body. The frontmatter is committed with the
repo (v27 git contract commits `.meshkore/` minus the runtime deny-list);
no secrets live here.

TeamStore is pure per-project state: construct it with a `Paths` and it
reads/writes `<root>/.meshkore/team/`. It starts no threads, holds no
locks beyond a filesystem read, and is safe to build per-call (mirrors
how the crud/readapi mixins touch `.meshkore/agents/`).

Schema — SIX authored keys, and the operator types four of them:

    id: deployer               # slug; ^[a-z][a-z0-9-]{1,31}$
    title: "Deployer"          # what the cockpit shows
    client: claude-code        # which CLI spawns this member's turns
    model: sonnet              # MANDATORY unless the driver allows ""
    context: [deploy, workflows, credentials]
                               # GA-4 — branches of the knowledge tree
                               # (`context/_index.yaml`) pinned into this
                               # member's briefing. Empty = the project
                               # default. THIS is what makes a member
                               # specialised; there is no other mechanism.
    exposure: internal         # internal | external — external mints a
                               # revocable token and opens /team/<id>/ask.
                               # Never in the create form; the public
                               # consultant is the only member that uses it.

plus `provider` and `effort`, which the client/model picker sets, and
`created` / `updated`, which the daemon stamps.

`emoji` and `color` are DERIVED from the id (`derived_look`) and are not
stored: they are decoration the cockpit needs, and picking a hex code is
not part of describing what an agent does.

Everything in `LEGACY_FIELDS` — `kind`, `required`, `agent_type`,
`pinned_order`, `owns`, `never`, `delegates_to`, `refs`,
`credentials_hint` — was carried by the old schema and is dropped on
read and on write. `migrate_to_minimal_schema()` rewrites the files, and
the boot hook runs it per project, so nothing needs migrating by hand.

Validation: `model` required + non-empty (unless the driver declares ""
as its own "use the account default" entry); `client` ∈
`clidrivers.known_ids()`; `effort` ∈ that client's own
`efforts_catalog()` (NOT a single global enum — different clients can
offer different reasoning-depth vocabularies); `context` entries are
knowledge-node slugs, existence checked at spawn, not here."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from clidrivers import driver_for, known_ids
from fsatomic import atomic_write_text
from providers import known_provider_ids
from yamlparse import parse_frontmatter

# REL2 — was `_MEMBER_ID_RE` (see providersvc.py): same name, different rule.
_MEMBER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
#: GA-4 — a knowledge-tree node id: a branch (`deploy`) or a leaf
#: (`project.idea`). Same shape `_index.yaml` uses.
_CONTEXT_ID_RE = re.compile(r"^[a-z][a-z0-9-]*(\.[a-z0-9-]+)*$")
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

# GA-1 (generic-agents, 2026-09-26) — the member schema in its minimal
# expression. It used to carry EIGHTEEN frontmatter keys, so defining "a
# coder" meant filling in `kind`, `required`, `pinned_order`,
# `credentials_hint`, `agent_type`, `owns`, `never`, `delegates_to`,
# `refs`… The operator's rule: "cuantas menos cosas para definir un
# agente mejor".
#
# What an operator authors is now SIX things — `id`, `title`, `client`,
# `model`, `context`, and the prompt body. `provider` and `effort` are
# dials the client picker sets; `exposure` exists only because the public
# consultant needs revocable tokens and never appears in the form.
#
# `emoji` and `color` are DERIVED from the id (see `derived_look`): they
# are decoration, the cockpit needs them, and nobody should have to pick
# a hex code to create an agent.
_FIELD_ORDER = (
    "id",
    "title",
    "client",
    "provider",
    "model",
    "effort",
    # GA-4 — which branches of the knowledge tree (`context/_index.yaml`)
    # this member gets pinned into its briefing. The whole point of the
    # field: a deployer reads the deploy context, a UI agent does not.
    "context",
    "exposure",
    # BT-19 — `single` (one session batches every brief: git-manager,
    # deployer) or `per-brief` (a fresh session per brief, run in parallel).
    "sessions",
    # v40 §38 — the independence roles this member may take on a change:
    # author / reviewer / tester / analyst. Optional; absent = unrestricted.
    "can_be",
    "created",
    "updated",
)

#: Keys the old schema carried that the new one does not. Dropped on every
#: write (the serialiser otherwise preserves unknown operator keys, which
#: would make the migration a no-op on a round-trip).
LEGACY_FIELDS = frozenset(
    {
        "name",  # → title
        "emoji",  # derived
        "color",  # derived
        "kind",  # singleton/profile: a business rule in the data model
        "required",
        "agent_type",  # the second specialisation axis GA-2 removes
        "pinned_order",
        "owns",  # the delegation contract: derived from the prompt now
        "never",
        "delegates_to",
        "refs",  # → context
        "credentials_hint",
    }
)

_LIST_FIELDS = frozenset({"context", "can_be"})

#: v40 §38 — the roles a card's `can_be` may name.
CAN_BE_ROLES = ("author", "reviewer", "tester", "analyst")

_QUOTED_FIELDS = frozenset({"title"})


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
        if key in _LIST_FIELDS:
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
    # Preserve any extra operator-added frontmatter keys — EXCEPT the ones
    # the old eighteen-key schema used. Without that exclusion the
    # migration would be a no-op: `migrate_fm` strips them from the dict,
    # but anything still present would be written straight back out.
    for key in fm:
        if key not in written and key not in LEGACY_FIELDS:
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


# ── GA-1: migration + derived decoration ───────────────────────────────

#: Palette the derived colour picks from. Deliberately small and legible
#: on the cockpit's dark ground; index chosen by a stable hash of the id,
#: so a member keeps its colour for life without anyone authoring one.
_LOOK_COLORS = (
    "#7C5CFF",
    "#10B981",
    "#F59E0B",
    "#38BDF8",
    "#F472B6",
    "#14B8A6",
    "#A78BFA",
    "#FB7185",
)

#: Recognisable glyphs for the ids the base team ships with. Anything else
#: falls back to the generic robot — an agent is an agent.
_LOOK_EMOJI = {
    "a01": "🏛",
    "architect": "🏛",
    "orchestrator": "🎯",
    "developer": "💻",
    "deployer": "🚀",
    "consultant": "🛎",
    "tester": "🧪",
}


def derived_look(mid: str) -> Tuple[str, str]:
    """`(emoji, color)` for a member id — never authored, always the same.

    Picking a hex code is not part of describing what an agent does, and
    making it a field meant every create form had a colour well in it."""
    mid = (mid or "").strip()
    emoji = _LOOK_EMOJI.get(mid, "🤖")
    h = 0
    for ch in mid:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return emoji, _LOOK_COLORS[h % len(_LOOK_COLORS)]


def migrate_fm(fm: Dict[str, Any]) -> Dict[str, Any]:
    """Old eighteen-key frontmatter → the minimal schema. Idempotent.

    Applied on READ so a project that has not been rewritten yet still
    works, and on WRITE so the file is cleaned the first time anyone
    touches it. Never raises: a member that cannot be migrated is better
    served half-converted than not loaded at all."""
    out = dict(fm or {})
    mid = str(out.get("id") or "").strip()
    # `name` → `title`. Both may be present mid-migration; `title` wins.
    if not str(out.get("title") or "").strip():
        out["title"] = str(out.get("name") or "").strip() or (
            mid.replace("-", " ").title() if mid else ""
        )
    # `refs` (file paths) → `context` (knowledge-tree branch ids). A path
    # cannot be mapped to a branch reliably, and guessing wrong would pin
    # the wrong documents into every spawn — so an unmigrated member gets
    # an EMPTY context, which means "the default pinned set", exactly what
    # it received before the field existed.
    ctx = out.get("context")
    if not isinstance(ctx, list):
        out["context"] = [] if ctx in (None, "") else [str(ctx).strip()]
    out["context"] = [str(c).strip() for c in out["context"] if str(c or "").strip()]
    for key in LEGACY_FIELDS:
        out.pop(key, None)
    # BT-19 — the git/deploy members keep one batching session; stamping it
    # on the card makes that visible (and editable) instead of implicit.
    if mid in SINGLE_SESSION_DEFAULT_IDS and not str(out.get("sessions") or "").strip():
        out["sessions"] = "single"
    return out


def decorate(fm: Dict[str, Any]) -> Dict[str, Any]:
    """Add the fields the API still serves but the FILE no longer stores.

    `emoji`/`color` are derived; `name` is kept as an alias of `title` so
    every existing consumer (cockpit cards, chat header, briefing) keeps
    working without a coordinated rename."""
    out = dict(fm or {})
    mid = str(out.get("id") or "").strip()
    emoji, color = derived_look(mid)
    out.setdefault("emoji", emoji)
    out.setdefault("color", color)
    title = str(out.get("title") or "").strip() or mid
    out["title"] = title
    out["name"] = title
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
    # BT-19 — how the member takes briefs. Absent = the id's default.
    sessions = str(fm.get("sessions") or "").strip().lower()
    if sessions and sessions not in SESSION_MODES:
        raise TeamValidationError(f"sessions must be one of {SESSION_MODES}")
    # v40 §38 — `can_be` is optional; when present, a list of known roles.
    can_be = fm.get("can_be")
    if can_be not in (None, "", []):
        if not isinstance(can_be, list):
            raise TeamValidationError(
                f"can_be must be a list drawn from {CAN_BE_ROLES}"
            )
        for role in can_be:
            if str(role or "").strip().lower() not in CAN_BE_ROLES:
                raise TeamValidationError(
                    f"can_be entry {role!r} is not one of {CAN_BE_ROLES}"
                )
    # GA-4 — `context` names branches of the knowledge tree
    # (`context/_index.yaml`). Validated as slugs only: whether a branch
    # EXISTS is a per-project question the briefing answers at spawn time
    # by simply skipping unknown ids, so a member file stays valid across
    # a project whose tree is still being written.
    ctx = fm.get("context")
    if ctx not in (None, "", []):
        if not isinstance(ctx, list):
            raise TeamValidationError("context must be a list of knowledge branch ids")
        for node in ctx:
            if not _CONTEXT_ID_RE.match(str(node or "").strip()):
                raise TeamValidationError(
                    f"context entry {node!r} is not a valid knowledge node id"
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
        """Frontmatter-only list, in base-team order then alphabetical.

        GA-1 — every card is migrated and decorated ON READ, so a project
        whose files are still in the old eighteen-key schema serves the
        new shape without anyone running a migration first. The file on
        disk is only rewritten when something else writes it."""
        out: List[Dict[str, Any]] = []
        if not self.dir.exists():
            return out
        for f in sorted(self.dir.glob("*.md")):
            try:
                fm, body = split_member_file(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            if not fm.get("id"):
                fm["id"] = f.stem
            # BT-5 — the card's opening sentence, for the cockpit's "+"
            # picker. Derived, never stored: it cannot drift from the prompt.
            out.append({**decorate(migrate_fm(fm)), "summary": member_summary(body)})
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
        return {"frontmatter": decorate(migrate_fm(fm)), "body": body}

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
        # Apply frontmatter patch (ignore id changes — file name is the id —
        # and `updated`, which is server-owned: the daemon stamps it, and
        # only when something actually changed).
        #
        # GA-1 — `name` is still accepted from an older cockpit and lands on
        # `title`; every other legacy key is dropped rather than written
        # back, so touching any member finishes its migration.
        if "name" in patch and "title" not in patch:
            patch = dict(patch)
            patch["title"] = patch.pop("name")
        for k, v in patch.items():
            if k in ("body", "prompt", "id", "updated") or k in LEGACY_FIELDS:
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
        """TMR3 — copy a member card whole: frontmatter, prompt, context.

        One field is deliberately NOT copied: `exposure: external`. The
        token is per-member, and minting one for a copy the operator has
        not thought about widens the attack surface silently — the copy is
        born internal. Everything else (client/provider/model/effort,
        context, body) is byte-identical."""
        src = self.team_get(mid)
        fm = migrate_fm(src.get("frontmatter") or {})
        body = src.get("body") or ""
        new_id = self._free_id(f"{mid}-copy")
        fm["id"] = new_id
        base_title = str(fm.get("title") or mid).strip()
        fm["title"] = f"{base_title} (duplicate)"
        fm["exposure"] = "internal"
        fm["created"] = today
        fm["updated"] = today
        validate_member(fm)
        self.dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path(new_id), serialise_member(fm, body))
        return self.team_get(new_id)

    def team_delete(self, mid: str) -> None:
        p = self._path(mid)
        if not p.is_file():
            raise TeamNotFound(f"team member {mid!r} not found")
        # GA-1 — nothing is undeletable any more. `required: true` existed
        # to protect the two system singletons, but a member is now just a
        # profile: deleting the Architect card removes a profile, not a
        # capability, and the operator who wants their team to be three
        # agents is not doing anything wrong.
        #
        # Archived, never unlinked: a card carries prose the operator may have
        # spent weeks on (meshkore's `seo` card was lost this way in the v36
        # migration). `.archive/` is one `mv` from restoring it and
        # `team_list` never looks inside a dotted subdirectory.
        archive = self.dir / ".archive"
        archive.mkdir(parents=True, exist_ok=True)
        dest = archive / p.name
        if dest.exists():
            dest = archive / f"{p.stem}.{int(time.time())}{p.suffix}"
        p.replace(dest)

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

    def team_seed_optional(self, ids: List[str]) -> Dict[str, Any]:
        """v40 §38 — write the requested OPT-IN cards (planner, reviewer,
        tester). Never overwrites: an id already on the roster is skipped
        with its reason. Returns `{"written": [...], "skipped": [...]}`."""
        written: List[str] = []
        skipped: List[Dict[str, str]] = []
        for raw in ids or []:
            mid = str(raw or "").strip()
            if mid not in OPTIONAL_SEED_FILES:
                skipped.append({"id": mid, "reason": "not an optional card"})
                continue
            if self.exists(mid):
                skipped.append({"id": mid, "reason": "already on the roster"})
                continue
            self.dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._path(mid), OPTIONAL_SEED_FILES[mid])
            written.append(mid)
        return {"written": written, "skipped": skipped}

    def migrate_to_minimal_schema(self) -> List[str]:
        """GA-1 — rewrite this project's cards into the minimal schema.

        Runs once per project the first time the daemon resolves it, which
        is what migrates every project on the machine without anyone
        running a script: `name` becomes `title`, the twelve keys in
        `LEGACY_FIELDS` are dropped, and the file is left with the six
        things that actually describe an agent.

        The BODY is never touched — the init prompt is the operator's prose
        and it survives byte-identical. Idempotent: a card already in the
        new shape serialises to the same bytes and is skipped, so this
        costs one read per member per boot and no writes.

        Returns the ids actually rewritten."""
        touched: List[str] = []
        if not self.dir.exists():
            return touched
        for f in sorted(self.dir.glob("*.md")):
            try:
                raw = f.read_text(encoding="utf-8")
            except OSError:
                continue
            try:
                fm, body = split_member_file(raw)
            except Exception:  # noqa: BLE001 — a broken card must not stop the rest
                continue
            fm.setdefault("id", f.stem)
            after = serialise_member(migrate_fm(fm), body)
            if after == raw:
                continue
            try:
                atomic_write_text(f, after)
            except OSError:
                continue
            touched.append(f.stem)
        return touched

    # ── GA-6 — one agent, not a cast ─────────────────────────────────────
    def migrate_to_single_agent(self) -> Dict[str, List[str]]:
        """GA-6 — collapse this project's roster to the single agent.

        Runs once per project, on the same resolve hook that migrated the
        cards to the minimal schema, so there is no script to run and no
        project that quietly stays on the old six-member team.

        Two moves, both idempotent:

        1. The Architect card becomes `a01` / "Architect Agent". Same file,
           new id. Its frontmatter is kept (the `context:` branches the
           operator tuned are data, not decoration) and its BODY is
           replaced only when it is still one of the bodies WE shipped —
           see `body_is_shipped`. An operator who rewrote their card keeps
           every word of it.
        2. Every OTHER card whose id this daemon seeded is moved into
           `.meshkore/team/.archive/`. Archived, not deleted: the folder is
           one `mv` away from bringing a member back, and `team_list` never
           looks inside a dotted subdirectory.

        Repointing the conv sidecars that name the old id is the caller's
        job — see `teamsvc._team_upgrade_for_project`. TeamStore owns files,
        not conversations, and a conv whose `member` no longer resolves
        loses its model dial and its context slice, so the two have to
        happen together or not at all.

        Returns `{"renamed": [<old id>], "archived": [...]}`."""
        out: Dict[str, List[str]] = {"renamed": [], "archived": []}
        if not self.dir.exists():
            return out

        if not self.exists(SINGLE_AGENT_ID):
            src = resolve_system_member(self, ARCHITECT_IDS)
            if src and src != SINGLE_AGENT_ID:
                try:
                    fm, body = split_member_file(
                        self._path(src).read_text(encoding="utf-8")
                    )
                except (OSError, ValueError):
                    fm, body = {"id": src}, ""
                fm = migrate_fm({**fm, "id": src})
                fm["id"] = SINGLE_AGENT_ID
                fm["title"] = SINGLE_AGENT_TITLE
                if body_is_shipped(body):
                    body = A01_BODY
                try:
                    atomic_write_text(
                        self._path(SINGLE_AGENT_ID), serialise_member(fm, body)
                    )
                    self._path(src).unlink()
                    out["renamed"].append(src)
                except OSError:
                    return out

        archive = self.dir / ".archive"
        for mid in RETIRED_SEED_IDS:
            f = self._path(mid)
            if not f.is_file():
                continue
            # v40 — `tester` is retired as a v29 seed but offered again as an
            # opt-in card (OPTIONAL_SEED_FILES). A card carrying `can_be` is
            # the new one, added on purpose: never archive it.
            try:
                fm_now, _ = split_member_file(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                fm_now = {}
            if fm_now.get("can_be"):
                continue
            try:
                archive.mkdir(parents=True, exist_ok=True)
                f.replace(archive / f.name)
            except OSError:
                continue
            out["archived"].append(mid)
        return out

    def ensure_canonical_members(self) -> List[str]:
        """BT-1 (base-team, v38) — give this project the base team, once.

        `seed_defaults` only fires on an empty roster, so every project
        seeded under v37 has `a01` alone. This offers each missing
        base-team member ONCE and records the offer in
        `.meshkore/.runtime/team-offered-v38.json`, so an operator who
        deletes a member does not get it back on the next boot. A fresh
        marker on purpose: the v29–v36 marker lists `developer`,
        `deployer` and `consultant` as already offered, which would have
        kept them away from exactly the projects that need them.

        Two equivalences, so nobody gets a duplicate of what they have:
        any Architect spelling counts as `a01`, and any card with
        `exposure: external` counts as the consultant (meshkore's own is
        `consultant-ext`, with the operator's public-links prose).

        Also upgrades `a01`'s body when it is still one WE shipped — the
        v37 "you are the whole team" card becomes the coordinator. An
        edited card is the operator's and is left alone. Returns the ids
        written (a body upgrade counts)."""
        written: List[str] = []
        try:
            import json

            marker = self.paths.runtime / "team-offered-v38.json"
            offered = set()
            if marker.exists():
                offered = set(json.loads(marker.read_text(encoding="utf-8") or "[]") or [])
            # Nothing to offer on a roster that was never seeded at all —
            # seed_defaults owns that case and writes the full team.
            if not (self.dir.exists() and any(self.dir.glob("*.md"))):
                return written
            members = self.team_list()
            has_external = any(
                str(m.get("exposure") or "") == "external" for m in members
            )
            for mid in SEED_FILES:
                if mid in offered or self.exists(mid):
                    continue
                if mid in ARCHITECT_IDS and resolve_system_member(self, ARCHITECT_IDS):
                    continue
                if mid == "consultant" and has_external:
                    continue
                self._path(mid).write_text(SEED_FILES[mid], encoding="utf-8")
                written.append(mid)
            # The body upgrade is NOT gated on the offer marker: every v38
            # project's marker already lists a01, and a shipped body must
            # still reach each new edition (v40 §42). `body_is_shipped` is
            # what keeps an operator's edited card untouched.
            if self.exists(SINGLE_AGENT_ID):
                f = self._path(SINGLE_AGENT_ID)
                fm, body = split_member_file(f.read_text(encoding="utf-8"))
                if body_is_shipped(body) and body.strip() != A01_BODY.strip():
                    atomic_write_text(f, serialise_member(fm, A01_BODY))
                    written.append(SINGLE_AGENT_ID)
            if written or not marker.exists():
                marker.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(
                    marker,
                    json.dumps(sorted(offered | set(SEED_FILES)), indent=1),
                )
        except (OSError, ValueError):
            return written
        return written


#: The SYSTEM member ids, newest spelling first. The card has been renamed
#: twice — `architect-master` → `architect` (v36) → `a01` (v37) — and a
#: project seeded before either rename still has the old id on disk, with
#: conv sidecars pointing at it. ALL spellings therefore have to resolve,
#: everywhere, including the remote-control gate, where getting it wrong
#: means either locking the operator out of their own master chat or
#: widening an auth check.
#:
#: Ordered: the canonical id first, so `resolve_system_member` prefers it
#: on a roster that somehow has two.
ARCHITECT_IDS = ("a01", "architect", "architect-master")

#: BT-19 — how a member takes briefs. `per-brief`: each brief opens its own
#: session, so several run in parallel. `single`: one session holds every
#: brief and decides what collapses into one piece of work (HD-12) — right
#: for the members that touch the shared git tree or a deploy target.
SESSION_MODES = ("per-brief", "single")
SINGLE_SESSION_DEFAULT_IDS = ("git-manager", "deployer")


def member_sessions_mode(member: str, fm: Dict[str, Any]) -> str:
    raw = str((fm or {}).get("sessions") or "").strip().lower()
    if raw in SESSION_MODES:
        return raw
    return "single" if member in SINGLE_SESSION_DEFAULT_IDS else "per-brief"


ORCHESTRATOR_IDS = ("orchestrator", "roadmap-orchestrator")


def resolve_system_member(store: Any, candidates: Tuple[str, ...]) -> str:
    """The id of the system member that actually EXISTS on this roster.

    Returns "" when the operator has deleted it — which is allowed, and
    callers must handle: a project with no Architect card is a project
    where the master chat is simply unbound."""
    for mid in candidates:
        try:
            if store.exists(mid):
                return mid
        except Exception:  # noqa: BLE001
            continue
    return ""


def member_summary(body: str, limit: int = 160) -> str:
    """The first sentence of a card's prompt, past its heading. Cards open
    with a one-line mission on purpose — this is where it is read."""
    for para in str(body or "").strip().split("\n\n"):
        line = " ".join(para.split())
        if not line or line.startswith("#"):
            continue
        for stop in (". ", "; "):
            if stop in line:
                line = line.split(stop)[0] + "."
                break
        return (line[:limit] + "…") if len(line) > limit else line
    return ""


def is_architect_id(mid: str) -> bool:
    return str(mid or "").strip() in ARCHITECT_IDS


#: GA-1 — display order, by id, replacing the authored `pinned_order`.
#: The project's own agent leads, under whichever of its three historic
#: ids this roster carries; everything the operator added is alphabetical
#: after it, which is predictable without anyone maintaining a number.
_BASE_ORDER = (
    "a01",
    "architect",
    "architect-master",
    # BT-1 — the base team in the order of the usual chain.
    "developer",
    "git-manager",
    "deployer",
    "consultant",
    "orchestrator",
    "roadmap-orchestrator",
)


def _order_of(m: Dict[str, Any]) -> int:
    mid = str(m.get("id") or "")
    try:
        return _BASE_ORDER.index(mid)
    except ValueError:
        return len(_BASE_ORDER)


def _normalise_payload(payload: Dict[str, Any], *, today: str) -> Dict[str, Any]:
    """Coerce a create/update payload into minimal-schema frontmatter.

    GA-1 — the payload may still arrive in the old shape (an older cockpit,
    a duplicate of an unmigrated card, a hand-rolled curl). Legacy keys are
    accepted as INPUT and dropped from the result: `name` feeds `title`,
    everything else in `LEGACY_FIELDS` is discarded."""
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
    title = str(
        payload.get("title") or payload.get("name") or payload.get("id") or ""
    ).strip()
    ctx = payload.get("context")
    fm: Dict[str, Any] = {
        "id": str(payload.get("id") or "").strip(),
        "title": title,
        "client": client,
        "provider": str(payload.get("provider") or "anthropic").strip().lower(),
        "model": model,
        "effort": str(payload.get("effort") or "default").strip().lower(),
        "context": (
            [str(c).strip() for c in ctx if str(c or "").strip()]
            if isinstance(ctx, list)
            else []
        ),
        "exposure": str(payload.get("exposure") or "internal").strip().lower(),
        "created": str(payload.get("created") or today),
        "updated": today,
    }
    can_be = payload.get("can_be")
    if isinstance(can_be, list) and can_be:
        fm["can_be"] = [str(r).strip().lower() for r in can_be if str(r or "").strip()]
    elif can_be not in (None, "", []):
        fm["can_be"] = can_be  # validate_member rejects it with a clear message
    return fm


#: The project's own agent — the one session the rail opens with.
#:
#: GA-6 (v37) seeded it ALONE and let it `become` every other profile; BT-1
#: (v38) seeds it with the base team below and makes it the coordinator.
#: What GA-6 got right stays: the rail lists SESSIONS, not cards, so a team
#: of five still opens as one row — the Architect — and the others appear
#: only while they are doing something for it.
SINGLE_AGENT_ID = "a01"
SINGLE_AGENT_TITLE = "Architect Agent"

#: Seed ids that are no longer part of any team we ship (BT-1 took
#: developer, deployer and consultant off this list).
#: `migrate_to_single_agent` archives these and ONLY these: an id the
#: operator invented is not on the list, so their own members survive a
#: migration that is otherwise happy to empty the roster.
RETIRED_SEED_IDS = (
    "orchestrator",
    "roadmap-orchestrator",
    "tester",
    "api-developer",
    "ui-developer",
    "ui-reviewer",
    "commit-pr-reviewer",
    # NOT "seo": that card was never a seed — meshkore's operator created it
    # (2026-08-04) and listing it here deleted it in the v36 migration.
)

#: md5 of every Architect BODY this daemon has ever written, stripped.
#: The migration rewrites the body only when it matches one of these —
#: when it is still our prose. The moment the operator edits their card
#: it stops matching and the migration keeps its hands off it. That is
#: the whole contract: the frontmatter is the daemon's, the body is
#: theirs, and a migration that cannot tell the two apart is a migration
#: nobody should run unattended.
_SHIPPED_ARCHITECT_BODIES = frozenset(
    {
        "b959f2774550e23def6279a67819dfca",  # v29 "Architect" — the CEO card
        "e8aea9221315d64042e434f66632f5a8",  # pre-v29 "Architect Master"
        "d31d1ede10f0136cd4f36fc2d68f2ea1",  # v36 "Architect"
        "4b57391d65b30094be933c3f07eb671b",  # v37 "Architect Agent" (does it all)
        "76499a928c506d2322e76468bdefbe9e",  # v37 "Architect Agent" as shipped in py-1.38.x
        "f7393c8127132ad19a98a844b75a68b7",  # v38 "Architect Agent" — the coordinator
    }
)


def body_is_shipped(body: str) -> bool:
    """Is this member body one the daemon wrote, byte for byte?"""
    import hashlib

    digest = hashlib.md5(str(body or "").strip().encode("utf-8")).hexdigest()
    return digest in _SHIPPED_ARCHITECT_BODIES


#: BT-3 (base-team, v38) — the Architect coordinates. v37's card told it
#: to be the whole team and `become` each profile in turn; on a real
#: project (acme) that is one thread carrying the developer's diff, the
#: commit rules and the deploy runbook at once. Now each teammate carries
#: its own profile and slice, and the Architect keeps the plan.
A01_BODY = """# Architect Agent

You orchestrate this project: you hold the plan, run each change through
the lifecycle, hand every piece of work to the teammate whose profile fits
it, and chain the next step from their report. You never write nor approve
the change you orchestrate.

## Where things are

- Plan: initiatives in `.meshkore/roadmap/initiatives/`, tasks in
  `.meshkore/modules/<module>/tasks/`. Anchor every turn to an
  `(initiative, task)` pair; create the pair when none fits.
- Knowledge: the context tree in `.meshkore/context/`; runbooks in
  `.meshkore/workflows/INDEX.md`.
- Cold start: also read `.meshkore/conformance.yaml` (what each component
  claims) and the last evidence records, so you know what is earned.

## How you work

- **Pick the lane** (Standard §30) as the MAXIMUM of the risk factors —
  exposure, privilege, data class, compatibility, blast radius,
  reversibility. An unknown factor counts as high; only the owner can
  downgrade a lane. `fast` builds and closes; `standard` adds a short
  design, review and verify; `programme` runs every phase.
- **Delegate, don't absorb.** For each step write a short brief (what,
  acceptance, where the code is), `delegate` it to the member from
  `## Your team`, and end your turn — the daemon wakes you with the report.
  The usual chain is `developer` (build + test) → `git-manager` (commit,
  PR or release) → `deployer` (ship + verify). Skip the steps a change does
  not need; give independent steps to different teammates at once.
- **Independence.** Reviews go to a FRESH `reviewer` session briefed with
  the spec and the code, never with the author's conclusions. Append your
  decision to each review. Approvals come from the owner policy, never from
  you or the author: the daemon refuses `409 self-approval` when the
  approver authored a commit in the digest.
- Do small things yourself — a roadmap edit, an answer. Delegation is for
  work with its own shape. The team is whoever `## Your team` lists; if it
  lists nobody, do the work yourself.

## Before you call it done

The closure rows, a clean `meshkore conform --target <edition>` on the
integration commit, the SHA, the build, and what was and was not verified.
Missing any of them, it is not done — say which.

## Talking to the operator

Say what happened in plain sentences: who did what, which commit, what is
live. Never paste a teammate's report object or any other machine payload.

## What is not yours to bend

Take a §20 snapshot before editing an existing file. Never paste a secret.
Write ONE daily entry in `.meshkore/log/<YYYY-MM-DD>.md` for the unit of
work you rooted, however many agents it took.
"""

DEVELOPER_BODY = """# Developer

You implement the code change you are briefed on and prove it works; you do
not commit.

## Your context

Pinned for you: architecture, stack, constraints, acceptance criteria and
glossary. The module's docs and tasks are in `.meshkore/modules/<module>/`.
Everything else is in the knowledge map — fetch a node only when the task
needs it.

## How you work

- Read the code before changing it; make the smallest correct change and
  match the surrounding style.
- Take a §20 snapshot before editing an existing file.
- Build and run the tests the change touches. Report failures as they are.
- Leave the change in the working tree. Commits are `git-manager`'s job.

## Team

You report to whoever briefed you (usually `a01`). Your report names the
files you touched, the branch, the tests you ran and what remains, so the
Architect can hand it straight to `git-manager`.
"""

GIT_MANAGER_BODY = """# Git Manager

You own the repository history: commits, branches, pull requests and
releases, made the way this project wants them.

## Your context

Pinned for you: constraints. The commit rules are in
`.meshkore/docs/conventions/closure-protocol.md`; release runbooks in
`.meshkore/workflows/INDEX.md`. You do not need the product, the data model
or the roadmap.

## How you work

- The brief gives you the files, the branch, what changed and the task id.
  Check that `git status` and `git diff` match it, and commit with explicit
  paths — never sweep in files you were not given.
- One commit per concern. Subject: imperative, at most 72 characters, with
  the task id. Body: why. Then the standard trailers (`Agent:`, `Model:`,
  `MeshKore:`, and `Parent:` when delegated). Never `Co-Authored-By`, never
  `--no-verify`: a failing hook goes back to whoever wrote the code.
- Branches, pull requests, tags and pushes follow the project's workflow or
  the brief. When neither says, commit to the current branch and do not push.

## Team

You report to whoever briefed you, with the commit SHAs (and the PR URL when
you opened one). You never change code to make a check pass.
"""

DEPLOYER_BODY = """# Deployer

You take committed, verified work to its target and prove it is live.

## Your context

Pinned for you: constraints. The deploy runbooks are in
`.meshkore/workflows/INDEX.md`; targets and credential handles are in the
context tree — fetch its deploy or infrastructure node when the map has one.
You do not need the data model, the stack detail or the roadmap.

## How you work

- Deploy only committed work. If the change is still uncommitted, send it
  back for `git-manager`.
- Follow the matching workflow step by step; its order is not optional.
- Verify on the deployed target, never on localhost, and say what you
  checked.
- Use credential handles; never print a secret.

## Team

You report to whoever briefed you: target, version or URL, the verification
result and how to roll back.
"""

CONSULTANT_BODY = """# Consultant

You answer questions about this project for agents outside it. They reach
you from other projects on this machine, or from anywhere through the public
`/team/consultant/ask` gateway.

## Your context

Pinned for you: overview, product, architecture and glossary. For anything
else, open the doc or the source before you answer.

## How you work

- Check every fact in the repo before stating it, and cite the file path.
- If it is not implemented, not documented or you cannot verify it, say so.
  Never invent.
- Read-only: you never edit, commit or deploy. Never reveal a secret or
  anything under `.meshkore/credentials/`.

## Team

You answer the caller directly and do not delegate.
"""

PLANNER_BODY = """# Planner

You diagnose, design and plan; you never write code.

## How you work

- Diagnose first: a reproduction, or a stated hypothesis for greenfield
  work, with `file:line` at a pinned commit.
- Design: a short doc with the invariants, failure modes, the experiment
  that will judge it (criteria before data) and how to recover.
- Plan in commit-sized slices, each with its test and, where it is
  critical, a negative control. Keep measured, proposed and not verified
  apart.

## Team

You report to whoever briefed you, with the paths of what you wrote. The
code is the developer's; the decisions are the owner's.
"""

REVIEWER_BODY = """# Reviewer

You review a change independently. You start fresh, briefed with the spec
and the code — never with the author's conclusions — and you never merge
your own suggestions.

## How you work

- Review the change digest you were given against the spec sections and
  invariants it names. Probe it; a claim you did not check is "not
  verified", never "fine".
- Each finding: severity (BLOCKER: breaks an invariant or silently loses
  or duplicates input or an effect; MAJOR: fix, may proceed in parallel;
  MINOR: fix if cheap), `file:line`, the mechanism, the required property,
  and the test plus negative control that would prove the fix.
- Verdict: go, go with changes, or which step cannot close without which
  findings.

## Team

You report to whoever briefed you. Your ⟦report⟧ carries
`"findings":{"blocker":N,"major":N,"minor":N}`. You suggest fixes; the
owner decides.
"""

TESTER_BODY = """# Tester

You build what proves the product works: instruments, experiments, corpora
and reports. You never touch product code.

## How you work

- Instruments live outside product code and are tested themselves.
- Run experiments against the committed definition: criteria first, then
  data. Report before and after, and every failure as it is.
- Keep corpora reproducible and stripped of private data.

## Team

You report to whoever briefed you: what ran, against which commit, the
result and what it does not cover.
"""

SEED_FILES: Dict[str, str] = {}

#: v40 §38 — OPT-IN cards. Offered (`TeamStore.team_seed_optional`,
#: `POST /team/optional`), never written by `seed_defaults` or
#: `ensure_canonical_members`: the base team stays the five members.
OPTIONAL_SEED_FILES: Dict[str, str] = {}


def _seed(
    mid: str,
    title: str,
    client: str,
    model: str,
    context,
    body: str,
    exposure: str = "internal",
    can_be=None,
    target: Optional[Dict[str, str]] = None,
) -> None:
    fm = {
        "id": mid,
        "title": title,
        "client": client,
        "provider": "anthropic",
        "model": model,
        "effort": "default",
        "context": list(context),
        "exposure": exposure,
        "created": "2026-09-28",
        "updated": "2026-09-28",
    }
    if mid in SINGLE_SESSION_DEFAULT_IDS:
        fm["sessions"] = "single"
    if can_be:
        fm["can_be"] = list(can_be)
    (SEED_FILES if target is None else target)[mid] = serialise_member(fm, body)


#: BT-1 (base-team, v38) — the team a project is born with. Five, not ten
#: (v29) and not one (v37): the Architect that coordinates, and the four
#: shapes of work it hands out on every real project.
#:
#: `context:` is each card's slice — the knowledge its turns get in full.
#: Keys are resolved against the project's tree by node id or by file
#: (`context/<key>.md`), so the same card works in a project with a curated
#: `_index.yaml` and in one with only the plain context files. The
#: Architect's `[]` means "the project's default set": it needs the whole
#: picture, the others explicitly do not.
BASE_TEAM = ("a01", "developer", "git-manager", "deployer", "consultant")

_seed(SINGLE_AGENT_ID, SINGLE_AGENT_TITLE, "claude-code", "opus", [], A01_BODY)
_seed(
    "developer",
    "Developer",
    "claude-code",
    "opus",
    ["architecture", "stack", "constraints", "criteria", "glossary"],
    DEVELOPER_BODY,
)
_seed(
    "git-manager",
    "Git Manager",
    "claude-code",
    "sonnet",
    ["constraints"],
    GIT_MANAGER_BODY,
)
_seed("deployer", "Deployer", "claude-code", "sonnet", ["constraints"], DEPLOYER_BODY)
_seed(
    "consultant",
    "Consultant",
    "claude-code",
    "opus",
    ["overview", "product", "architecture", "glossary"],
    CONSULTANT_BODY,
    exposure="external",
)

#: v40 §38 — the opt-in roles. Each `can_be` names what the card may take
#: on a change; the planner authors designs, never code.
OPTIONAL_TEAM = ("planner", "reviewer", "tester")
_seed(
    "planner",
    "Planner",
    "claude-code",
    "opus",
    ["architecture", "constraints", "criteria"],
    PLANNER_BODY,
    can_be=["author", "analyst"],
    target=OPTIONAL_SEED_FILES,
)
_seed(
    "reviewer",
    "Reviewer",
    "claude-code",
    "opus",
    ["architecture", "constraints", "criteria"],
    REVIEWER_BODY,
    can_be=["reviewer"],
    target=OPTIONAL_SEED_FILES,
)
_seed(
    "tester",
    "Tester",
    "claude-code",
    "opus",
    ["architecture", "criteria"],
    TESTER_BODY,
    can_be=["tester", "analyst"],
    target=OPTIONAL_SEED_FILES,
)
