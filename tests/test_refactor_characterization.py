"""Golden-master characterization for the daemon-modularize-2 refactor.

This refactor is PURE code movement: ChatRunner → runner.py and the
prompt machinery (AGENT_PROMPTS / manifests / ProjectState /
StateIntegrityChecker / BriefingPipeline) → prompts.py, with a handful
of shared pure helpers relocated to utils.py. Nothing about runtime
behaviour may change.

These tests pin the observable surface of the moved code BEFORE the
move, so re-running them AFTER proves byte-identical behaviour:

* ``BriefingPipeline.build()`` — a SHA-256 of the full composed prompt
  for every agent type, against the ``empty`` and ``populated`` cluster
  fixtures. Any drift in a single prompt byte trips the matching hash.
* ``_agent_manifest`` over every agent type (model / platform /
  quota_key contract that QuotaProber depends on).
* the two ``_agent_type_*`` resolvers.
* ``_session_id_for_conv`` determinism (claude `--session-id` stability).
* anchor-marker stripping (``_strip_all_anchor_markers``) — the wire
  invariant that anchor JSON never leaks into the chat bubble.
* ``ChatRunner.spawn`` argv — the MP1/MP3 ``--model`` / ``--effort``
  pass-through, captured by faking ``subprocess.Popen``.

All symbols are reached via ``daemon as d`` on purpose: daemon.py is
the historical public module and must keep re-exporting them after the
extraction. The golden values were captured against daemon.py at
py-1.14.3 (pre-refactor).
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daemon as d  # type: ignore[import-not-found]  # noqa: E402


# ── Golden values (captured from daemon.py @ py-1.14.3) ────────────────

# Hashes are computed over the briefing with the (run-specific) absolute
# cluster root path replaced by "<ROOT>" — see _briefing_hash.
# Regenerated for py-1.24.2 (AS2 anchor reuse-archived-stories): prompts.py's
# anchor decision chain now tells the agent to also read initiatives/log/ and
# prefer reusing an archived story over a near-duplicate. That block is in the
# universal core rules → every agent type's briefing shifts, on BOTH the empty
# and populated fixtures.
# py-1.25.3 (AOF1 autonomous-output-feed): ONLY the roadmap-architect "focus"
# changed (terse continuous EVENT FEED + "don't echo the wake plumbing" + 2-3
# line finish summary), so only that one agent type's hash shifts here.
# Regenerated 2026-06-28 after the FC-2 centralized-daemon routing block was
# added to the universal briefing (X-MeshKore-Project header + no per-project
# daemon) and the architect SOP's dispatch step.
# Regenerated 2026-09-21 for py-1.35.27 (REL1): the briefing gained a
# short "long-running processes → jobs" block (agents had no idea the jobs
# control plane existed) and the integrity section is now capped at 6 items
# / 2.4k chars — it was rendering 228k chars (~57k tokens, 70% of every
# turn's prompt) on this cluster, because each broken-initiative hint
# embedded the whole initiative-id list.
# Regenerated 2026-09-21 for ATM20: the roadmap-architect prompt's visible
# label/role is now "Orchestrator" (ids unchanged), so ONLY that agent
# type's hash shifts, on BOTH fixtures.
# Regenerated 2026-09-22 for ORC1/ORC3 (orchestrator-that-plans): the
# Orchestrator's briefing gained `## Execution queue` (server-side queue +
# per-task readiness) and `## Your team` (the roster it dispatches into),
# and its SOP now orders by readiness instead of a remembered scope list.
# Both sections are roadmap-architect-only — every other agent type's hash
# is unchanged, which is exactly what this golden is for.
BRIEFING_GOLDEN_EMPTY = {
    "audit": "d65c3ac5fa7390b12e61ff4c6068be9cd3e6e611a78be31c3ea28b58f54f79ca",
    "custom": "551ecb8c1f9a11c4d818bad6bb026cd306d348c40f3886553121d9f7f51dbf22",
    "db": "c3a9c594feb455b6526b41f611689042883a475820d3c94d085849f7891422ca",
    "deploy": "bef22043268f1a011dc56088c5e465bb9d119c12efaaef04410b4c494cbce658",
    "docs": "35e66a80c0252abe6693af2cee19cfd0875ac5e0ab67f30321e6e1343be39d0e",
    "review": "1091b16007b56706cf576d8ae0d0fe06c4678cf504a2867c9f7f7f4eed52f4d7",
    "roadmap-architect": "9b37e3f68a0b32753bb62d53a82c9f1b110669165f06b927cf88eaacfc301edc",
    "testing": "fad601d6ec779b881239a40912550dc940837e51c2e350490a7b181ed95a5790",
}

BRIEFING_GOLDEN_POPULATED = {
    "audit": "2eac4e1d92d8507d8989aa516b46b6ca80a9c183a15be6de33036fb8211286f1",
    "custom": "b1e7fcd0bbefffbef61d37b4b38b51a83a7898d03f7c5ec991a8f3cbe991ff0b",
    "db": "7f1c6e22a794a299fa388f41e24799cd9211866772e62cc16642dde6ab752a7f",
    "deploy": "6671b08aecc1d57a57fc9e065c2a0dfc8449655396380693ace76d4debc757f5",
    "docs": "939cf391cde0812d4bb7749bf644e070953eb8b057909e1d9e1e365d3bff006d",
    "review": "6d8ace925cd7641828bd59eeb71ed2db60f12b19114d13878c97b7c015f5d346",
    "roadmap-architect": "1e9560427d907e4422d7c7be7ee62f03da3a26fcd8d24803285ef2ae7b4d616c",
    "testing": "ed8ce74d1412188a1655dfa5fccec166d889429a95b04d5cbcf06f309a481baa",
}

AGENT_KEYS_GOLDEN = [
    "audit",
    "custom",
    "db",
    "deploy",
    "docs",
    "review",
    "roadmap-architect",
    "testing",
]

MANIFEST_HASH_GOLDEN = (
    "cfc649bd959544874d44a289aa774aab09e615911c7a6babcf0142c3a807a745"
)

SESSION_ID_ABC_GOLDEN = "1c0ba2b4-0f92-5065-bd75-b116f72cdec6"


def _briefing_hash(paths: Any, cluster: Any, agent_type: str) -> str:
    bp = d.BriefingPipeline(
        paths=paths,
        cluster=cluster,
        identity="id-x",
        conv="conv-x",
        user_text="hello world",
        agent_type=agent_type,
    )
    # Normalise out the two run/version-specific spans so the hash is a
    # stable refactor guard: the absolute cluster root (Role section) and
    # the live DAEMON_VERSION (architect commit-trailer SOP). The latter
    # keeps the golden valid across version bumps.
    brief = (
        bp.build().replace(str(paths.root), "<ROOT>").replace(d.DAEMON_VERSION, "<VER>")
    )
    return hashlib.sha256(brief.encode()).hexdigest()


# ── Prompt registry contract ──────────────────────────────────────────


def test_agent_prompts_keys_frozen() -> None:
    assert sorted(d.AGENT_PROMPTS.keys()) == AGENT_KEYS_GOLDEN


def test_agent_manifest_snapshot() -> None:
    """QuotaProber keys agents by `_agent_manifest(t)['quota_key']`. Pin
    the full manifest of every type so a prompt move can't perturb it."""
    man = {t: d._agent_manifest(t) for t in sorted(d.AGENT_PROMPTS)}
    h = hashlib.sha256(json.dumps(man, sort_keys=True).encode()).hexdigest()
    assert h == MANIFEST_HASH_GOLDEN
    # Sanity on the contract shape itself (so a failure is debuggable).
    assert man["custom"] == {
        "model": "auto",
        "platform": "claude-code",
        "quota_key": "claude-code/auto",
    }


def test_agent_type_normalised() -> None:
    assert d._agent_type_normalised("custom") == "custom"
    assert d._agent_type_normalised("roadmap-architect") == "roadmap-architect"
    assert d._agent_type_normalised(None) == "custom"
    assert d._agent_type_normalised("does-not-exist") == "custom"


def test_agent_type_from_conv_slug() -> None:
    assert d._agent_type_from_conv_slug("roadmap-architect-abc") == "roadmap-architect"
    assert d._agent_type_from_conv_slug("general-06051916") is None


# ── BriefingPipeline golden master ─────────────────────────────────────


def test_briefing_build_golden_empty(cluster: Callable[[str], Path]) -> None:
    root = cluster("empty")
    paths = d.Paths(root)
    clu = d.Cluster(paths)
    for at in sorted(d.AGENT_PROMPTS):
        assert _briefing_hash(paths, clu, at) == BRIEFING_GOLDEN_EMPTY[at], (
            f"briefing drift for agent_type={at} on empty cluster"
        )


def test_briefing_build_golden_populated(cluster: Callable[[str], Path]) -> None:
    root = cluster("populated")
    paths = d.Paths(root)
    clu = d.Cluster(paths)
    for at in sorted(d.AGENT_PROMPTS):
        assert _briefing_hash(paths, clu, at) == BRIEFING_GOLDEN_POPULATED[at], (
            f"briefing drift for agent_type={at} on populated cluster"
        )


# ── Shared helpers that move to utils.py ───────────────────────────────


def test_session_id_deterministic() -> None:
    assert d._session_id_for_conv("abc") == SESSION_ID_ABC_GOLDEN
    # Same conv → same id (claude prompt-cache stability across restarts).
    assert d._session_id_for_conv("abc") == d._session_id_for_conv("abc")
    assert d._session_id_for_conv("abc") != d._session_id_for_conv("xyz")


def test_parse_simple_yaml_still_on_daemon() -> None:
    """parse_simple_yaml moves to utils but daemon must re-export it —
    Cluster() + every frontmatter read goes through `daemon.parse_*`."""
    assert d.parse_simple_yaml("a: 1\nb: [x, y]\n") == {"a": 1, "b": ["x", "y"]}
    assert d.parse_frontmatter("---\nid: foo\n---\nbody\n") == {"id": "foo"}


# ── Anchor wire invariant ──────────────────────────────────────────────


def test_strip_all_anchor_markers() -> None:
    """py-1.13.2 belt-and-suspenders strip: neither marker kind may
    survive into the persisted/broadcast final text."""
    runner = _bare_runner()
    text = (
        '⟦anchor⟧ {"i":"alpha","t":"T1"}\n'
        "Here is the real answer.\n"
        '⟦anchor-progress⟧ {"t":"T1","status":"done"}\n'
        "Done."
    )
    out = runner._strip_all_anchor_markers(text)
    assert "⟦anchor⟧" not in out
    assert "⟦anchor-progress⟧" not in out
    assert "Here is the real answer." in out
    assert "Done." in out


# ── ChatRunner.spawn argv — MP1/MP3 model + effort pass-through ─────────


class _FakeHub:
    def broadcast(self, *a: Any, **k: Any) -> None:
        pass


class _FakeProc:
    """Records the argv, then behaves like a process that exited 0 with
    empty stdout/stderr so the reader threads finalize immediately."""

    last_args: list[str] = []

    def __init__(self, args: list[str], **kw: Any) -> None:
        type(self).last_args = list(args)
        self.pid = 4242
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass


def _build_runner(cluster_root: Path, **kw: Any) -> Any:
    paths = d.Paths(cluster_root)
    clu = d.Cluster(paths)
    return d.ChatRunner(
        paths=paths,
        cluster=clu,
        hub=_FakeHub(),
        identity="id-x",
        conv="conv-x",
        prompt="hi",
        daemon=None,
        **kw,
    )


def _bare_runner() -> Any:
    """A ChatRunner with no real cluster — enough to call the pure
    string-stripping methods (they touch no filesystem)."""
    return d.ChatRunner(
        paths=d.Paths(Path("/tmp")),
        cluster=object.__new__(d.Cluster),  # never .reload()'d; unused here
        hub=_FakeHub(),
        identity="i",
        conv="c",
        prompt="p",
        daemon=None,
    )


def _spawn_capture(cluster_root: Path, monkeypatch: Any, **runner_kw: Any) -> list[str]:
    # DM-CLI-01 (multi-cli-clients) — binary discovery moved off a
    # module-level `_find_claude` function (patchable by module) onto
    # `ClientDriver.find_binary()` (patchable by class/instance). Patch
    # the driver actually resolved by `driver_for(None)` — the default
    # ClaudeCodeDriver singleton — so this test doesn't depend on a
    # real `claude` binary being on PATH.
    from clidrivers import DRIVERS

    monkeypatch.setattr(subprocess, "Popen", _FakeProc)
    monkeypatch.setattr(
        DRIVERS["claude-code"], "find_binary", lambda: "/usr/bin/claude"
    )
    runner = _build_runner(cluster_root, **runner_kw)
    runner.spawn()
    runner.done.wait(timeout=5)
    return _FakeProc.last_args


def test_spawn_argv_passes_model_and_effort(
    cluster: Callable[[str], Path], monkeypatch: Any
) -> None:
    root = cluster("populated")
    args = _spawn_capture(root, monkeypatch, model="opus", effort="high")
    assert "--model" in args
    assert args[args.index("--model") + 1] == "opus"
    assert "--effort" in args
    assert args[args.index("--effort") + 1] == "high"


def test_spawn_argv_omits_model_and_effort_when_unset(
    cluster: Callable[[str], Path], monkeypatch: Any
) -> None:
    root = cluster("populated")
    args = _spawn_capture(root, monkeypatch, model=None, effort=None)
    assert "--model" not in args
    assert "--effort" not in args
    # The stable scaffold is always present regardless of model/effort.
    assert "--output-format" in args and "stream-json" in args
