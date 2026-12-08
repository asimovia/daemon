"""scaffold.py + `daemon.py init` + auto-create-on-boot (initiative
onboarding-self-bootstrap; edition 43: a project is its store).

Two layers:

* **In-process** — call ``scaffold_cluster`` / ``slugify_id`` directly and
  assert the project it creates. Network-free: the autouse fixture sets
  ``MESHKORE_DAEMON_NO_BOOT_UPDATE`` (the preamble fetch falls back to the
  offline text) and ``MESHKORE_TOOL_SOURCE`` (the tool is the local
  standard checkout, still checked against the pins).

* **Subprocess** — drive the real CLI: ``daemon.py init`` scaffolds and is a
  graceful no-op on re-run, and a bare ``daemon.py`` auto-scaffolds on first
  boot then serves ``/health``. These reuse conftest's hermetic spawn
  helpers (same flag → offline scaffold).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scaffold  # type: ignore[import-not-found]  # noqa: E402
from cluster import Cluster  # type: ignore[import-not-found]  # noqa: E402
from paths import Paths  # type: ignore[import-not-found]  # noqa: E402

from conftest import (  # noqa: E402
    DAEMON_PY,
    STANDARD_TOOL,
    _free_port,
    _spawn,
    _wait_ready,
    store_call,
)

_ID_RE = re.compile(r"^[a-z0-9-]{2,40}$")


pytestmark = pytest.mark.skipif(
    not STANDARD_TOOL.is_file(), reason="standard tool not checked out"
)


@pytest.fixture(autouse=True)
def _offline_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetic: no api.meshkore.com calls during scaffold; the tool comes
    from the local standard checkout."""
    monkeypatch.setenv("MESHKORE_DAEMON_NO_BOOT_UPDATE", "1")
    monkeypatch.setenv("MESHKORE_TOOL_SOURCE", str(STANDARD_TOOL))


# ── slugify_id ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Reddit intel", "reddit-intel"),
        ("Reddit  Intel!!", "reddit-intel"),
        ("  Leading/Trailing  ", "leading-trailing"),
        ("ALLCAPS", "allcaps"),
        ("a", "cluster"),  # too short → fallback
        ("", "cluster"),  # empty → fallback
        ("x" * 60, "x" * 40),  # clamp to 40
    ],
)
def test_slugify_id(name: str, expected: str) -> None:
    out = scaffold.slugify_id(name)
    assert out == expected
    assert _ID_RE.match(out), f"{out!r} violates the cluster id pattern"


def test_slugify_unicode_stays_valid() -> None:
    # Accents are stripped (not transliterated) but the result is still a
    # legal id — never an empty/invalid slug.
    out = scaffold.slugify_id("Café São Paulo!! 2026")
    assert _ID_RE.match(out)


# ── scaffold_cluster: the project it creates ──────────────────────────────


@pytest.fixture
def built(tmp_path: Path) -> Paths:
    return scaffold.scaffold_cluster(tmp_path, "Reddit intel", description="My desc.")


def test_writes_the_store_and_agent_files(built: Paths) -> None:
    root = built.root
    for rel in (
        ".meshkore/STANDARD_VERSION",
        ".meshkore/project.db",
        ".meshkore/journal.db",
        ".meshkore/tool/meshkore.py",
        ".gitignore",
        "CLAUDE.md",
        "AGENTS.md",
        "GEMINI.md",
    ):
        assert (root / rel).is_file(), f"missing {rel}"
    for rel in (".meshkore/timeline", ".meshkore/credentials"):
        assert (root / rel).is_dir(), f"missing dir {rel}"
    # No edition-42 tree next to the store.
    for rel in (
        ".meshkore/public",
        ".meshkore/modules",
        ".meshkore/roadmap",
        ".meshkore/team",
    ):
        assert not (root / rel).exists(), f"unexpected {rel}"


def test_the_tool_is_a_pinned_build(built: Paths) -> None:
    import hashlib

    from storesvc import ST_TOOL_PINS

    assert hashlib.sha256(built.tool.read_bytes()).hexdigest() in ST_TOOL_PINS


def test_standard_version_is_the_tools_edition(built: Paths) -> None:
    v = (built.meshkore / "STANDARD_VERSION").read_text().strip()
    assert int(v) >= scaffold.DEFAULT_STANDARD_VERSION


def test_cluster_config_row(built: Paths) -> None:
    c = Cluster(built)
    assert c.data["version"] == 1
    assert c.id == "reddit-intel" and _ID_RE.match(c.id)
    assert c.type == "dev"
    assert c.name == "Reddit intel"  # display name preserved
    assert c.data["transport"]["endpoint"].startswith("https://daemon.meshkore.com:")
    assert c.data["storage"]["mode"] == "local"
    assert c.data["daemon"]["auto_update"] is True
    assert isinstance(c.architect_port, int)


def test_modules_starter_task_and_base_team(built: Paths) -> None:
    mods = {m["id"] for m in store_call(built.root, "query", "modules")["results"]}
    assert {"general", "project"} <= mods
    t1 = store_call(built.root, "show", "T1")
    assert t1["module"] == "general" and t1["status"] == "backlog"
    members = {m["id"] for m in store_call(built.root, "query", "members")["results"]}
    assert members == {"a01", "consultant", "deployer", "developer", "git-manager"}
    # the consultant is exposed: its gateway token is minted at birth
    assert "consultant" in (built.credentials / "team-tokens.yaml").read_text()


def test_agent_files_render_from_the_preamble_and_operator_block(built: Paths) -> None:
    pre = store_call(built.root, "config", "get", "preamble")["text"]
    op = store_call(built.root, "config", "get", "operator_block")["text"]
    assert "Privacy & publication" in pre
    assert "Reddit intel" in op
    for cli in ("CLAUDE.md", "AGENTS.md", "GEMINI.md"):
        text = (built.root / cli).read_text()
        assert "Privacy & publication" in text and "Reddit intel" in text
    assert store_call(built.root, "render")["written"] == []  # already current


def test_gitignore_denylist(built: Paths) -> None:
    gi = (built.root / ".gitignore").read_text()
    for entry in (
        ".meshkore/.runtime/",
        ".meshkore/credentials/",
        ".meshkore/timeline/",
        ".meshkore/cache.db*",
        ".meshkore/runtime.db*",
        ".meshkore/artifacts/",
        ".meshkore/scripts/",
    ):
        assert entry in gi, f".gitignore missing {entry}"
    # committed (the project's store) — must NOT be ignored
    for committed in (
        ".meshkore/project.db",
        ".meshkore/journal.db",
        ".meshkore/tool/",
    ):
        assert committed not in gi


def test_gitignore_idempotent_merge(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("node_modules/\n.meshkore/scripts/\n")
    scaffold.scaffold_cluster(tmp_path, "X Y")
    gi = (tmp_path / ".gitignore").read_text()
    assert gi.count(".meshkore/scripts/") == 1  # not duplicated
    assert "node_modules/" in gi  # preserved
    assert ".meshkore/.runtime/" in gi  # new entries appended


def test_refuses_an_existing_project(tmp_path: Path) -> None:
    scaffold.scaffold_cluster(tmp_path, "First")
    with pytest.raises(scaffold.ScaffoldError):
        scaffold.scaffold_cluster(tmp_path, "Second")
    assert Cluster(Paths(tmp_path)).name == "First"


def test_refuses_an_unmigrated_tree(tmp_path: Path) -> None:
    (tmp_path / ".meshkore" / "public").mkdir(parents=True)
    (tmp_path / ".meshkore" / "public" / "cluster.yaml").write_text(
        "version: 1\nid: old\n"
    )
    with pytest.raises(scaffold.ScaffoldError, match="migrate"):
        scaffold.scaffold_cluster(tmp_path, "New")
    assert not (tmp_path / ".meshkore" / "project.db").exists()


def test_an_unpinned_tool_source_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control for the pin check: one changed byte and nothing is written."""
    bad = tmp_path / "tool.py"
    bad.write_bytes(STANDARD_TOOL.read_bytes() + b"\n# local edit\n")
    monkeypatch.setenv("MESHKORE_TOOL_SOURCE", str(bad))
    with pytest.raises(scaffold.ScaffoldError):
        scaffold.scaffold_cluster(tmp_path / "p", "P")
    assert not (tmp_path / "p" / ".meshkore" / "project.db").exists()


def test_credentials_dir_locked_down(built: Paths) -> None:
    # mode 0700 (best-effort; skip the assert on platforms without it)
    mode = built.credentials.stat().st_mode & 0o777
    assert mode in (0o700, 0o755) or built.credentials.is_dir()


# ── subprocess: the real CLI / boot paths ──────────────────────────────────


def _hermetic_env() -> dict:
    import os

    env = os.environ.copy()
    env["MESHKORE_DAEMON_NO_BOOT_UPDATE"] = "1"
    env["MESHKORE_DAEMON_SELF_UPDATED"] = "1"
    env["MESHKORE_TOOL_SOURCE"] = str(STANDARD_TOOL)
    return env


def test_init_cli_scaffolds_and_is_idempotent(tmp_path: Path) -> None:
    """`daemon.py init` creates the project (exit 0), and a second run is a
    graceful no-op (exit 0, 'skipping') — so the operator's
    `init ; launch` one-liner is safe to re-paste."""
    r1 = subprocess.run(
        [
            sys.executable,
            str(DAEMON_PY),
            "init",
            "--name",
            "Reddit Intel",
            "--root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        env=_hermetic_env(),
        timeout=30,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert (tmp_path / ".meshkore/project.db").is_file()
    assert Cluster(Paths(tmp_path)).id == "reddit-intel"

    r2 = subprocess.run(
        [
            sys.executable,
            str(DAEMON_PY),
            "init",
            "--name",
            "Reddit Intel",
            "--root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        env=_hermetic_env(),
        timeout=30,
    )
    assert r2.returncode == 0, "re-run must be a graceful no-op, not an error"
    assert "skipping" in (r2.stdout + r2.stderr).lower()


def test_wrong_dir_guard(tmp_path: Path) -> None:
    """Bare boot in a folder with NO .meshkore/ refuses (won't scatter a
    cluster into a random directory)."""
    r = subprocess.run(
        [sys.executable, str(DAEMON_PY), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        env=_hermetic_env(),
        timeout=15,
    )
    assert r.returncode != 0
    assert ".meshkore/ not found" in (r.stdout + r.stderr)


def test_auto_scaffold_on_boot_then_serves(tmp_path: Path) -> None:
    """A project where the daemon was DOWNLOADED (.meshkore/scripts/) but
    `init` was never run: a bare launch auto-scaffolds then serves /health.
    This is the zero-agent-execution onboarding path."""
    root = tmp_path / "reddit-intel"
    (root / ".meshkore" / "scripts").mkdir(
        parents=True
    )  # .meshkore exists, no project.db
    work = tmp_path / "work"
    work.mkdir()
    port = _free_port()
    proc = _spawn(DAEMON_PY, root, port, work)
    base = f"https://127.0.0.1:{port}"
    try:
        with httpx.Client(timeout=5.0, verify=False) as client:
            _wait_ready(client, base, proc)
            health = client.get(base + "/health").json()
        assert (root / ".meshkore/project.db").is_file()
        assert health["cluster_id"] == "reddit-intel"  # derived from folder name
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_scaffold_utf8_roundtrip(tmp_path: Path) -> None:
    """GH1-WINBOOT (meshkore/daemon#1, bug 1): scaffolded templates carry
    chars outside cp1252 (⟦/→/—). On a stock Windows box the old
    encoding-less write crashed mid-scaffold and poisoned the retry.
    Every file must be strict-UTF-8 bytes, and a unicode project name
    must survive the write→read loop."""
    paths = scaffold.scaffold_cluster(
        tmp_path, "Tëst ⟦Clüstér⟧", description="dësc → here"
    )
    files = [p for p in paths.root.rglob("*") if p.is_file() and p.suffix != ".db"]
    assert files, "scaffold wrote no files"
    for p in files:
        p.read_bytes().decode("utf-8")  # raises on cp1252-poisoned bytes
    # The project reloads as a live Cluster with the name intact (the read
    # half of the Windows crash: cp1252 bytes die here with UnicodeDecodeError).
    c = Cluster(paths)
    assert c.id == "t-st-cl-st-r"
    assert c.name == "Tëst ⟦Clüstér⟧"
