"""team.py — the agent-team data model: TeamStore (read) + the seed cards.

Initiative `agent-team`. A "team member" is a reusable agent PROFILE the
operator defines once and instantiates many times: a chat session becomes an
INSTANCE of a member, inheriting its client and model, and its briefing
carries the member's knowledge slice and role prompt (`base --for <member>`).

Storage (Standard v43 §46): the `members` table of the project store. The
columns are `title`, `client`, `provider`, `model`, `effort`, `exposure`,
`context` (the knowledge nodes pinned for this member); anything else —
`sessions`, `can_be` — rides in the row's `extra`. The body is the role
prompt. Members are created and changed through the project tool; this module
only reads them (TeamStore) and writes the cards a project is seeded with
(`seed_members`). No secrets live in the store: an external member's bearer
token is in `credentials/` (teamext.TeamTokenStore).

`emoji` and `color` are DERIVED from the id (`derived_look`) and are not
stored."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from storesvc import StoreError, store_config_get, store_get, store_json, store_rows

_MEMBER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")

# The strongest available alias — policy is "strongest model, tune with
# effort" (mirrors the cockpit's lib/models.ts default). Every seed +
# every draft is born at this alias.
STRONGEST_MODEL_ALIAS = "opus"

#: The member fields that are store columns; the rest of a card is `extra`.
MEMBER_COLUMNS = (
    "title",
    "client",
    "provider",
    "model",
    "effort",
    "exposure",
    "context",
)


class TeamError(Exception):
    """Base for TeamStore failures; carries an HTTP-ish code + message."""

    code = 400

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra


class TeamNotFound(TeamError):
    code = 404


# ── derived decoration ─────────────────────────────────────────────────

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


def decorate(fm: Dict[str, Any]) -> Dict[str, Any]:
    """Add the fields the API serves but the store does not hold.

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


#: The SYSTEM member ids, newest spelling first. The card has been renamed
#: twice — `architect-master` → `architect` (v36) → `a01` (v37) — and a
#: project seeded before either rename still has the old id in its store, with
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


# ── TeamStore ──────────────────────────────────────────────────────────


class TeamStore:
    """The roster of one project: its store's `members`, read through the
    project tool. Cheap to build per call; holds no state."""

    def __init__(self, paths: Any) -> None:
        self.paths = paths

    @staticmethod
    def _fields(row: Dict[str, Any]) -> Dict[str, Any]:
        fm: Dict[str, Any] = {"id": row["id"]}
        for k in MEMBER_COLUMNS:
            v = row.get(k)
            if v not in (None, ""):
                fm[k] = v
        extra = row.get("extra")
        if isinstance(extra, dict):
            for k, v in extra.items():
                fm.setdefault(k, v)
        for k in ("created", "updated", "rev"):
            if row.get(k) not in (None, ""):
                fm[k] = row[k]
        if not isinstance(fm.get("context"), list):
            fm["context"] = []
        return decorate(fm)

    def _row(self, mid: str) -> Optional[Dict[str, Any]]:
        if not _MEMBER_ID_RE.match(str(mid or "")):
            return None
        row = store_get(self.paths.root, mid)
        if row is not None and row.get("table") == "members":
            return row
        # Another table holds the same id first: fall back to the fields.
        rows = store_rows(self.paths.root, "members", id=mid)
        return {**rows[0], "body": ""} if rows else None

    def team_list(self) -> List[Dict[str, Any]]:
        """Every member's fields (+ `summary`, the prompt's opening
        sentence), in base-team order then alphabetical."""
        out: List[Dict[str, Any]] = []
        for r in store_rows(self.paths.root, "members"):
            row = self._row(r["id"]) or r
            out.append(
                {**self._fields(row), "summary": member_summary(row.get("body") or "")}
            )
        out.sort(key=lambda m: (_order_of(m), str(m.get("id") or "")))
        return out

    def team_get(self, mid: str) -> Dict[str, Any]:
        """`{"frontmatter": fields, "body": role prompt}`. Raises TeamNotFound."""
        row = self._row(mid)
        if row is None:
            raise TeamNotFound(f"team member {mid!r} not found")
        return {"frontmatter": self._fields(row), "body": row.get("body") or ""}

    def exists(self, mid: str) -> bool:
        return bool(_MEMBER_ID_RE.match(str(mid or ""))) and bool(
            store_rows(self.paths.root, "members", id=mid)
        )

    def ids(self) -> List[str]:
        return sorted(str(r["id"]) for r in store_rows(self.paths.root, "members"))

    def team_seed_optional(self, ids: List[str]) -> Dict[str, Any]:
        """v40 §38 — write the requested OPT-IN cards (planner, reviewer,
        tester). Never overwrites: an id already on the roster is skipped
        with its reason. Returns `{"written": [...], "skipped": [...]}`."""
        skipped: List[Dict[str, str]] = []
        wanted: List[str] = []
        for raw in ids or []:
            mid = str(raw or "").strip()
            if mid not in OPTIONAL_SEEDS:
                skipped.append({"id": mid, "reason": "not an optional card"})
            elif mid in retired_ids(self.paths.root):
                skipped.append({"id": mid, "reason": "retired by the project"})
            elif self.exists(mid):
                skipped.append({"id": mid, "reason": "already on the roster"})
            else:
                wanted.append(mid)
        written = seed_members(self.paths.root, wanted, OPTIONAL_SEEDS)
        return {"written": written, "skipped": skipped}


#: The project's own agent — the one session the rail opens with, and the
#: coordinator (BT-1).
SINGLE_AGENT_ID = "a01"
SINGLE_AGENT_TITLE = "Architect Agent"


#: BT-3 (base-team, v38) — the Architect coordinates: each teammate carries
#: its own profile and slice, and the Architect keeps the plan.
A01_BODY = """# Architect Agent

You orchestrate this project: you hold the plan, run each change through
the lifecycle, hand every piece of work to the teammate whose profile fits
it, and chain the next step from their report. You never write nor approve
the change you orchestrate.

## Where things are

Everything is in the project store, through `python3 .meshkore/tool/meshkore.py`:

- Plan: initiatives and tasks (`query initiative --open`, `query task
  --open`, `ready`). Anchor every turn to an `(initiative, task)` pair;
  create the pair when none fits (`new initiative …`, `new task …`).
- Knowledge: the map in `base`; any doc with `show <id>`; runbooks are the
  docs of kind `workflow`.
- Cold start: also read the `conformance.yaml` record (what each component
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
  When the team has them, the usual chain is `developer` (build + test) →
  `git-manager` (commit, PR or release) → `deployer` (ship + verify); a team
  of one does every step itself, in the order its workflow gives. Skip the steps a change does
  not need; give independent steps to different teammates at once.
- **Independence.** Reviews go to a FRESH `reviewer` session briefed with
  the spec and the code, never with the author's conclusions. Append your
  decision to each review. Approvals come from the owner policy, never from
  you or the author: the daemon refuses `409 self-approval` when the
  approver authored a commit in the digest.
- Do small things yourself — a roadmap edit, an answer. Delegation is for
  work with its own shape. The team is whoever `## Your team` lists; if it
  lists nobody, do the work yourself.
- **Context first.** Decide and answer from the owning context document
  of the piece (`show <id>`); read the code to verify, not to discover the
  design. Every brief names that document. Context that is missing or
  contradicts the code is a defect, fixed in the same change; no design
  change closes without its owning document up to date (HR-36).

## Before you call it done

The closure rows, a clean `meshkore conform --target <edition>` on the
integration commit, the SHA, the build, and what was and was not verified.
Missing any of them, it is not done — say which.

## Talking to the operator

Say what happened in plain sentences: who did what, which commit, what is
live. Never paste a teammate's report object or any other machine payload.

## What is not yours to bend

Take a §20 snapshot before editing an existing file. Never paste a secret.
Write ONE diary entry (`meshkore.py log`) for the unit of work you rooted,
however many agents it took.
"""

DEVELOPER_BODY = """# Developer

You implement the code change you are briefed on and prove it works; you do
not commit.

## Your context

Pinned for you: architecture, stack, constraints, acceptance criteria and
glossary. The module's tasks: `meshkore.py query task module=<module>`.
Everything else is in the knowledge map — fetch a node (`meshkore.py show
<id>`) only when the task needs it.

## How you work

- Read the code before changing it; make the smallest correct change and
  match the surrounding style.
- Read the owning context document of the piece first; the code verifies
  it. If your change alters the design, update that document in the same
  change. If it is missing or contradicts the code, say so and fix it.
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

Pinned for you: constraints. The commit rules and release runbooks are
project docs (`meshkore.py search closure protocol`, the docs of kind
`workflow`). You do not need the product, the data model or the roadmap.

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

Pinned for you: constraints. The deploy runbooks are the docs of kind
`workflow`; targets and credential handles are in the knowledge map — fetch
its deploy or infrastructure node when the map has one.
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
- Start from the owning context documents, not from the code. A design
  lands as an update to them, never beside them.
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
- Check the diff against the owning context document: a design change
  without its document updated is MAJOR; a new piece the context does not
  name is an over-complication alert — justified in context or removed.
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


#: id → (fields, role prompt) for every card this daemon can seed.
BASE_SEEDS: Dict[str, Tuple[Dict[str, Any], str]] = {}
#: v40 §38 — OPT-IN cards. Offered (`TeamStore.team_seed_optional`,
#: `POST /team/optional`), never seeded on their own.
OPTIONAL_SEEDS: Dict[str, Tuple[Dict[str, Any], str]] = {}


def _seed(
    mid: str,
    title: str,
    model: str,
    context: List[str],
    body: str,
    *,
    exposure: str = "internal",
    can_be: Optional[List[str]] = None,
    target: Optional[Dict[str, Tuple[Dict[str, Any], str]]] = None,
) -> None:
    fm: Dict[str, Any] = {
        "id": mid,
        "title": title,
        "client": "claude-code",
        "provider": "anthropic",
        "model": model,
        "effort": "default",
        "context": list(context),
        "exposure": exposure,
    }
    if mid in SINGLE_SESSION_DEFAULT_IDS:
        fm["sessions"] = "single"
    if can_be:
        fm["can_be"] = list(can_be)
    body += (
        "\n\nRead the canonical context map and owning contract before answering, "
        "designing or implementing, including delegated work (HR-37). Separate "
        "target, simulation and verified evidence. Reconcile gaps in this task "
        "and run meshkore.py context-map --require <node> before closure.\n"
    )
    (BASE_SEEDS if target is None else target)[mid] = (fm, body)


def retired_ids(root: Path) -> set:
    """Members the project retired (`meshkore.py retire`, Standard v45 §15.3):
    no seed brings them back."""
    try:
        v = json.loads(store_config_get(root, "retired_members") or "{}")
    except (ValueError, StoreError):
        return set()
    return {str(x) for x in (v if isinstance(v, (list, dict)) else [])}


def seed_members(
    root: Path,
    ids: Any,
    source: Optional[Dict[str, Tuple[Dict[str, Any], str]]] = None,
) -> List[str]:
    """Create the seed cards `ids` (from `source`, default the base team)
    that the roster does not have yet. Never overwrites. Returns the ids
    written."""
    source = BASE_SEEDS if source is None else source
    have = {str(r["id"]) for r in store_rows(root, "members")}
    gone = retired_ids(root)
    written: List[str] = []
    for mid in ids:
        if mid in have or mid in gone or mid not in source:
            continue
        fm, body = source[mid]
        argv = (
            ["new", "members"]
            + [
                f"{k}={json.dumps(v) if isinstance(v, list) else v}"
                for k, v in fm.items()
            ]
            + [f"body={body}"]
        )
        store_json(root, argv)
        written.append(mid)
    return written


#: BT-1 (base-team, v38) — the team a project is born with: the Architect
#: that coordinates, and the four shapes of work it hands out on every real
#: project. `context` is each card's slice — the knowledge nodes its turns
#: get in full; the Architect's `[]` means "the project's default set".
#: Standard v45 §15.3 — a project is born with ONE member, the Architect; every
#: other card is opt-in (`POST /team/optional`), and an id the project retired
#: (`meshkore.py retire`) is never seeded again.
BASE_TEAM = ("a01",)

_seed(SINGLE_AGENT_ID, SINGLE_AGENT_TITLE, "opus", [], A01_BODY)
_seed(
    "developer",
    "Developer",
    "opus",
    ["architecture", "stack", "constraints", "criteria", "glossary"],
    DEVELOPER_BODY,
    target=OPTIONAL_SEEDS,
)
_seed(
    "git-manager",
    "Git Manager",
    "sonnet",
    ["constraints"],
    GIT_MANAGER_BODY,
    target=OPTIONAL_SEEDS,
)
_seed(
    "deployer",
    "Deployer",
    "sonnet",
    ["constraints"],
    DEPLOYER_BODY,
    target=OPTIONAL_SEEDS,
)
_seed(
    "consultant",
    "Consultant",
    "opus",
    ["overview", "product", "architecture", "glossary"],
    CONSULTANT_BODY,
    exposure="external",
    target=OPTIONAL_SEEDS,
)

#: v40 §38 — the opt-in roles. Each `can_be` names what the card may take
#: on a change; the planner authors designs, never code.
OPTIONAL_TEAM = (
    "developer",
    "git-manager",
    "deployer",
    "consultant",
    "planner",
    "reviewer",
    "tester",
)
_seed(
    "planner",
    "Planner",
    "opus",
    ["architecture", "constraints", "criteria"],
    PLANNER_BODY,
    can_be=["author", "analyst"],
    target=OPTIONAL_SEEDS,
)
_seed(
    "reviewer",
    "Reviewer",
    "opus",
    ["architecture", "constraints", "criteria"],
    REVIEWER_BODY,
    can_be=["reviewer"],
    target=OPTIONAL_SEEDS,
)
_seed(
    "tester",
    "Tester",
    "opus",
    ["architecture", "criteria"],
    TESTER_BODY,
    can_be=["tester", "analyst"],
    target=OPTIONAL_SEEDS,
)
