"""storesvc.py — the daemon as a client of the standard's project tool (§46).

A project's data lives in `.meshkore/project.db` + `journal.db`, and the only
code that reads or writes them is the tool the project commits at
`.meshkore/tool/meshkore.py`. The daemon owns no storage logic: it loads that
file in-process and calls `call(root, argv)` — the same commands, with the same
results, an agent CLI gets from `meshkore.py --json`.

Trust: the daemon loads a project's tool only if its sha256 is one this daemon
was released with (`ST_TOOL_PINS`, kept equal to `standard.json`'s
`project_db.tool.pins` by tests/test_project_store.py). Offline by design:
nothing is downloaded. A project whose tool is not pinned answers 409 with the
fix (update the committed tool).

Routes (cockpit):
  GET  /project                 → base
  GET  /project/<cmd>?...       → read commands (base, show, search, query, ready, agents, history, hint)
  POST /project {argv, stdin?}  → any tool command except the git-internal ones

In-process helpers for the rest of the daemon: `store_json` (raises
`StoreError` on a refusal), `store_get` / `store_rows` (reads),
`store_config_get` / `store_config_set`, `store_log` (the diary) and
`cluster_config` (the `cluster` config row as a dict). A project is a folder
whose `.meshkore/project.db` exists (`is_project`).

`StoreWatcher` notices any write to project.db / journal.db — by the daemon,
an agent CLI or git — reloads the cluster config, runs its listeners (the
team's engine sync) and broadcasts `project.changed`; a write to runtime.db
broadcasts `project.state`. The sweeper keeps the live state of the members whose
turns this daemon runs (runtime.db, via the tool's `state` command); state
another runtime wrote is left alone.

deps: constants, sweeper, utils.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tempfile
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Dict, List, Optional, Tuple

from constants import FS_POLL_SEC
from sweeper import ProjectSweeper
from utils import _iso_now, _log

# Every build of the tool this daemon accepts (standard.json → project_db.tool.pins).
ST_TOOL_PINS = frozenset(
    {
        "8581a4efc34eb674f40484959515640244cc830166658e09780cc9b078cb4691",
        "1e562de6fcd537b3fb104cc1055a0908a86f210677dd1633d2730fa50f8f02d2",
        "1c881fc066adacda0c6ac5146b5943f7894872a18889669e2149896dfde68e78",
        "e8139fff75fb8ecf2b5d1e1795f4818a92e212277cdfed49067ca980d47ac494",
        "8fb4419ac6c02eee3c8408665774ec884f6dfbd32ffb7ac6da7311e3b837d99d",
        "8adfd407d4e8d2fa1cbd67f42b792387059199f2592f99c44987b689057adad2",
        "37e9144fed761f5ad9d75cb2e1afdba847edf4dfb6327df01e11a87de6acb7d3",
        "74c484c023203882a3b435fb2013dbd8f8d7e24df9e6bde41e3132d0f6c7d89f",
    }
)
ST_READ_CMDS = (
    "base",
    "show",
    "search",
    "query",
    "ready",
    "agents",
    "history",
    "hint",
    "diary",
)
ST_DENY_CMDS = ("merge-driver", "dump-file", "after-checkout")


class ToolRefused(Exception):
    """The project has no usable tool: not migrated, or an unpinned build."""


class _Tools:
    """Loaded tool modules, one per sha256 (projects on the same build share it)."""

    _lock = threading.Lock()
    _by_sha: Dict[str, ModuleType] = {}

    @classmethod
    def for_project(cls, root: Path, fresh: bool = False) -> ModuleType:
        mk = root / ".meshkore"
        tool = mk / "tool" / "meshkore.py"
        if (not fresh and not (mk / "project.db").is_file()) or not tool.is_file():
            raise ToolRefused("not_migrated")
        sha = hashlib.sha256(tool.read_bytes()).hexdigest()
        if sha not in ST_TOOL_PINS:
            raise ToolRefused(f"unpinned_tool:{sha[:12]}")
        with cls._lock:
            mod = cls._by_sha.get(sha)
            if mod is None:
                spec = importlib.util.spec_from_file_location(
                    f"meshkore_tool_{sha[:12]}", tool
                )
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)  # type: ignore[union-attr]
                cls._by_sha[sha] = mod
                _log(f"project-store: loaded tool {sha[:12]}")
            return mod


def store_call(root: Path, argv: List[str], stdin: str = "") -> Tuple[int, Any]:
    """Run one tool command for the project at `root`; (exit code, result)."""
    return _Tools.for_project(root).call(root, argv, actor="daemon", stdin=stdin)


def store_init(root: Path, name: str) -> None:
    """The tool's `init`: creates project.db + journal.db under `root`. The
    tool must already be in place (`.meshkore/tool/meshkore.py`)."""
    code, res = _Tools.for_project(Path(root), fresh=True).call(
        Path(root), ["init", name], actor="daemon"
    )
    if code != 0:
        raise StoreError(code, res)


class StoreError(Exception):
    """The tool refused a command: `code` is its exit code, `result` its answer."""

    def __init__(self, code: int, result: Any) -> None:
        self.code = code
        self.result = result if isinstance(result, dict) else {"error": str(result)}
        super().__init__(str(self.result.get("error") or f"exit {code}"))


def is_project(root: Path) -> bool:
    return (Path(root) / ".meshkore" / "project.db").is_file()


def store_json(root: Path, argv: List[str], stdin: str = "") -> Any:
    """`store_call`, raising StoreError unless the command succeeded."""
    code, res = store_call(Path(root), argv, stdin)
    if code != 0:
        raise StoreError(code, res)
    return res


def store_get(root: Path, ref: str) -> Optional[Dict[str, Any]]:
    """One record (`show`), or None when no table has `ref`."""
    try:
        return store_json(root, ["show", ref])
    except StoreError as e:
        if str(e).startswith("unknown"):
            return None
        raise


def store_rows(root: Path, kind: str, **filters: str) -> List[Dict[str, Any]]:
    """`query <kind> field=value …` rows (no bodies; `chars` gives their size)."""
    argv = ["query", kind] + [
        f"{k}={v}" for k, v in filters.items() if v not in (None, "")
    ]
    return list(store_json(root, argv).get("results") or [])


def store_config_get(root: Path, key: str) -> Optional[str]:
    try:
        return str(store_json(root, ["config", "get", key]).get("text") or "")
    except StoreError as e:
        if str(e).startswith("unknown"):
            return None
        raise


def store_config_set(root: Path, key: str, text: str) -> None:
    """`config set <key>` — the tool reads the body from a file."""
    fd, tmp = tempfile.mkstemp(prefix="meshkore-config-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        store_json(root, ["config", "set", key, "--file", tmp])
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def store_log(root: Path, text: str, day: str = "") -> None:
    """Append one entry to the project's diary (journal.db)."""
    store_json(root, ["log", text] + (["--day", day] if day else []))


def cluster_config(root: Path) -> Dict[str, Any]:
    """The `cluster` config row as a dict ({} when the row is missing or not
    a JSON object). Raises ToolRefused for a folder that is not a project."""
    text = store_config_get(root, "cluster")
    try:
        data = json.loads(text or "{}")
    except ValueError:
        _log(f"project-store: config `cluster` of {root} is not JSON")
        return {}
    return data if isinstance(data, dict) else {}


def _http(code: int, res: Any) -> Tuple[int, Any]:
    if code == 0:
        return 200, res if res is not None else {"ok": True}
    err = str((res or {}).get("error") or "")
    if code == 2:
        return 400, res
    if err.startswith("unknown"):
        return 404, res
    if "changed since rev" in err:
        return 409, res
    return (422 if err else 400), (res if err else {"error": "failed", **(res or {})})


def refusal_response(e: "ToolRefused") -> Tuple[int, Dict[str, Any]]:
    """409 body for a project whose tool the daemon will not run. Every route
    that reaches the store (the team gateway included) answers this, never 500:
    the project is fine, the daemon and the tool disagree on the edition."""
    reason = str(e)
    if reason == "not_migrated":
        fix = "migrate: python3 .meshkore/tool/meshkore.py migrate --apply"
    else:
        fix = (
            "the project's tool is not pinned by this daemon: update the daemon "
            "to the current release, or the tool to the published build"
        )
    return 409, {"error": reason.split(":")[0], "detail": reason, "fix": fix}


class ProjectStoreMixin:
    """HTTP surface: a thin pass-through to the project's own tool."""

    def _project(self, argv: List[str], stdin: str = "") -> Tuple[int, Any]:
        try:
            return _http(*store_call(self.paths.root, argv, stdin))
        except ToolRefused as e:
            return refusal_response(e)

    def project_get(self, cmd: str, q: Dict[str, str]) -> Tuple[int, Any]:
        cmd = cmd or "base"
        if cmd not in ST_READ_CMDS:
            return 404, {"error": "unknown project view", "views": list(ST_READ_CMDS)}
        argv: List[str] = [cmd]
        if cmd in ("show", "history") and q.get("ref"):
            argv.append(q["ref"])
        if cmd in ("search", "hint"):
            words = (q.get("q") or "").split()
            if not words:
                return 400, {"error": "q required"}
            argv += words
        if cmd == "query":
            if not q.get("kind"):
                return 400, {"error": "kind required"}
            argv.append(q["kind"])
            argv += [
                f"{k}={v}" for k, v in q.items() if k not in ("kind", "open") and v
            ]
        if cmd == "agents" and q.get("id"):
            argv.append(q["id"])
        if cmd == "base" and q.get("for"):
            argv += ["--for", q["for"]]
        if cmd == "show":
            if q.get("section"):
                argv += ["--section", q["section"]]
            if q.get("outline"):
                argv.append("--outline")
        if cmd == "search":
            for f in ("kind",):
                if q.get(f):
                    argv += [f"--{f}", q[f]]
            if q.get("all"):
                argv.append("--all")
        if cmd == "diary":
            if q.get("day"):
                argv.append(q["day"])
            if q.get("since"):
                argv += ["--since", q["since"]]
        if cmd == "history" and str(q.get("since") or "").isdigit():
            argv += ["--since", q["since"]]
        if (q.get("open") or "").lower() in ("1", "true", "yes") and cmd in (
            "search",
            "query",
        ):
            argv.append("--open")
        return self._project(argv)

    def project_post(self, body: Dict[str, Any]) -> Tuple[int, Any]:
        argv = body.get("argv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(x, str) for x in argv)
        ):
            return 400, {"error": "argv (a non-empty list of strings) required"}
        if argv[0] in ST_DENY_CMDS or any(a.startswith("--project") for a in argv):
            return 403, {"error": f"{argv[0]} is not available over HTTP"}
        return self._project(argv, str(body.get("stdin") or ""))

    # ── state of the members this daemon runs ───────────────────────────
    def project_sync_member_state(self) -> None:
        """Members with a live turn here → working (runtime daemon); members
        this daemon marked working that have no live turn → idle."""
        try:
            meta = self._conv_meta_load() or {}
        except Exception:  # noqa: BLE001
            meta = {}
        busy: Dict[str, str] = {}
        for conv, entry in meta.items():
            mid = (
                str((entry or {}).get("member") or "").strip()
                if isinstance(entry, dict)
                else ""
            )
            if not mid:
                continue
            try:
                if self.chat_sessions.has(conv):
                    busy[mid] = conv
            except Exception:  # noqa: BLE001
                pass
        code, cur = self._project(["agents"])
        if code != 200:
            return
        for a in cur.get("agents") or []:
            mid = a.get("id")
            if mid in busy:
                if (
                    a.get("status") != "working"
                    or a.get("session") != busy[mid]
                    or a.get("runtime") != "daemon"
                ):
                    self._project(
                        [
                            "state",
                            mid,
                            "--status",
                            "working",
                            "--runtime",
                            "daemon",
                            "--session",
                            busy[mid],
                        ]
                    )
            elif a.get("runtime") == "daemon" and a.get("status") == "working":
                self._project(["state", mid, "--status", "idle", "--runtime", "daemon"])


class StoreWatcher:
    """Polls the project's databases (size, mtime). A change to project.db or
    journal.db reloads the cluster config, runs the registered listeners and
    broadcasts `project.changed`; a change to runtime.db (live agent state,
    which the journal does not record) broadcasts `project.state`. Every
    writer goes through the tool, so these two signals cover the daemon,
    agent CLIs and git checkouts alike."""

    def __init__(self, paths: Any, cluster: Any, hub: Any) -> None:
        self.paths = paths
        self.cluster = cluster
        self.hub = hub
        self.listeners: List[Callable[[], None]] = []
        self._stop = threading.Event()
        self._sig = self._signature(("project.db", "journal.db"))
        self._live = self._signature(("runtime.db",))
        threading.Thread(target=self._loop, name="store-watch", daemon=True).start()

    def _signature(self, names: Tuple[str, ...]) -> Tuple[Tuple[int, int], ...]:
        out = []
        for name in names:
            try:
                st = os.stat(self.paths.meshkore / name)
                out.append((st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((0, 0))
        return tuple(out)

    def check(self) -> bool:
        """One poll; True when project data changed (live state alone only
        broadcasts `project.state`)."""
        live = self._signature(("runtime.db",))
        if live != self._live:
            self._live = live
            self.hub.broadcast({"type": "project.state", "ts": _iso_now()})
        sig = self._signature(("project.db", "journal.db"))
        if sig == self._sig:
            return False
        self._sig = sig
        try:
            self.cluster.reload()
        except Exception as e:  # noqa: BLE001 — a bad config row must not stop the watch
            _log(f"project-store: cluster reload failed: {e}")
        for fn in list(self.listeners):
            try:
                fn()
            except Exception as e:  # noqa: BLE001 — one listener never stops the others
                _log(f"project-store: change listener failed: {e}")
        self.hub.broadcast({"type": "project.changed", "ts": _iso_now()})
        return True

    def _loop(self) -> None:
        while not self._stop.wait(FS_POLL_SEC):
            try:
                self.check()
            except Exception:  # noqa: BLE001 — best-effort poll
                pass

    def shutdown(self) -> None:
        self._stop.set()


class ProjectStoreSweeper(ProjectSweeper):
    """Keeps the live state of daemon-run members true, so an agent CLI reading
    the project directly sees who is working."""

    NAME = "project-store"
    TICK_SECS = 60.0

    def tick(self) -> None:
        self.daemon.project_sync_member_state()
