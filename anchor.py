"""anchor.py — AnchorMixin: the live-anchor-loop handler.

Handles ⟦anchor⟧ markers: resolve or create the (initiative, task) pair in
the project store (through the project tool, storesvc.py), reactivate a
closed initiative an agent resumed, persist the anchor on the conv and
broadcast `conv.anchored`.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, Tuple

# BT-15 — module-level on purpose: the bundle strips sibling imports, so an
# aliased local `from fsatomic import atomic_write_json as _x` left `_x`
# undefined in production (`name '_atomic_write_json' is not defined`).
from fsatomic import atomic_write_json
from storesvc import StoreError, store_json, store_rows
from utils import _debug_emit, _iso_now, _log

# Initiative statuses that close it; anchoring new work reopens it.
_CLOSED = ("done", "cancelled")


class AnchorMixin:
    @staticmethod
    def _normalize_init_ref(raw: Any) -> str:
        """py-1.14.11 (AS1) — identity-safe normalization of an initiative
        reference (`i` / `new_t.initiative`) before slug validation. A real
        slug is a lowercase file-stem with no `#`; agents routinely paste the
        `#`-prefixed DISPLAY id they're told to use in chat (`#I32`) or vary
        casing. Stripping a leading `#` + whitespace and lowercasing cannot
        change identity — it only recovers that common slip instead of hard-
        rejecting. NOTE: the display-id PREFIX itself (`I32-`) is deliberately
        NOT stripped — that would risk anchoring to the wrong initiative; the
        prompt (prompts.py) handles it by telling the agent to emit the slug."""
        return str(raw or "").strip().lstrip("#").lower()

    def _store_row(self, kind: str, rid: str) -> Optional[Dict[str, Any]]:
        """The `kind` row with id `rid` (fields, no body), or None."""
        rows = store_rows(self.paths.root, kind, id=rid)
        return rows[0] if rows else None

    def _task_exists(self, tid: str) -> bool:
        return self._store_row("tasks", tid) is not None

    def _reactivate_init(self, init: Dict[str, Any]) -> bool:
        """py-1.24.2 (AS2) — an agent anchored real work to a closed
        initiative. Reuse-and-extend: reopen it so the resumed work shows up
        where the operator looks. False (a no-op) when it is already open."""
        cur = str(init.get("status") or "")
        if cur not in _CLOSED:
            return False
        store_json(
            self.paths.root,
            ["set", init["id"], "status=active", f"reactivated={_iso_now()[:10]}"],
        )
        _log(f"anchor: reactivated initiative #{init['id']} (was status={cur})")
        return True

    def _handle_anchor(self, conv: str, payload: Dict[str, Any], *, raw: str) -> None:
        """Resolve the anchor payload to (init_id, task_id), creating
        files on disk if `new_i` / `new_t` was specified, persist
        conv_meta, and broadcast `conv.anchored`."""
        if payload.get("info") is True:
            try:
                _debug_emit(
                    "anchor.info",
                    msg=f"info-only turn for conv {conv}",
                    conv=conv,
                )
            except Exception:
                pass
            # LAL11 — an info anchor is a valid anchor: clear the
            # consecutive-miss counter so the briefing nudge stops.
            try:
                _meta_all = self._conv_meta_load()
                _meta_entry = _meta_all.get(conv) or {}
                if "anchor_missing" in _meta_entry:
                    del _meta_entry["anchor_missing"]
                    _meta_all[conv] = _meta_entry
                    _p = self._conv_meta_path()
                    _p.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_json(_p, _meta_all, sort_keys=True)
            except Exception as e:
                _log(f"anchor: miss-counter reset (info) failed for {conv}: {e}")
            return

        is_new_init = False
        is_new_task = False
        init_row: Optional[Dict[str, Any]] = None
        init_frontmatter: Optional[Dict[str, Any]] = None
        task_frontmatter: Optional[Dict[str, Any]] = None

        # --- Resolve initiative ---
        if "new_i" in payload:
            new_i = payload.get("new_i") or {}
            ok, err, init_id, init_frontmatter = self._anchor_create_init(new_i, conv)
            if not ok:
                self._handle_anchor_rejected(conv, err, raw=raw)
                return
            is_new_init = True
        elif "i" in payload:
            # py-1.14.11 (AS1) — identity-safe normalization before validation.
            init_id = self._normalize_init_ref(payload.get("i"))
            if not self._INIT_SLUG_RE.match(init_id):
                self._handle_anchor_rejected(
                    conv, f"invalid initiative slug: {init_id!r}", raw=raw
                )
                return
            # py-1.24.2 (AS2) — any status resolves, so a closed story can be
            # reused-and-extended, not just active ones.
            init_row = self._store_row("initiatives", init_id)
            if init_row is None:
                self._handle_anchor_rejected(
                    conv, f"initiative #{init_id} not found", raw=raw
                )
                return
        else:
            # payload had only `new_t` → look up initiative from new_t.initiative
            new_t = payload.get("new_t") or {}
            # py-1.14.11 (AS1) — same identity-safe normalization as the `i` branch.
            init_id = self._normalize_init_ref(new_t.get("initiative"))
            if not init_id:
                self._handle_anchor_rejected(
                    conv,
                    "no initiative — supply `i`, `new_i`, or `new_t.initiative`",
                    raw=raw,
                )
                return
            init_row = self._store_row("initiatives", init_id)
            if init_row is None:
                self._handle_anchor_rejected(
                    conv,
                    f"initiative #{init_id} (from new_t.initiative) not found",
                    raw=raw,
                )
                return

        # --- Resolve task ---
        if "new_t" in payload:
            new_t = payload.get("new_t") or {}
            ok, err, task_id, task_frontmatter = self._anchor_create_task(
                new_t, init_id, conv
            )
            if not ok:
                self._handle_anchor_rejected(conv, err, raw=raw)
                return
            is_new_task = True
        elif "t" in payload:
            task_id = str(payload.get("t") or "").strip()
            if not self._TASK_ID_RE.match(task_id):
                self._handle_anchor_rejected(
                    conv, f"invalid task id: {task_id!r}", raw=raw
                )
                return
            if not self._task_exists(task_id):
                self._handle_anchor_rejected(
                    conv, f"task #{task_id} not found", raw=raw
                )
                return
        else:
            self._handle_anchor_rejected(
                conv, "no task — supply `t` or `new_t`", raw=raw
            )
            return

        # --- Reuse-and-extend: if the agent anchored real work to a closed
        #     initiative, reopen it (status → active). py-1.24.2. ---
        init_reactivated = False
        if not is_new_init and init_row is not None:
            try:
                init_reactivated = self._reactivate_init(init_row)
            except Exception as e:
                _log(f"anchor: reactivate failed for #{init_id}: {e}")

        # --- Persist conv_meta + broadcast ---
        # LAL10 — a successful anchor clears the consecutive-miss counter
        # written by _handle_anchor_missing, so the briefing nudge stops.
        try:
            _meta_all = self._conv_meta_load()
            _meta_entry = _meta_all.get(conv) or {}
            if "anchor_missing" in _meta_entry:
                del _meta_entry["anchor_missing"]
                _meta_all[conv] = _meta_entry
                _p = self._conv_meta_path()
                _p.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(_p, _meta_all, sort_keys=True)
        except Exception as e:
            _log(f"anchor: miss-counter reset failed for {conv}: {e}")
        existing_meta = self._conv_meta_load().get(conv) or {}
        agent_type = existing_meta.get("agent_type") or "custom"
        agent_id = existing_meta.get("agent_id")
        parent_conv = existing_meta.get("parent_conv")
        self._conv_meta_set(
            conv,
            agent_type=agent_type,
            agent_id=agent_id,
            parent_conv=parent_conv,
            initiative_id=init_id,
            task_id=task_id,
        )

        evt = {
            "type": "conv.anchored",
            "conv": conv,
            "initiative_id": init_id,
            "task_id": task_id,
            "is_new_init": is_new_init,
            "is_new_task": is_new_task,
            "reactivated": init_reactivated,
            "ts": _iso_now(),
        }
        if init_frontmatter is not None:
            evt["init_frontmatter"] = init_frontmatter
        if task_frontmatter is not None:
            evt["task_frontmatter"] = task_frontmatter
        try:
            self.hub.broadcast(evt)
        except Exception as e:
            _log(f"conv.anchored broadcast failed for {conv}: {e}")

    def _anchor_create_init(
        self, payload: Dict[str, Any], conv: str
    ) -> Tuple[bool, str, str, Dict[str, Any]]:
        """Validate + create the initiative row. Returns (ok, error_msg, id,
        fields)."""
        iid = str(payload.get("id") or "").strip()
        if not self._INIT_SLUG_RE.match(iid):
            return (
                False,
                f"new_i.id {iid!r} doesn't match {self._INIT_SLUG_RE.pattern}",
                "",
                {},
            )
        if self._store_row("initiatives", iid) is not None:
            return False, f"initiative #{iid} already exists", iid, {}
        title = str(payload.get("title") or iid).strip()
        oneliner = str(payload.get("oneliner") or "").strip()
        modules = payload.get("modules") or []
        if not isinstance(modules, list) or not modules:
            modules = ["general"]
        fm = {
            "id": iid,
            "title": title,
            "status": "active",
            "priority": str(payload.get("priority") or "medium"),
            "oneliner": oneliner,
            "modules": [str(m) for m in modules],
            "owner": self.identity,
            "created_by": "live-anchor-loop",
            "created_by_conv": conv,
        }
        body = (
            f"# {title}\n\n"
            f"{oneliner or '_New initiative created by an agent on first anchor._'}\n\n"
            "_Body will be filled in by the agent or operator in subsequent turns._\n"
        )
        return self._anchor_new("initiatives", fm, body)

    def _anchor_create_task(
        self, payload: Dict[str, Any], init_id: str, conv: str
    ) -> Tuple[bool, str, str, Dict[str, Any]]:
        """Validate + create the task row (module = the anchor's `category`).
        Returns (ok, error_msg, id, fields)."""
        tid = str(payload.get("id") or "").strip()
        if not self._TASK_ID_RE.match(tid):
            return (
                False,
                f"new_t.id {tid!r} doesn't match {self._TASK_ID_RE.pattern}",
                "",
                {},
            )
        if self._task_exists(tid):
            return False, f"task #{tid} already exists", tid, {}
        module = str(payload.get("category") or "general").strip().replace("/", "")
        if not module:
            module = "general"
        title = str(payload.get("title") or tid).strip()
        depends_on = payload.get("depends_on") or []
        fm = {
            "id": tid,
            "title": title,
            "status": "active",
            "owner": self.identity,
            "module": module,
            "initiative": init_id,
            "depends_on": [str(d) for d in depends_on]
            if isinstance(depends_on, list)
            else [],
            "created_by": "live-anchor-loop",
            "created_by_conv": conv,
        }
        body = (
            f"# {title}\n\n"
            "_New task — created by an agent on anchor._\n\n"
            "Detail will be filled in by the agent during execution.\n"
        )
        return self._anchor_new("tasks", fm, body)

    def _anchor_new(
        self, kind: str, fm: Dict[str, Any], body: str
    ) -> Tuple[bool, str, str, Dict[str, Any]]:
        argv = (
            ["new", kind]
            + [
                f"{k}={json.dumps(v) if isinstance(v, list) else v}"
                for k, v in fm.items()
            ]
            + [f"body={body}"]
        )
        try:
            row = store_json(self.paths.root, argv)
        except StoreError as e:
            return False, str(e), fm["id"], {}
        fm["created"] = row.get("created")
        fm["updated"] = row.get("updated")
        return True, "", fm["id"], fm
